"""RSS / Atom feed parser. Both branches share `_build_item`."""

import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
import datetime as dt
import threading

from cache import fetch_cached, fetch_many

ATOM_NS = "{http://www.w3.org/2005/Atom}"
MEDIA_NS = "{http://search.yahoo.com/mrss/}"

_IMG_SRC_RE = re.compile(r"""<img\b[^>]*\bsrc=["']([^"']+)["']""", re.IGNORECASE)


def _extract_image(el, html_fields: list[str]) -> str:
    # 1. Yahoo media namespace: <media:thumbnail url="..."> or <media:content url="...">
    for tag in ("thumbnail", "content"):
        m = el.find(f"{MEDIA_NS}{tag}")
        if m is not None:
            url = m.get("url") or m.get("href")
            if url:
                return url

    # 2. <enclosure url="..." type="image/..."> (RSS 2.0)
    enc = el.find("enclosure")
    if enc is not None and (enc.get("type") or "").startswith("image/"):
        url = enc.get("url")
        if url:
            return url

    # 3. First <img> inside an HTML-bearing field like description/summary/content.
    for field in html_fields:
        html = el.findtext(field)
        if html:
            match = _IMG_SRC_RE.search(html)
            if match:
                return match.group(1)

    return ""


def _extract_feed_image(root) -> str:
    # RSS 2.0: <rss><channel><image><url>...</url></image>
    ch = root.find("channel")
    if ch is not None:
        img = ch.find("image")
        if img is not None:
            url = (img.findtext("url") or "").strip()
            if url:
                return url
        # Also try <itunes:image href="..."> and channel-level <media:thumbnail>
        for tag in (f"{MEDIA_NS}thumbnail", f"{MEDIA_NS}image"):
            m = ch.find(tag)
            if m is not None:
                url = m.get("url") or m.get("href") or ""
                if url:
                    return url

    # Atom: <feed><logo> (preferred) or <icon>
    for tag in ("logo", "icon"):
        el = root.find(f"{ATOM_NS}{tag}")
        if el is not None and el.text:
            return el.text.strip()

    return ""


def _build_item(el, title_field, link_fn, published_fields, html_fields) -> dict | None:
    title = (el.findtext(title_field) or "").strip()
    if not title:
        return None
    link = link_fn(el)
    published = ""
    for f in published_fields:
        if val := el.findtext(f):
            published = val.strip()
            break
    return {
        "title": title,
        "link": link,
        "published": published,
        "image": _extract_image(el, html_fields),
    }


def parse_rss(xml_bytes: bytes, limit: int = 4) -> tuple[str, list[dict]]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        raise ValueError("upstream returned non-XML response (got HTML?)")
    feed_image = _extract_feed_image(root)

    # RSS 2.0: <rss><channel><item>
    items = [
        item
        for el in root.findall(".//item")
        if (
            item := _build_item(
                el,
                title_field="title",
                link_fn=lambda e: (e.findtext("link") or "").strip(),
                published_fields=["pubDate"],
                html_fields=["description", "content:encoded"],
            )
        )
    ]

    # Atom: <feed><entry>
    if not items:

        def atom_link(e):
            link_el = e.find(f"{ATOM_NS}link")
            return link_el.get("href", "") if link_el is not None else ""

        items = [
            item
            for el in root.findall(f"{ATOM_NS}entry")
            if (
                item := _build_item(
                    el,
                    title_field=f"{ATOM_NS}title",
                    link_fn=atom_link,
                    published_fields=[f"{ATOM_NS}published", f"{ATOM_NS}updated"],
                    html_fields=[f"{ATOM_NS}summary", f"{ATOM_NS}content"],
                )
            )
        ]

    return feed_image, items[:limit] if limit else items


# url -> (raw body, parse_rss result). The RSS view polls every rotation, but
# a feed's body only changes when its cache entry refreshes, so each body is
# parsed once. Bodies are compared by identity: fetch_cached hands back the
# same bytes object until it refetches.
_parsed: dict[str, tuple[bytes, tuple[str, list[dict]]]] = {}
_parsed_lock = threading.Lock()


