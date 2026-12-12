"""Countdown entries: validation, ordering, and the list changes behind the
/api/countdowns add/edit/delete endpoints.

Entries are ``{"date", "title"[, "icon"]}`` dicts, identified by their
``(date, title)`` pair. The changes returned by ``add``/``edit``/``delete``
are callables for ``config.update_countdowns``; they raise ``ValueError`` with
a user-facing message to abort without writing.
"""

import datetime as dt
import re
from collections.abc import Callable

_ANNUAL_DATE_RE = re.compile(r"\d{2}-\d{2}")

# Cap on the stored icon length. An emoji can span several code points (skin
# tone / ZWJ sequences, regional-indicator flags), so this is deliberately
# generous while still rejecting anything that's clearly not a single glyph.
MAX_ICON_LEN = 8

MAX_TITLE_LEN = 100

Change = Callable[[list[dict]], list[dict]]


def valid_date(date_str: str) -> bool:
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


def clean_icon(raw) -> str:
    """Normalise a user-supplied icon to a stored value.

    Returns the stripped icon string, or "" when absent/blank so callers can
    simply omit the key and let the frontend fall back to the default glyph.
    """
    if not isinstance(raw, str):
        return ""
    return raw.strip()


def sort_key(c: dict) -> tuple[int, str]:
    """Sort key: annual ``MM-DD`` entries first, then ``YYYY-MM-DD`` entries,
    each group in ascending order. A missing or malformed date sorts with the
    full dates, by its string value."""
    date = c.get("date", "")
    if _ANNUAL_DATE_RE.fullmatch(date):
        return (0, date)
    return (1, date)


def validate_entry(date: str, title: str, icon, date_field: str = "date") -> dict:
    """Build a stored entry from already-stripped ``date``/``title`` and a raw
    ``icon``, raising ValueError with a user-facing message if any is invalid.
    ``date_field`` names the date in the message (``newDate`` for edits)."""
    if not valid_date(date):
        raise ValueError(f"{date_field} must be in YYYY-MM-DD or MM-DD (annual) format")
    if len(title) > MAX_TITLE_LEN:
        raise ValueError(f"title must be {MAX_TITLE_LEN} characters or fewer")
    icon = clean_icon(icon)
    if len(icon) > MAX_ICON_LEN:
        raise ValueError(f"icon must be {MAX_ICON_LEN} characters or fewer")
    entry = {"date": date, "title": title}
    if icon:
        entry["icon"] = icon
    return entry


def _same(c: dict, date: str, title: str) -> bool:
    return c.get("date") == date and c.get("title") == title


def add(entry: dict) -> Change:
    def change(countdowns):
        if any(_same(c, entry["date"], entry["title"]) for c in countdowns):
            raise ValueError("countdown already exists")
        return sorted(countdowns + [entry], key=sort_key)
    return change


def edit(old_date: str, old_title: str, entry: dict) -> Change:
    """Replace the entry identified by (old_date, old_title) with ``entry``.

    The new identity must not collide with any *other* entry, or the two could
    no longer be told apart by edit/delete. An empty icon clears any previous
    one (the frontend falls back to the default glyph)."""
    def change(countdowns):
        for i, c in enumerate(countdowns):
            if _same(c, old_date, old_title):
                break
        else:
            raise ValueError("original countdown not found")
        if any(_same(other, entry["date"], entry["title"])
               for j, other in enumerate(countdowns) if j != i):
            raise ValueError("countdown already exists")
        countdowns[i] = entry
        return sorted(countdowns, key=sort_key)
    return change


def delete(date: str, title: str) -> Change:
    def change(countdowns):
        new_list = [c for c in countdowns if not _same(c, date, title)]
        if len(new_list) == len(countdowns):
            raise ValueError("countdown not found")
        return new_list
    return change
