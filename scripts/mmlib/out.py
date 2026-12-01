"""Tagged one-line output. Every line the model reads starts with an uppercase tag."""
import sys


class MMError(Exception):
    """Handled failure: printed as `ERR <msg>`, exit 1."""
    code = 1


class UsageError(MMError):
    """Bad call or unmet precondition: exit 2."""
    code = 2


def setup_utf8():
    # Windows console defaults to cp1252, which crashes on the selfTag emoji and on other non-Latin text.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def emit(tag, msg=""):
    print(f"{tag} {msg}" if msg else tag, flush=True)


def sub(msg):
    """Indented detail line under the previous tagged line."""
    print(f"  {msg}", flush=True)


def short(text, limit=200):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