def fetch_rss(url: str, limit: int = 4) -> tuple[str, list[dict]]:
    raw = fetch_cached(url, ttl_seconds=900, validate=ET.fromstring, stale_while_revalidate=True)
    with _parsed_lock:
        hit = _parsed.get(url)
    if hit and hit[0] is raw:
        feed_image, items = hit[1]
    else:
        feed_image, items = parse_rss(raw, limit=0)
        with _parsed_lock:
            _parsed[url] = (raw, (feed_image, items))
    return feed_image, items[:limit] if limit else items


def _parse_published_date(published: str) -> dt.datetime:
    """Best-effort parse of RSS/Atom date strings for sorting.

    Always returns a naive UTC datetime so all values are comparable.
    Returns datetime.min for unparseable values so items without dates sort last.
    """
    if not published:
        return dt.datetime.min
    # RFC 2822 (RSS 2.0 pubDate)
    try:
        d = parsedate_to_datetime(published)
        # Normalize to naive UTC
        if d.tzinfo is not None:
            d = d.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return d
    except Exception:
        pass
    # ISO 8601 / Atom (e.g. 2026-05-01T13:00:00Z), including fractional
    # seconds (2026-11-08T19:39:08.960920+00:00), which a strptime format
    # list misses — and an unparsed newest post can get a whole feed hidden
    # as stale, since staleness is judged from its newest *parseable* date.
    try:
        d = dt.datetime.fromisoformat(published.strip())
    except ValueError:
        return dt.datetime.min
    if d.tzinfo is not None:
        d = d.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return d


# Each newer article from the same feed makes an article count as this many
# hours older than it is, so a busy feed's 7th story competes with a slow
# feed's day-old one instead of beating it outright.
RANK_PENALTY_HOURS = 12
# A feed's newest article is guaranteed a slot only while it's younger than
# this; after that it has to earn one on score, so a quiet feed doesn't show
# the same old post every rotation.
GUARANTEE_DAYS = 7


