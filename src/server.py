#!/usr/bin/env python3
"""Dashboard server: serves ./public and proxies a handful of API endpoints.

This file is the entry point and HTTP routing layer. The real work lives in:
  - cache.py          — in-memory TTL cache with stale-on-failure fallback
  - config.py         — config.json + config.local.json overlay
  - sysinfo.py        — host load / memory / temperature for /api/debug
  - parsers/nhl.py    — NHL schedule
  - parsers/weather.py — Open-Meteo
  - parsers/rss.py    — RSS 2.0 + Atom
  - parsers/calendar.py — iCalendar (.ics)
"""

import json
import mimetypes
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cache
from config import (
    HERE,
    background_settings,
    load_config,
    resolve_background_image,
    update_countdowns,
)
from parsers.calendar import fetch_calendar
from parsers.nhl import fetch_nhl, nhl_overview
from parsers.rss import fetch_rss_aggregated, mark_stale_feeds
from parsers.weather import fetch_weather
from sysinfo import system_health

PUBLIC_DIR = os.path.join(HERE, "public")
PUBLIC_REAL = os.path.realpath(PUBLIC_DIR)
PORT = int(os.environ.get("DASHBOARD_PORT", "8080"))

# Repo root is the parent of src/. The update script and its log live there:
# update-dashboard.sh is admin/deployment tooling (not Pi-runtime code), and
# the Pi cron writes update.log next to the script per deployment.md.
REPO_ROOT = os.path.dirname(HERE)


def _current_version() -> str:
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=HERE,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return sha.decode().strip()
    except Exception:
        return str(int(time.time()))


def _latest_commit() -> tuple[float | None, str]:
    try:
        out = subprocess.check_output(
            ["git", "log", "-1", "--format=%ct%n%s", "HEAD"],
            cwd=HERE,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).decode().strip().split("\n", 1)
        return float(out[0]), (out[1] if len(out) > 1 else "")
    except Exception:
        return None, ""


VERSION = _current_version()
LATEST_COMMIT_AT, LATEST_COMMIT_SUBJECT = _latest_commit()
SERVER_STARTED_AT = time.time()

# Held while update-dashboard.sh is running so concurrent POST /api/update
# requests don't fan out into multiple git pull / restart attempts.
_update_lock = threading.Lock()
UPDATE_LOG_PATH = os.path.join(REPO_ROOT, "update.log")
UPDATE_SCRIPT_PATH = os.path.join(REPO_ROOT, "update-dashboard.sh")


# ---------- Server time ----------


