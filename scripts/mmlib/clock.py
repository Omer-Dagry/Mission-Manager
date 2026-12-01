"""Time source. Tests pin it with set_now()."""
import re
import time
from datetime import datetime, timezone

_now = None
_sleep = time.sleep


def set_now(dt):
    global _now
    _now = dt


def set_sleep(fn):
    global _sleep
    _sleep = fn or time.sleep


def now():
    return _now if _now is not None else datetime.now(timezone.utc)


def sleep(seconds):
    _sleep(seconds)


def today():
    """Local calendar date, matching the archive-<date>.json names already on disk."""
    return now().astimezone().date().isoformat()


def iso(dt=None):
    return (dt or now()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp(dt=None):
    return (dt or now()).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")


def parse_iso(text):
    if not text:
        return None
    m = ISO_RE.search(str(text))
    if not m:
        return None
    s = m.group(0).replace(" ", "T").replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def age_min(dt):
    return None if dt is None else (now() - dt).total_seconds() / 60