def fetch_rss_aggregated(
    feeds: list[dict],
    items_per_feed: int = 4,
    max_items: int | None = None,
    now: dt.datetime | None = None,
    hide_days: int | None = None,
    stats: dict[str, dict] | None = None,
) -> list[dict]:
    """Fetch all *feeds* and select *max_items* articles, balancing recency
    against how much each feed has already contributed.

    Algorithm:
    1. Fetch all available articles from every feed.
    2. Sort all articles globally by published date (newest first), and drop
       every article from feeds whose newest article is at least *hide_days*
       old (defaults to ``STALE_HIDE_DAYS``) — those feeds would be hidden by
       ``mark_stale_feeds`` anyway, so they give up their slots to live feeds.
       Feeds with no parseable dates are kept.
    3. Score every remaining article: its age in hours plus
       ``RANK_PENALTY_HOURS`` for each newer article from the same feed.
       Lower is better, so each extra story from a busy feed has to beat
       slower feeds' stories by more.
    4. Every feed's newest article is guaranteed a slot while it's younger than
       ``GUARANTEE_DAYS`` (or has no parseable date).
    5. The best-scoring other articles fill the remaining slots, and the
       result is ordered by score. That mixes feeds on each page: a slow
       feed's new post appears near the front and sinks as it ages.

    *max_items* defaults to ``len(feeds) * items_per_feed``. If
    an explicit *max_items* is below the feed count, the guarantee wins.

    Each feed entry is ``{"name": ..., "url": ...}``.
    Returns a flat list of item dicts, each augmented with ``feedUrl`` (the
    feed's identity: names are display-only and may repeat), ``feedName``,
    ``feedImage``, and ``ageHours`` (hours since publication, ``None`` when
    the published date is missing/unparseable) so the frontend can display
    per-item source info and an age-tinted background. *now* is injectable
    for tests and defaults to the current time (naive UTC, matching
    ``_parse_published_date``).

    Pass a dict as *stats* to have it filled, keyed by feed URL, with
    ``{"articles": int | None, "hidden": bool, "newestDays": int | None}``
    — articles is ``None`` when the fetch failed, and newestDays is the age
    of the newest parseable article. The debug panel uses it to explain a
    feed that gets no slots.
    """
    if max_items is None:
        max_items = len(feeds) * items_per_feed
    if hide_days is None:
        hide_days = STALE_HIDE_DAYS
    if now is None:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    # 1. Fetch all available articles from every feed, concurrently so one
    # slow upstream doesn't stack its timeout on top of the others'.
    def fetch_feed(feed_cfg):
        try:
            return fetch_rss(feed_cfg["url"], limit=0)
        except Exception:
            return None

    all_articles: list[dict] = []
    for feed_cfg, fetched in zip(feeds, fetch_many(fetch_feed, feeds)):
        if stats is not None:
            stats[feed_cfg["url"]] = {
                "articles": None if fetched is None else len(fetched[1]),
                "hidden": False,
                "newestDays": None,
            }
        if fetched is None:
            continue
        feed_image, items = fetched
        name = feed_cfg.get("name", feed_cfg["url"])
        for item in items:
            d = _parse_published_date(item.get("published", ""))
            age_hours = (
                None
                if d == dt.datetime.min
                else max(0.0, round((now - d).total_seconds() / 3600, 1))
            )
            augmented = {
                **item,
                "feedUrl": feed_cfg["url"],
                "feedName": name,
                "feedImage": feed_image,
                "ageHours": age_hours,
            }
            all_articles.append(augmented)

    # 2. Sort globally by published date, newest first.
    all_articles.sort(
        key=lambda i: _parse_published_date(i.get("published", "")), reverse=True
    )

    # Each feed's first article in the sorted list is its newest; judge
    # hidden-tier staleness from it and drop the whole feed if so. Feeds are
    # identified by URL throughout: two feeds may share a display name.
    hidden_feeds: set[str] = set()
    newest_days: dict[str, int] = {}
    seen_feeds: set[str] = set()
    for article in all_articles:
        feed = article["feedUrl"]
        if feed in seen_feeds:
            continue
        seen_feeds.add(feed)
        d = _parse_published_date(article.get("published", ""))
        if d == dt.datetime.min:
            continue
        if stats is not None:
            newest_days[feed] = (now - d).days
        if (now - d).days >= hide_days:
            hidden_feeds.add(feed)
    all_articles = [a for a in all_articles if a["feedUrl"] not in hidden_feeds]
    if stats is not None:
        for feed_cfg in feeds:
            entry = stats[feed_cfg["url"]]
            entry["hidden"] = feed_cfg["url"] in hidden_feeds
            entry["newestDays"] = newest_days.get(feed_cfg["url"])

    # 3. Score each article (lower is better). The list is newest-first, so
    # counting a feed's articles as we go gives each one's rank in its feed.
    # Dateless articles score infinity: they sort last, in feed order.
    ranks: dict[str, int] = {}
    guaranteed: list[tuple[float, dict]] = []
    others: list[tuple[float, dict]] = []
    for article in all_articles:
        feed = article["feedUrl"]
        rank = ranks.get(feed, 0)
        ranks[feed] = rank + 1
        d = _parse_published_date(article.get("published", ""))
        if d == dt.datetime.min:
            score = float("inf")
            recent = True  # can't tell, so give it the benefit of the doubt
        else:
            age = now - d
            score = max(0.0, age.total_seconds() / 3600) + rank * RANK_PENALTY_HOURS
            recent = age < dt.timedelta(days=GUARANTEE_DAYS)
        # 4. A feed's newest article is guaranteed a slot while it's recent.
        (guaranteed if rank == 0 and recent else others).append((score, article))

    # 5. The best-scoring others fill what's left, and the same score orders
    # the result. Sorts are stable, so ties stay newest-first.
    others.sort(key=lambda s: s[0])
    selected = guaranteed + others[:max(0, max_items - len(guaranteed))]
    selected.sort(key=lambda s: s[0])
    return [article for _, article in selected]


