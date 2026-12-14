"""iCalendar (.ics) parser. Implements a minimal subset of RFC 5545."""

import datetime as dt
import hashlib
import re
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cache import fetch_cached, fetch_many


def _ics_unfold(text: str) -> list[str]:
    # RFC 5545: lines that start with a space or tab are continuations.
    out: list[str] = []
    for raw_line in text.splitlines():
        if raw_line.startswith((" ", "\t")) and out:
            out[-1] += raw_line[1:]
        else:
            out.append(raw_line)
    return out


def _ics_parse_dt(value: str, params: dict[str, str]) -> tuple[object, bool]:
    """Return (datetime-or-date, is_all_day).

    Timed datetimes are returned as *naive local time* on the host running the
    server. Three input forms are handled per RFC 5545:

    - `...Z` suffix: UTC. Convert to host-local and strip tzinfo.
    - `TZID=<IANA name>` parameter: resolve via stdlib ``zoneinfo``, convert to
      host-local, strip tzinfo. If the TZID is unknown (typo, exotic Windows
      name, or a VTIMEZONE-only definition we don't read), fall back to naive
      parsing with a warning so the calendar view stays useful.
    - Neither: "floating" local time. Returned naive as-is.
    """
    is_date = params.get("VALUE") == "DATE" or (len(value) == 8 and "T" not in value)
    if is_date:
        return dt.date(int(value[0:4]), int(value[4:6]), int(value[6:8])), True
    # Timed value: 20260421T140000, 20260421T140000Z, or with a TZID param.
    is_utc = value.endswith("Z")
    if is_utc:
        value = value[:-1]
    naive = dt.datetime.strptime(value, "%Y%m%dT%H%M%S")
    if is_utc:
        return naive.replace(tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None), False
    tzid = params.get("TZID")
    if tzid:
        try:
            zone = ZoneInfo(tzid)
        except ZoneInfoNotFoundError as e:
            sys.stderr.write(
                f"[calendar] unknown TZID {tzid!r} ({e}); treating as floating local time\n"
            )
            return naive, False
        except (ValueError, OSError) as e:
            sys.stderr.write(
                f"[calendar] zoneinfo system error for TZID {tzid!r} "
                f"({type(e).__name__}: {e}); treating as floating local time — "
                f"this likely indicates a missing tzdata package or filesystem issue\n"
            )
            return naive, False
        return naive.replace(tzinfo=zone).astimezone().replace(tzinfo=None), False
    return naive, False


def _ics_unescape(text: str) -> str:
    # One left-to-right pass, so an escaped backslash followed by "n" stays a
    # backslash and an "n" rather than turning into a newline.
    return re.sub(
        r"\\([\\,;nN])",
        lambda m: " " if m.group(1) in "nN" else m.group(1),
        text,
    )


def parse_ics(text: str) -> list[dict]:
    """Parse the VEVENTs of a minimal subset of RFC 5545.

    Each event is a dict with ``summary``, ``start``, ``allDay`` and, when
    present, ``end``, ``uid``, ``status``, ``rrule`` (the raw rule text),
    ``exdates`` (a set of naive-local values), ``recurrenceId`` and
    ``unsupported`` (names of recurrence properties we don't evaluate, such as
    RDATE). Recurrence is evaluated later by ``events_on``.
    """
    lines = _ics_unfold(text)
    events: list[dict] = []
    current: dict | None = None
    nested = 0  # depth of sub-components (VALARM, ...) inside the VEVENT

    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
            nested = 0
            continue
        if line == "END:VEVENT":
            if current is not None:
                is_override = "recurrenceId" in current and "uid" in current
                if "start" in current and ("summary" in current or is_override):
                    events.append(current)
                elif is_override and current.get("status") == "CANCELLED":
                    events.append(current)
            current = None
            continue
        if current is None:
            continue
        if line.startswith("BEGIN:"):
            nested += 1
            continue
        if line.startswith("END:"):
            nested = max(0, nested - 1)
            continue
        if nested:
            continue

        # Property line: NAME[;PARAM=VAL;...]:VALUE
        if ":" not in line:
            continue
        try:
            head, _, value = line.partition(":")
            parts = head.split(";")
            name = parts[0].upper()
            params = {}
            for p in parts[1:]:
                if "=" in p:
                    k, _, v = p.partition("=")
                    params[k.upper()] = v

            if name == "SUMMARY":
                current["summary"] = _ics_unescape(value)
            elif name == "DTSTART":
                current["start"], current["allDay"] = _ics_parse_dt(value, params)
            elif name == "DTEND":
                current["end"], _ = _ics_parse_dt(value, params)
            elif name == "UID":
                current["uid"] = value.strip()
            elif name == "STATUS":
                current["status"] = value.strip().upper()
            elif name == "RRULE":
                current["rrule"] = value.strip()
            elif name == "EXDATE":
                exdates = current.setdefault("exdates", set())
                for item in value.split(","):
                    if item.strip():
                        exdates.add(_ics_parse_dt(item.strip(), params)[0])
            elif name == "RECURRENCE-ID":
                current["recurrenceId"], _ = _ics_parse_dt(value.strip(), params)
            elif name in ("RDATE", "EXRULE"):
                current.setdefault("unsupported", set()).add(name)
        except Exception as e:
            sys.stderr.write(f"[calendar] skipping event due to parse error: {e}\n")
            current = None  # discard this event entirely; END:VEVENT won't append it

    return events


