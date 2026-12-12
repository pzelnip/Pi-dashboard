"""Config loader: reads config.json plus optional config.local.json overlay."""

import json
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
LOCAL_CONFIG_PATH = os.path.join(HERE, "config.local.json")

# Extensions we're willing to serve as the page background. The path comes from
# config (trusted input), but keeping this to image types means a typo can't
# turn /api/background into a way to read arbitrary files off the Pi.
BACKGROUND_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp"}

# Serialize writes to config.local.json so concurrent requests don't clobber.
_local_config_lock = threading.Lock()


def _merge_dicts(base: dict, overlay: dict) -> dict:
    """Recursively merge overlay into base. Lists and scalars in overlay replace base."""
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge_dicts(out[key], value)
        else:
            out[key] = value
    return out


# Why the last load_config() ignored config.local.json (None when it was
# fine), for /api/debug. _last_logged_error keeps stderr to one line per
# distinct problem rather than one per request.
LOCAL_CONFIG_ERROR: str | None = None
_last_logged_error: str | None = None
_error_lock = threading.Lock()

_MALFORMED_LOCAL = "config.local.json is malformed; fix it before editing countdowns"


def _load_base_config() -> dict:
    # The committed config is loaded strictly: if it's broken, that should be
    # a loud error, not a silently different dashboard.
    with open(CONFIG_PATH) as f:
        return json.load(f)


def _record_local_config_error(error: str | None) -> None:
    global LOCAL_CONFIG_ERROR, _last_logged_error
    with _error_lock:
        LOCAL_CONFIG_ERROR = error
        if error == _last_logged_error:
            return
        if error is not None:
            sys.stderr.write(f"[config] ignoring malformed config.local.json: {error}\n")
        elif _last_logged_error is not None:
            sys.stderr.write("[config] config.local.json OK again\n")
        _last_logged_error = error


def load_config() -> dict:
    """config.json with config.local.json merged on top.

    The overlay is the hand-edited file, so a mistake in it (bad JSON, not an
    object, unreadable) must not blank the kiosk: it is ignored, the base
    config is returned, and the problem is kept in LOCAL_CONFIG_ERROR. Writes
    never take this lenient path; see _read_local_config_strict.
    """
    cfg = _load_base_config()
    try:
        local = load_local_config()
        if not isinstance(local, dict):
            raise ValueError(f"top level is {type(local).__name__}, not an object")
    except (OSError, ValueError) as e:  # JSONDecodeError is a ValueError
        _record_local_config_error(str(e))
        return cfg
    _record_local_config_error(None)
    return _merge_dicts(cfg, local)


def resolve_background_image(cfg: dict):
    """Absolute path to the configured background image, or None.

    `background.image` points at a file on the machine running the dashboard
    (the Pi), not a URL. `~` is expanded and relative paths resolve against
    src/. A missing/blank setting, a path that doesn't exist, or a non-image
    extension all return None — a bad path just falls back to the plain dark
    background rather than breaking the page.
    """
    raw = (cfg.get("background") or {}).get("image") or ""
    raw = raw.strip()
    if not raw:
        return None
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        path = os.path.join(HERE, path)
    path = os.path.realpath(path)
    if os.path.splitext(path)[1].lower() not in BACKGROUND_IMAGE_EXTS:
        return None
    if not os.path.isfile(path):
        return None
    return path


def _clamped_number(value, low: float, high: float, default: float) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return default
    return max(low, min(high, float(value)))


def background_settings(cfg: dict) -> dict:
    """Client-facing background block for /api/config: {enabled, dim, blur}.

    The image path itself is deliberately not exposed — the frontend just
    points at /api/background. Values are clamped here so the browser can
    apply them straight into CSS custom properties without re-validating.
    """
    bg = cfg.get("background") or {}
    return {
        "enabled": resolve_background_image(cfg) is not None,
        "dim": _clamped_number(bg.get("dim"), 0.0, 0.95, 0.45),
        "blur": _clamped_number(bg.get("blur"), 0, 60, 18),
    }


def load_local_config() -> dict:
    """Read config.local.json or return empty dict if it doesn't exist."""
    if os.path.isfile(LOCAL_CONFIG_PATH):
        with open(LOCAL_CONFIG_PATH) as f:
            return json.load(f)
    return {}


def save_local_config(cfg: dict) -> None:
    """Atomically write config.local.json (thread-safe)."""
    with _local_config_lock:
        _write_local_config(cfg)


def _write_local_config(cfg: dict) -> None:
    tmp = LOCAL_CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, LOCAL_CONFIG_PATH)


def update_countdowns(change) -> list[dict]:
    """Apply *change* to the effective countdown list and save the result to
    config.local.json, which then replaces any base list.

    The read, the change and the write all happen under one lock, so two
    concurrent edits can't each start from the same list and lose the other's
    change. *change* takes the current list and returns the new one; it may
    raise ValueError to abort without writing anything.
    """
    with _local_config_lock:
        # Strict: a malformed overlay aborts here, before any write, rather
        # than being treated as {} (which would overwrite the user's file) or
        # read through load_config's base-only fallback (which would save a
        # list missing their local countdowns).
        local_cfg = _read_local_config_strict()
        effective = _merge_dicts(_load_base_config(), local_cfg)
        countdowns = list(effective.get("countdowns", []) or [])
        new_list = change(countdowns)
        local_cfg["countdowns"] = new_list
        _write_local_config(local_cfg)
    return new_list


def _read_local_config_strict() -> dict:
    """config.local.json for a read-modify-write: {} when absent, ValueError
    when it can't be parsed or isn't a JSON object."""
    try:
        local = load_local_config()
    except ValueError as e:
        raise ValueError(_MALFORMED_LOCAL) from e
    if not isinstance(local, dict):
        raise ValueError(_MALFORMED_LOCAL)
    return local