# Some upstreams (e.g. CBC's legacy rss.cbc.ca lineup feeds) keep returning
# HTTP 200 with a frozen snapshot long after they stop being updated, which no
# fetch-failure fallback can detect. Rather than a single dead/alive cutoff,
# staleness escalates in three tiers as a feed's newest article keeps aging:
STALE_AGED_DAYS = 14  # items get a subtle "this might be old" treatment
STALE_WARN_DAYS = 20  # a glaring warning entry is prepended to the feed's items
STALE_HIDE_DAYS = 30  # the feed is skipped from rendering entirely


def mark_stale_feeds(
    items: list[dict],
    now: dt.datetime | None = None,
    aged_days: int = STALE_AGED_DAYS,
    warn_days: int = STALE_WARN_DAYS,
    hide_days: int = STALE_HIDE_DAYS,
) -> list[dict]:
    """Flag or hide feeds whose newest article has gone stale, by tier.

    *items* is the list produced by ``fetch_rss_aggregated`` (feeds may be
    interleaved). For each feed, staleness is judged by its newest parseable
    article's age:

    - < *aged_days*: untouched.
    - >= *aged_days*: every item from that feed is marked ``{"aged": True}``
      so the frontend can apply a subtle "this might be old" style, without
      hiding anything.
    - >= *warn_days*: a synthetic warning item (``{"stale": True, ...}``) is
      inserted at the position of that feed's first item, taking the place
      of the feed's oldest selected story (dropped) so the total item count —
      and therefore pagination — is unaffected. Remaining items are marked
      aged.
    - >= *hide_days*: the feed's items are dropped from the result entirely.
      ``fetch_rss_aggregated`` already excludes these feeds before selection
      (so their slots are refilled); this tier is a backstop. It only affects
      rendering; ``fetch_rss_aggregated`` still fetches and
      parses the feed every call, so a new post immediately un-hides it.

    Within a feed ``fetch_rss_aggregated`` always prefers newer articles, so
    any feed it selected from has its newest article in *items*, and judging
    staleness from the aggregated result is sufficient. A feed past
    ``GUARANTEE_DAYS`` that earned no slot isn't in *items*, so it gets no
    warning entry; the debug panel is where to look for it.

    A feed with no parseable dates at all is left untouched — we can't tell
    whether it's stale or merely dateless. *now* is injectable for tests and
    defaults to the current time (naive UTC, matching ``_parse_published_date``).
    """
    if now is None:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

    # Feeds are keyed by URL (items built without one fall back to the name).
    def feed_key(it):
        return it.get("feedUrl") or it["feedName"]

    # Newest parseable date per feed.
    newest: dict[str, dt.datetime | None] = {}
    for it in items:
        key = feed_key(it)
        prev = newest.setdefault(key, None)
        d = _parse_published_date(it.get("published", ""))
        if d != dt.datetime.min and (prev is None or d > prev):
            newest[key] = d

    # Find each feed's first and last position up front (without assuming its
    # items are contiguous): a warning goes at the first, and the last
    # (oldest) story yields its slot to it.
    first_idx: dict[str, int] = {}
    last_idx: dict[str, int] = {}
    for idx, it in enumerate(items):
        first_idx.setdefault(feed_key(it), idx)
        last_idx[feed_key(it)] = idx

    result: list[dict] = []
    for idx, it in enumerate(items):
        key = feed_key(it)
        feed_newest = newest[key]
        if feed_newest is None:
            result.append(it)
            continue

        age = (now - feed_newest).days
        if age >= hide_days:
            continue
        if age >= warn_days:
            if idx == first_idx[key]:
                warning = {
                    "title": f"WARNING: no new stories in {age} days — feed still active?",
                    "link": "",
                    "published": "",
                    "image": "",
                    "feedName": it["feedName"],
                    "feedImage": it.get("feedImage", ""),
                    "stale": True,
                    "staleDays": age,
                }
                if "feedUrl" in it:
                    warning["feedUrl"] = it["feedUrl"]
                result.append(warning)
            if idx != last_idx[key]:
                result.append({**it, "aged": True})
        elif age >= aged_days:
            result.append({**it, "aged": True})
        else:
            result.append(it)
    return result