class UnsupportedRule(ValueError):
    """An RRULE (or companion property) this parser does not evaluate.

    ``parts`` names the offending rule parts, for logging.
    """

    def __init__(self, *parts: str):
        super().__init__(", ".join(parts))
        self.parts = parts


_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_FREQS = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
_RULE_PARTS = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "BYMONTHDAY", "BYMONTH", "WKST"}
_MAX_ITERATIONS = 10_000


def _parse_rrule(text: str) -> dict:
    """Split an RRULE value into a dict, raising UnsupportedRule for anything
    outside the supported subset (see ``_occurrences_overlapping``)."""
    rule: dict[str, str] = {}
    for part in text.split(";"):
        if not part:
            continue
        key, sep, val = part.partition("=")
        key = key.strip().upper()
        if not sep or not val:
            raise UnsupportedRule(key or "RRULE")
        rule[key] = val.strip().upper()
    unknown = sorted(set(rule) - _RULE_PARTS)
    if unknown:
        raise UnsupportedRule(*unknown)
    freq = rule.get("FREQ")
    if freq not in _FREQS:
        raise UnsupportedRule(f"FREQ={freq}" if freq else "FREQ")
    if rule.get("WKST", "MO") not in ("MO", "SU"):
        raise UnsupportedRule("WKST")
    allowed = {
        "DAILY": set(),
        "WEEKLY": {"BYDAY"},
        "MONTHLY": {"BYDAY", "BYMONTHDAY"},
        "YEARLY": {"BYMONTH", "BYMONTHDAY"},
    }[freq]
    extra = sorted({"BYDAY", "BYMONTHDAY", "BYMONTH"} & set(rule) - allowed)
    if extra:
        raise UnsupportedRule(*extra)
    if freq == "MONTHLY" and "BYDAY" in rule and "BYMONTHDAY" in rule:
        raise UnsupportedRule("BYDAY", "BYMONTHDAY")
    return rule


def _positive_int(rule: dict, key: str, default: int | None) -> int | None:
    if key not in rule:
        return default
    try:
        n = int(rule[key])
    except ValueError:
        raise UnsupportedRule(key) from None
    if n < 1:
        raise UnsupportedRule(key)
    return n


def _int_list(text: str, key: str, lo: int, hi: int) -> list[int]:
    out = []
    for item in text.split(","):
        try:
            n = int(item)
        except ValueError:
            raise UnsupportedRule(key) from None
        if n == 0 or not lo <= n <= hi:
            raise UnsupportedRule(key)
        out.append(n)
    return out