def pi_time(now: float | None = None) -> dict:
    """The server's clock and UTC offset, for the frontend clock.

    The clock shows the Pi's time on every device, so it can't trust the
    browser's clock or time-zone rules (Chromium bundles its own, which went
    stale when BC dropped DST). `nextChange` is the first offset change in the
    next two days, so a browser between polls still flips at the right moment.
    """
    if now is None:
        now = time.time()
    offset = time.localtime(now).tm_gmtoff
    next_change = None
    # Offset changes fall on quarter-hour boundaries: check each one.
    start = (int(now) // 900 + 1) * 900
    for t in range(start, start + 2 * 86400, 900):
        later = time.localtime(t).tm_gmtoff
        if later != offset:
            next_change = {"at": t * 1000, "offsetMinutes": later // 60}
            break
    return {"now": round(now * 1000), "offsetMinutes": offset // 60,
            "nextChange": next_change}


# ---------- Countdown date validation ----------


_ANNUAL_DATE_RE = re.compile(r"\d{2}-\d{2}")


def _valid_countdown_date(date_str: str) -> bool:
    """Validate a countdown date: YYYY-MM-DD or MM-DD (annual)."""
    # Annual format: MM-DD
    if _ANNUAL_DATE_RE.fullmatch(date_str):
        month, day = int(date_str[:2]), int(date_str[3:5])
        if not (1 <= month <= 12):
            return False
        # Allow Feb 29 for leap-day annual events; the frontend resolves to
        # the next year where the date is valid.
        max_days = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        return 1 <= day <= max_days[month - 1]
    # Standard format: YYYY-MM-DD
    try:
        dt.date.fromisoformat(date_str)
        return True
    except ValueError:
        return False


# Cap on the stored icon length. An emoji can span several code points (skin
# tone / ZWJ sequences, regional-indicator flags), so this is deliberately
# generous while still rejecting anything that's clearly not a single glyph.
_MAX_ICON_LEN = 8


def _clean_countdown_icon(raw) -> str:
    """Normalise a user-supplied icon to a stored value.

    Returns the stripped icon string, or "" when absent/blank so callers can
    simply omit the key and let the frontend fall back to the default glyph.
    """
    if not isinstance(raw, str):
        return ""
    return raw.strip()


def _countdown_sort_key(c: dict[str, str]) -> tuple[int, str]:
    """Sort key: annual (MM-DD) events first in ascending order, then full
    dates (YYYY-MM-DD) in ascending order.

    Entries with missing or invalid ``date`` values are placed in the
    full-date group and sorted lexicographically among them (effectively
    last, since valid YYYY-MM-DD strings sort before empty/malformed ones
    only if shorter).
    """
    date = c.get("date", "")
    if _ANNUAL_DATE_RE.fullmatch(date):
        return (0, date)
    return (1, date)


# ---------- HTTP handler ----------


# Countdown bodies are well under 1 KB.
MAX_BODY_BYTES = 16 * 1024


class BodyError(ValueError):
    """A request body that can't be read (bad or oversized Content-Length)."""


# 4 items per page, and the 4 * N most recent articles across all N feeds —
# so there are still N pages, but each can mix feeds. Every page goes out in
# one /api/rss response; the browser pages through them itself, so rotating
# needs no request.
RSS_PAGE_SIZE = 4


def select_rss_items(feeds: list[dict], stats: dict[str, dict] | None = None) -> list[dict]:
    """The articles the RSS panel shows. /api/debug calls this too, with
    *stats* (see ``fetch_rss_aggregated``), so its counts match the panel."""
    items = fetch_rss_aggregated(feeds, items_per_feed=RSS_PAGE_SIZE, stats=stats)
    return mark_stale_feeds(items)


def rss_feed_report(feeds: list[dict]) -> dict[str, dict]:
    """Per feed URL: how many articles the feed has and how many of them the
    panel shows, plus why it shows none (fetch failed / hidden as stale)."""
    stats: dict[str, dict] = {}
    items = select_rss_items(feeds, stats)
    shown: dict[str, int] = {}
    for it in items:
        if not it.get("stale"):  # the synthetic warning isn't an article
            shown[it["feedName"]] = shown.get(it["feedName"], 0) + 1
    report = {}
    for feed in feeds:
        s = stats.get(feed["url"]) or {"articles": None, "hidden": False, "newestDays": None}
        report[feed["url"]] = {
            "name": feed.get("name", feed["url"]),
            "articles": s["articles"],
            "shown": shown.get(feed.get("name", feed["url"]), 0),
            "hidden": s["hidden"],
            "newestDays": s["newestDays"],
        }
    return report


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, message: str):
        # HTTP 200 with {error} so the frontend can render an inline error
        # without losing whatever's already on screen. Last-good data is
        # already served transparently via fetch_cached's stale fallback.
        self._send_json({"error": message}, status=200)

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        full = os.path.realpath(os.path.join(PUBLIC_DIR, rel_path))
        if os.path.commonpath([full, PUBLIC_REAL]) != PUBLIC_REAL or not os.path.isfile(full):
            self.send_error(404, "Not Found")
            return
        self._send_file(full)

    def _send_file(self, full: str):
        # no-cache + ETag: the browser keeps a copy but revalidates it on every
        # load, so edits still show on the next reload without a restart, while
        # an unchanged file costs a 304 instead of a re-read and re-send.
        st = os.stat(full)
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if etag in (self.headers.get("If-None-Match") or ""):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        ctype, _ = mimetypes.guess_type(full)
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/api/version":
            self._send_json({"version": VERSION})
            return
        if path == "/api/time":
            self._send_json(pi_time())
            return

        try:
            cfg = load_config()
        except Exception as e:
            self._send_error_json(f"config error: {e}")
            return

        handler = self._GET_ROUTES.get(path)
        if handler:
            handler(self, cfg, query)
        else:
            self._serve_static(path)

    def _get_debug(self, cfg, query):
        now = time.time()
        cal_url_set = set((cfg.get("calendar") or {}).get("urls") or [])
        with cache._cache_lock:
            cache_entries = [
                {"url": u, "ttlRemaining": round(exp - now, 1)}
                for u, (exp, _body) in cache._cache.items()
                if u not in cal_url_set
            ]
        # RSS feeds get article counts in place of their TTL. A feed whose
        # fetch failed has no cache entry, so it's added here — otherwise the
        # feed most in need of explaining would be missing from the list.
        try:
            rss_report = rss_feed_report(cfg.get("rss", []) or [])
        except Exception:
            rss_report = {}
        cached_urls = {e["url"] for e in cache_entries}
        for e in cache_entries:
            if e["url"] in rss_report:
                e["rss"] = rss_report[e["url"]]
        for url, info in rss_report.items():
            if url not in cached_urls:
                cache_entries.append({"url": url, "ttlRemaining": None, "rss": info})
        cache_entries.sort(key=lambda e: e["url"])
        self._send_json(
            {
                "version": VERSION,
                "versionShort": VERSION[:7],
                "serverStartedAt": SERVER_STARTED_AT,
                "latestCommitAt": LATEST_COMMIT_AT,
                "latestCommitSubject": LATEST_COMMIT_SUBJECT,
                "pythonVersion": platform.python_version(),
                "platform": platform.platform(),
                "rssFeedCount": len(cfg.get("rss", []) or []),
                "calendarUrlCount": len(cal_url_set),
                # Both the raw setting and the resolved path: when a
                # background doesn't show up, the usual cause is a path
                # typo, and seeing "configured but unresolved" says so.
                "backgroundConfigured": (cfg.get("background") or {}).get("image") or "",
                "backgroundImage": resolve_background_image(cfg) or "",
                "cache": cache_entries,
                "system": system_health(),
            }
        )

    def _get_logs(self, cfg, query):
        which = (query.get("which", [""])[0] or "").lower()
        if which not in ("service", "update"):
            self._send_error_json("which must be 'service' or 'update'")
            return
        try:
            lines_arg = int(query.get("lines", ["200"])[0])
        except ValueError:
            lines_arg = 200
        lines_arg = max(1, min(lines_arg, 2000))

        if which == "service":
            # No shell — argv list keeps `lines_arg` from being injected.
            try:
                out = subprocess.run(
                    [
                        "journalctl",
                        "-u",
                        "dashboard.service",
                        "-n",
                        str(lines_arg),
                        "--no-pager",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except FileNotFoundError:
                self._send_error_json("journalctl not available on this host")
                return
            except subprocess.TimeoutExpired:
                self._send_error_json("journalctl timed out")
                return
            if out.returncode != 0:
                self._send_error_json(
                    f"journalctl failed: {out.stderr.strip() or 'unknown error'}"
                )
                return
            lines = out.stdout.splitlines()
            self._send_json(
                {
                    "lines": lines[-lines_arg:],
                    "source": "journalctl -u dashboard.service",
                    "truncated": False,
                }
            )
            return

        # which == "update"
        if not os.path.isfile(UPDATE_LOG_PATH):
            self._send_json(
                {
                    "lines": [],
                    "source": f"file:{UPDATE_LOG_PATH}",
                    "truncated": False,
                    "note": "no log yet",
                }
            )
            return
        try:
            with open(UPDATE_LOG_PATH, "rb") as f:
                # Cheap tail: read last 256KB and split. update.log is
                # plain text and grows slowly so this is fine.
                f.seek(0, os.SEEK_END)
                size = f.tell()
                chunk = 256 * 1024
                f.seek(max(0, size - chunk))
                raw = f.read()
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            truncated = size > chunk
            self._send_json(
                {
                    "lines": lines[-lines_arg:],
                    "source": f"file:{UPDATE_LOG_PATH}",
                    "truncated": truncated,
                }
            )
        except Exception as e:
            self._send_error_json(f"failed to read update log: {e}")

    def _get_config(self, cfg, query):
        # Expose only the client-relevant subset of config.
        cal_urls = (cfg.get("calendar") or {}).get("urls") or []
        self._send_json(
            {
                "rotation": cfg.get("rotation", {"rssSeconds": 30}),
                "calendar": {"enabled": bool(cal_urls)},
                "countdowns": cfg.get("countdowns", []) or [],
                "background": background_settings(cfg),
                # Visual-effects defaults (effects.preset); per-browser
                # overrides live in the frontend (URL / localStorage).
                "effects": cfg.get("effects") or {},
            }
        )

    def _get_background(self, cfg, query):
        # The wallpaper behind the whole layout. Lives outside public/ —
        # it's a file on the Pi named by config, not a checked-in asset.
        img = resolve_background_image(cfg)
        if not img:
            self.send_error(404, "Not Found")
            return
        self._send_file(img)

    def _get_nhl(self, cfg, query):
        date_override = query.get("date", [None])[0]
        favorites = cfg.get("nhl", {}).get("favorites", []) or []
        try:
            if date_override:
                # Debug override: single-day response, no yesterday view.
                games = fetch_nhl(date_override, favorites)
                has_live = any(g["state"] in ("LIVE", "CRIT") for g in games)
                self._send_json(
                    {
                        "today": {"date": date_override, "games": games},
                        "yesterday": None,
                        "hasLiveToday": has_live,
                    }
                )
            else:
                season_start = cfg.get("nhl", {}).get("seasonStart") or None
                self._send_json(nhl_overview(favorites, season_start))
        except Exception as e:
            self._send_error_json(str(e))

    def _get_weather(self, cfg, query):
        w = cfg.get("weather", {})
        lat, lon = w.get("latitude"), w.get("longitude")
        if lat is None or lon is None:
            self._send_error_json("weather lat/lon missing in config.json")
            return
        try:
            payload = {
                "label": w.get("label", ""),
                "latitude": lat,
                "longitude": lon,
                **fetch_weather(lat, lon),
            }
            self._send_json(payload)
        except Exception as e:
            self._send_error_json(str(e))

    def _get_rss(self, cfg, query):
        feeds = cfg.get("rss", []) or []
        if not feeds:
            self._send_error_json("no rss feeds configured")
            return
        try:
            self._send_json({"pageSize": RSS_PAGE_SIZE, "items": select_rss_items(feeds)})
        except Exception as e:
            self._send_error_json(str(e))

    def _get_calendar(self, cfg, query):
        cal_urls = (cfg.get("calendar") or {}).get("urls") or []
        if not cal_urls:
            self._send_json(
                {
                    "enabled": False,
                    "events": [],
                    "date": dt.date.today().isoformat(),
                }
            )
            return
        try:
            events, failed = fetch_calendar(cal_urls)
            if failed == len(cal_urls):
                # Counts only: calendar URLs carry secret tokens.
                n = len(cal_urls)
                self._send_error_json(f"calendar unavailable ({n} of {n} sources failed)")
                return
            self._send_json(
                {
                    "enabled": True,
                    "events": events,
                    "failedSources": failed,
                    "date": dt.date.today().isoformat(),
                }
            )
        except Exception as e:
            self._send_error_json(str(e))

    def _get_countdowns(self, cfg, query):
        # The effective (merged) list for the debug UI: the same one the
        # dashboard shows, since a local list replaces the base one.
        effective = sorted(cfg.get("countdowns", []) or [], key=_countdown_sort_key)
        self._send_json({"countdowns": effective})

    # GET /api/* path -> handler(self, cfg, query); anything else is a static
    # file. /api/version and /api/time are answered before config loads (see
    # do_GET).
    _GET_ROUTES = {
        "/api/debug": _get_debug,
        "/api/logs": _get_logs,
        "/api/config": _get_config,
        "/api/background": _get_background,
        "/api/nhl": _get_nhl,
        "/api/weather": _get_weather,
        "/api/rss": _get_rss,
        "/api/calendar": _get_calendar,
        "/api/countdowns": _get_countdowns,
    }

    def do_POST(self):
        # No CSRF token / auth: dashboard runs LAN-only with no users beyond
        # its own kiosk tab. Adding a token would be theatre.
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/countdowns":
            self._handle_add_countdown()
            return

        if parsed.path != "/api/update":
            self.send_error(404, "Not Found")
            return

        if not os.path.isfile(UPDATE_SCRIPT_PATH):
            self._send_error_json(f"update script not found at {UPDATE_SCRIPT_PATH}")
            return

        if not _update_lock.acquire(blocking=False):
            self._send_error_json("update already running")
            return
        try:
            # Detached so the script can outlive this request — its
            # systemctl restart will kill us mid-flight, which is fine. The
            # frontend's /api/version poll picks up the new SHA and reloads.
            subprocess.Popen(
                ["/usr/bin/env", "bash", UPDATE_SCRIPT_PATH, "--force"],
                cwd=REPO_ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._send_json({"started": True})
        except Exception as e:
            self._send_error_json(f"failed to start update: {e}")
        finally:
            # Release immediately — Popen returns as soon as the child
            # forks, so the lock would otherwise just be held for the
            # ~milliseconds of subprocess startup. The script's own pid
            # file or systemd state is the real concurrency boundary,
            # and update-dashboard.sh is idempotent (it no-ops when
            # already at HEAD).
            _update_lock.release()

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/countdowns":
            self._handle_delete_countdown()
            return
        self.send_error(404, "Not Found")

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/countdowns":
            self._handle_edit_countdown()
            return
        self.send_error(404, "Not Found")

    def _read_body_json(self):
        """Read and parse the request body as JSON (None when there is none).

        Content-Length is validated before reading: a negative value would
        make rfile.read() block until the client disconnects, and a huge one
        would buffer whatever the client sends.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            raise BodyError("invalid Content-Length") from None
        if length < 0:
            raise BodyError("invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise BodyError("request body too large")
        if length == 0:
            return None
        raw = self.rfile.read(length)
        return json.loads(raw)

    def _read_json_object(self) -> dict | None:
        """The request body as a JSON object, or None after sending an inline
        error (bad Content-Length, invalid JSON, or not an object)."""
        try:
            data = self._read_body_json()
        except BodyError as e:
            self._send_error_json(str(e))
            return None
        except (json.JSONDecodeError, ValueError):
            self._send_error_json("invalid JSON body")
            return None
        if not data or not isinstance(data, dict):
            self._send_error_json("request body must be a JSON object")
            return None
        return data

    def _handle_add_countdown(self):
        data = self._read_json_object()
        if data is None:
            return
        date_str = (data.get("date") or "").strip()
        title = (data.get("title") or "").strip()
        if not date_str or not title:
            self._send_error_json("both 'date' (YYYY-MM-DD or MM-DD) and 'title' are required")
            return
        # Validate date format: YYYY-MM-DD or MM-DD (annual)
        if not _valid_countdown_date(date_str):
            self._send_error_json(
                "date must be in YYYY-MM-DD or MM-DD (annual) format"
            )
            return
        if len(title) > 100:
            self._send_error_json("title must be 100 characters or fewer")
            return
        icon = _clean_countdown_icon(data.get("icon"))
        if len(icon) > _MAX_ICON_LEN:
            self._send_error_json(f"icon must be {_MAX_ICON_LEN} characters or fewer")
            return

        new_entry = {"date": date_str, "title": title}
        if icon:
            new_entry["icon"] = icon

        def add(countdowns):
            # Avoid exact duplicates
            if any(c.get("date") == date_str and c.get("title") == title for c in countdowns):
                raise ValueError("countdown already exists")
            return sorted(countdowns + [new_entry], key=_countdown_sort_key)

        self._save_countdowns(add)

    def _handle_delete_countdown(self):
        data = self._read_json_object()
        if data is None:
            return
        date_str = (data.get("date") or "").strip()
        title = (data.get("title") or "").strip()
        if not date_str or not title:
            self._send_error_json("both 'date' and 'title' are required")
            return

        def delete(countdowns):
            new_list = [c for c in countdowns
                        if not (c.get("date") == date_str and c.get("title") == title)]
            if len(new_list) == len(countdowns):
                raise ValueError("countdown not found")
            return new_list

        self._save_countdowns(delete)

    def _handle_edit_countdown(self):
        data = self._read_json_object()
        if data is None:
            return
        old_date = (data.get("oldDate") or "").strip()
        old_title = (data.get("oldTitle") or "").strip()
        new_date = (data.get("newDate") or "").strip()
        new_title = (data.get("newTitle") or "").strip()
        if not old_date or not old_title or not new_date or not new_title:
            self._send_error_json("oldDate, oldTitle, newDate, and newTitle are all required")
            return
        if not _valid_countdown_date(new_date):
            self._send_error_json(
                "newDate must be in YYYY-MM-DD or MM-DD (annual) format"
            )
            return
        if len(new_title) > 100:
            self._send_error_json("title must be 100 characters or fewer")
            return
        new_icon = _clean_countdown_icon(data.get("newIcon"))
        if len(new_icon) > _MAX_ICON_LEN:
            self._send_error_json(f"icon must be {_MAX_ICON_LEN} characters or fewer")
            return

        def edit(countdowns):
            for i, c in enumerate(countdowns):
                if c.get("date") == old_date and c.get("title") == old_title:
                    entry = {"date": new_date, "title": new_title}
                    # Empty icon clears any previous one (revert to default glyph).
                    if new_icon:
                        entry["icon"] = new_icon
                    countdowns[i] = entry
                    return sorted(countdowns, key=_countdown_sort_key)
            raise ValueError("original countdown not found")

        self._save_countdowns(edit)

    def _save_countdowns(self, change):
        """Apply a countdown change via config.update_countdowns and reply with
        the new list, or with the change's ValueError as an inline error."""
        try:
            countdowns = update_countdowns(change)
        except ValueError as e:
            self._send_error_json(str(e))
            return
        self._send_json({"ok": True, "countdowns": countdowns})


def main():
    if not os.path.isdir(PUBLIC_DIR):
        os.makedirs(PUBLIC_DIR, exist_ok=True)
    server = ThreadingHTTPServer(("", PORT), DashboardHandler)
    print(f"Dashboard running at http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.shutdown()


if __name__ == "__main__":
    main()
