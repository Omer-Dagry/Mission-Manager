"""Worker heartbeats: status/<KEY>.txt = `<phase> <utc iso> <pr|->`."""
import json
from dataclasses import dataclass

from . import clock
from .fsio import read_text


@dataclass
class Heartbeat:
    phase: str
    time: object  # datetime | None
    pr: object    # int | None

    @property
    def age(self):
        return clock.age_min(self.time)


def read(ctx, key):
    path = ctx.p("status", f"{key}.txt")
    if not path.exists():
        return None
    parts = (read_text(path).strip().splitlines() or [""])[0].split()
    if not parts:
        return None
    pr = None
    if len(parts) > 2 and parts[2].lstrip("#").isdigit():
        pr = int(parts[2].lstrip("#"))
    return Heartbeat(parts[0], clock.parse_iso(parts[1]) if len(parts) > 1 else None, pr)


def pr_number(ctx, key):
    """In-flight PR number: heartbeat third field, else status/<KEY>.review.json."""
    hb = read(ctx, key)
    if hb and hb.pr:
        return hb.pr
    review = ctx.p("status", f"{key}.review.json")
    if review.exists():
        try:
            pr = json.loads(read_text(review)).get("pr")
            return int(pr) if pr else None
        except (ValueError, TypeError):
            return None
    return None