def _days_in_month(year: int, month: int) -> int:
    nxt = dt.date(year + month // 12, month % 12 + 1, 1)
    return (nxt - dt.timedelta(days=1)).day


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date | None:
    """The n-th (1-based; negative counts from the end) weekday of a month."""
    last = _days_in_month(year, month)
    if n > 0:
        first = dt.date(year, month, 1)
        day = 1 + (weekday - first.weekday()) % 7 + 7 * (n - 1)
    else:
        last_d = dt.date(year, month, last)
        day = last - (last_d.weekday() - weekday) % 7 + 7 * (n + 1)
    return dt.date(year, month, day) if 1 <= day <= last else None


def _as_date(value) -> dt.date:
    return value.date() if isinstance(value, dt.datetime) else value


def _period_dates(rule: dict, dstart: dt.date, k: int) -> tuple[dt.date, list[dt.date]]:
    """(first day of period k, sorted candidate dates in period k)."""
    freq = rule["FREQ"]
    n = rule["_interval"]
    if freq == "DAILY":
        d = dstart + dt.timedelta(days=n * k)
        return d, [d]
    if freq == "WEEKLY":
        week0 = rule["_week0"]
        wkst = _WEEKDAYS[rule.get("WKST", "MO")]
        start = week0 + dt.timedelta(weeks=n * k)
        days = sorted((wd - wkst) % 7 for wd in rule["_byday"])
        return start, [start + dt.timedelta(days=off) for off in days]
    if freq == "MONTHLY":
        months = dstart.month - 1 + n * k
        year, month = dstart.year + months // 12, months % 12 + 1
        last = _days_in_month(year, month)
        out = set()
        if rule["_byday_ord"]:
            for ordinal, wd in rule["_byday_ord"]:
                d = _nth_weekday(year, month, wd, ordinal)
                if d:
                    out.add(d)
        else:
            for md in rule["_bymonthday"]:
                day = md if md > 0 else last + 1 + md
                if 1 <= day <= last:
                    out.add(dt.date(year, month, day))
        return dt.date(year, month, 1), sorted(out)
    # YEARLY
    year = dstart.year + n * k
    start = dt.date(year, 1, 1)
    if dstart.day > _days_in_month(year, dstart.month):
        return start, []  # Feb 29 in a non-leap year
    return start, [dt.date(year, dstart.month, dstart.day)]


def _prepare_rule(rule: dict, dstart: dt.date) -> None:
    """Validate the BY* parts against DTSTART and precompute what
    ``_period_dates`` needs (stored under underscore keys)."""
    freq = rule["FREQ"]
    rule["_interval"] = _positive_int(rule, "INTERVAL", 1)
    rule["_count"] = _positive_int(rule, "COUNT", None)
    if freq == "WEEKLY":
        byday = []
        for code in rule.get("BYDAY", "").split(",") if "BYDAY" in rule else []:
            if code not in _WEEKDAYS:
                raise UnsupportedRule("BYDAY")
            byday.append(_WEEKDAYS[code])
        rule["_byday"] = sorted(set(byday)) or [dstart.weekday()]
        wkst = _WEEKDAYS[rule.get("WKST", "MO")]
        rule["_week0"] = dstart - dt.timedelta(days=(dstart.weekday() - wkst) % 7)
    elif freq == "MONTHLY":
        rule["_byday_ord"] = []
        rule["_bymonthday"] = [dstart.day]
        if "BYDAY" in rule:
            for code in rule["BYDAY"].split(","):
                wd = _WEEKDAYS.get(code[-2:])
                try:
                    ordinal = int(code[:-2])
                except ValueError:
                    raise UnsupportedRule("BYDAY") from None
                if wd is None or ordinal == 0 or not -5 <= ordinal <= 5:
                    raise UnsupportedRule("BYDAY")
                rule["_byday_ord"].append((ordinal, wd))
        elif "BYMONTHDAY" in rule:
            rule["_bymonthday"] = _int_list(rule["BYMONTHDAY"], "BYMONTHDAY", -31, 31)
    elif freq == "YEARLY":
        if "BYMONTH" in rule and _int_list(rule["BYMONTH"], "BYMONTH", 1, 12) != [dstart.month]:
            raise UnsupportedRule("BYMONTH")
        if "BYMONTHDAY" in rule and _int_list(
            rule["BYMONTHDAY"], "BYMONTHDAY", -31, 31
        ) != [dstart.day]:
            raise UnsupportedRule("BYMONTHDAY")


def _first_period(rule: dict, dstart: dt.date, lookback: dt.date) -> int:
    """Index of a period starting on or before ``lookback`` and close to it,
    so a DTSTART years in the past isn't stepped through one period at a time.
    Only valid without COUNT, which needs every candidate's true index."""
    if lookback <= dstart:
        return 0
    n = rule["_interval"]
    freq = rule["FREQ"]
    if freq == "DAILY":
        periods = (lookback - dstart).days // n
    elif freq == "WEEKLY":
        periods = (lookback - rule["_week0"]).days // (7 * n)
    elif freq == "MONTHLY":
        periods = ((lookback.year - dstart.year) * 12 + lookback.month - dstart.month) // n
    else:
        periods = (lookback.year - dstart.year) // n
    return max(0, periods)


def _occurrences_overlapping(ev: dict, today: dt.date) -> list[dict]:
    """Instances of the recurring event ``ev`` that overlap ``today``.

    Each is a copy of ``ev`` with ``start``/``end`` moved to the instance.
    Raises UnsupportedRule for rules outside the supported subset.
    """
    if ev.get("unsupported"):
        raise UnsupportedRule(*sorted(ev["unsupported"]))
    rule = _parse_rrule(ev["rrule"])
    start = ev["start"]
    all_day = bool(ev.get("allDay"))
    end = ev.get("end", start)
    duration = end - start
    dstart = _as_date(start)
    _prepare_rule(rule, dstart)
    count = rule["_count"]

    until = None
    if "UNTIL" in rule:
        try:
            until, _ = _ics_parse_dt(rule["UNTIL"], {})
        except ValueError:
            raise UnsupportedRule("UNTIL") from None

    def past_until(cand) -> bool:
        if until is None:
            return False
        if all_day or not isinstance(until, dt.datetime):
            return _as_date(cand) > _as_date(until)
        return cand > until

    def at(d: dt.date):
        return d if all_day else dt.datetime.combine(d, start.time())

    tomorrow = today + dt.timedelta(days=1)
    exdates = ev.get("exdates", set())
    lookback = today - dt.timedelta(days=max(duration.days, 0) + 1)
    k = 0 if count else _first_period(rule, dstart, lookback)

    out: list[dict] = []
    produced = 0

    def consider(cand) -> bool:
        """Handle one candidate; False once iteration should stop."""
        nonlocal produced
        if _as_date(cand) >= tomorrow or past_until(cand):
            return False
        produced += 1
        if cand not in exdates:
            inst = dict(ev, start=cand, end=cand + duration)
            if _event_occurs_today(inst, today):
                out.append(inst)
        return not (count and produced >= count)

    # DTSTART is always the first instance.
    if not consider(start):
        return out
    for _ in range(_MAX_ITERATIONS):
        period_start, dates = _period_dates(rule, dstart, k)
        k += 1
        if period_start >= tomorrow:
            return out
        for d in dates:
            if d <= dstart:
                continue  # before (or the same as) DTSTART
            if not consider(at(d)):
                return out
    raise UnsupportedRule("COUNT" if count else "RRULE")


def events_on(events: list[dict], today: dt.date) -> list[dict]:
    """The parsed events (one-offs and recurrence instances) that overlap
    ``today``, with cancellations, EXDATEs and RECURRENCE-ID overrides
    applied. Series with unsupported rules are skipped whole and logged."""
    series: dict[str, list[dict]] = {}
    for ev in events:
        if ev.get("rrule") and "recurrenceId" not in ev and ev.get("uid"):
            series.setdefault(ev["uid"], []).append(ev)

    out: list[dict] = []
    skipped = 0
    skipped_parts: set[str] = set()
    unsupported_uids: set[str] = set()

    # Overrides first: they remove their instance from the series.
    overrides: list[dict] = []
    for ev in events:
        if "recurrenceId" not in ev:
            continue
        parents = series.get(ev.get("uid", ""))
        if parents:
            for parent in parents:
                parent.setdefault("exdates", set()).add(ev["recurrenceId"])
            if "summary" not in ev:
                ev["summary"] = parents[0].get("summary", "")
        overrides.append(ev)

    for ev in events:
        if ev.get("status") == "CANCELLED" or "start" not in ev:
            continue
        if "recurrenceId" in ev:
            continue  # handled after the series, below
        if not ev.get("rrule"):
            if ev.get("unsupported"):
                # RDATE/EXRULE without RRULE still describes a recurrence set.
                skipped += 1
                skipped_parts.update(ev["unsupported"])
                unsupported_uids.add(ev.get("uid", ""))
                continue
            if _event_occurs_today(ev, today):
                out.append(ev)
            continue
        try:
            out.extend(_occurrences_overlapping(ev, today))
        except UnsupportedRule as e:
            skipped += 1
            skipped_parts.update(e.parts)
            unsupported_uids.add(ev.get("uid", ""))

    for ev in overrides:
        if ev.get("status") == "CANCELLED" or "start" not in ev:
            continue
        if ev.get("uid") in unsupported_uids:
            continue  # never show part of a series we can't evaluate
        if _event_occurs_today(ev, today):
            out.append(ev)

    if skipped:
        sys.stderr.write(
            f"[calendar] skipped {skipped} recurring series with unsupported rules: "
            f"{', '.join(sorted(skipped_parts))}\n"
        )
    return out


def _event_occurs_today(ev: dict, today: dt.date) -> bool:
    start = ev["start"]
    end = ev.get("end", start)
    # All-day events: iCal DTEND is exclusive (next day). Treat missing end as same day.
    start_d = (
        start
        if isinstance(start, dt.date) and not isinstance(start, dt.datetime)
        else start.date()
    )
    end_d = (
        end
        if isinstance(end, dt.date) and not isinstance(end, dt.datetime)
        else end.date()
    )
    if ev.get("allDay"):
        # DTEND is exclusive for all-day per RFC 5545
        return start_d <= today < end_d if end_d > start_d else start_d == today
    return _timed_overlaps_day(start, end, today)


def _timed_overlaps_day(start: dt.datetime, end: dt.datetime, day: dt.date) -> bool:
    """True if the timed span [start, end) overlaps ``day``.

    A timed DTEND is exclusive, so an event ending exactly at midnight does
    not spill into the next day. A zero-length event (or one with no DTEND)
    occurs on the day its start falls on.
    """
    day_start = dt.datetime.combine(day, dt.time.min)
    day_end = day_start + dt.timedelta(days=1)
    if end == start:
        return day_start <= start < day_end
    return start < day_end and end > day_start


def _redact_url(url: str) -> str:
    h = hashlib.sha256(url.encode()).hexdigest()[:8]
    return f"<sha256:{h}>"


def _validate_ics(raw: bytes) -> None:
    # parse_ics is lenient and would turn an HTML login/error page into zero
    # events; reject it so the last good calendar keeps being served.
    if b"BEGIN:VCALENDAR" not in raw[:1024]:
        raise ValueError("no BEGIN:VCALENDAR")


def _dedupe_key(ev: dict, start, end) -> tuple:
    """Identity of one occurrence across calendars: UID + start when the
    event has a UID (RFC 5545 makes it globally unique), otherwise its
    summary and times."""
    if ev.get("uid"):
        return ("uid", ev["uid"], start)
    return ("fields", ev.get("summary", ""), start, end, bool(ev.get("allDay")))


def fetch_calendar(urls: list[str]) -> tuple[list[dict], int]:
    """Today's events from every URL, plus how many sources failed.

    A source fails only when ``fetch_cached`` raised, i.e. there was no usable
    body at all; a stale body served as a fallback, or a valid calendar with
    nothing on today, counts as a success.
    """
    today = dt.date.today()

    def fetch_one(indexed):
        idx, url = indexed
        try:
            return fetch_cached(url, ttl_seconds=300, validate=_validate_ics,
                                stale_while_revalidate=True)
        except Exception as e:
            sys.stderr.write(f"[calendar] fetch failed for url #{idx} ({_redact_url(url)}): {e}\n")
            return None

    all_events: list[dict] = []
    seen: set[tuple] = set()
    failed_sources = 0
    # Fetched concurrently so one slow calendar doesn't hold up the others.
    for idx, raw in enumerate(fetch_many(fetch_one, enumerate(urls))):
        if raw is None:
            failed_sources += 1
            continue
        text = raw.decode("utf-8", errors="replace")
        for ev in events_on(parse_ics(text), today):
            start = ev["start"]
            end = ev.get("end", start)
            # The same event often appears in several subscribed calendars
            # (e.g. a personal one that also includes a shared one). Keep the
            # first copy, in config order. The start is part of the key so a
            # recurring series' instances aren't collapsed into one.
            key = _dedupe_key(ev, start, end)
            if key in seen:
                continue
            seen.add(key)
            all_events.append(
                {
                    "summary": ev["summary"],
                    "start": start.isoformat(),
                    "end": end.isoformat() if hasattr(end, "isoformat") else str(end),
                    "allDay": bool(ev.get("allDay")),
                    "source": idx,
                }
            )

    # All-day first, then by start time.
    all_events.sort(key=lambda e: (not e["allDay"], e["start"]))
    return all_events, failed_sources
