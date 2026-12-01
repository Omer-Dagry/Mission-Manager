"""Recognise provider usage limits in a worker's report or task error text."""
import re

# Evidence that a usage/session limit stopped the worker. Product words ("request limit", "RateLimiter",
# "LimitReachedException") and memory/env kills must not match.
USAGE_LIMIT_RE = re.compile(r"(usage limit|session limit|hit (?:your|the|my) (?:\w+ )?limit|limit will reset"
                            r"|limit (?:reached|hit)[^\n]{0,40}reset|rate.?limit(?:ed)?[^\n]{0,40}(?:reset|try again)"
                            r"|resets? (?:(?:at|in) )?\d)", re.I)
RESET_RE = re.compile(r"resets? (?:at|in) ([^\n.]{1,40})", re.I)


def is_usage_limit(text):
    return bool(USAGE_LIMIT_RE.search(text or ""))


def reset_hint(text):
    m = RESET_RE.search(text or "")
    return m.group(1).strip() if m else None
