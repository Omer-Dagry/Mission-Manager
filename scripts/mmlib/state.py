"""state.json (schema v2): load/save, lookups, archive rules."""
import copy
import json
import re
from pathlib import Path

from . import clock
from .fsio import dump_json, load_json
from .out import UsageError, emit

SCHEMA = 2
MODELS = {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"}
STATUSES = {"pending", "running", "merged", "failed", "blocked", "orphaned",
            "waiting_user", "waiting_limit", "partial_retry", "abandoned", "awaiting_tests"}
# Tests-paused mode (owner switch .missions/tests-paused): PR open, review findings fixed except "tests not run";
# parked until the owner re-enables tests. No slot, no area hold, branch + PR kept, not done (dependents wait).
AWAITING_TESTS = "awaiting_tests"
# Dispatched and not finished: holds a slot (and its worktree). partial_retry = worker stopped early for a
# non-limit reason (memory kill, env flake): resume the same session with --kind retry.
IN_FLIGHT = {"running", "waiting_user", "waiting_limit", "partial_retry", "orphaned"}
# Goodnight waits for these; waiting_limit counts as parked.
DRAIN_BLOCKING = {"running", "orphaned", "waiting_user", "partial_retry"}

DEFAULTS_PATH = Path(__file__).resolve().parent.parent / "defaults.json"


def defaults():
    return load_json(DEFAULTS_PATH)


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load(ctx, any_schema=False):
    if not ctx.state_path.exists():
        raise UsageError("no .missions/state.json (run mm init)")
    st = load_json(ctx.state_path)
    if not any_schema and st.get("schemaVersion", 1) < SCHEMA:
        raise UsageError("state.json is schema v1: run mm migrate")
    return st


def save(ctx, st):
    if ctx.dry:
        emit("DRY", "save state.json")
        return
    dump_json(ctx.state_path, st)


def mission(st, key):
    return next((m for m in st.get("missions", []) if m.get("id") == key), None)


# Frontend = touches Flutter code (src/frontend, tests/frontend, tests/integration/frontend, lib/, *.dart).
# Non-frontend tickets skip the emulator lane (owner waiver); mm test enforces it.
_FE_AREA = re.compile(r"(?:^|/)(?:frontend|flutter)(?:/|$)|^lib(?:/|$)|\.dart$", re.I)
_FE_TEXT = re.compile(r"\b(?:flutter|frontend|dart)\b", re.I)
FRONTEND_WAIVER = ("Emulator integration skipped with the repo owner's explicit permission (non-frontend ticket)")


def parse_bool(v):
    """true/false/yes/no/1/0/on/off (any case) -> bool; auto/none/'' -> None (derive); else UsageError."""
    if v is None or isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "yes", "1", "on", "y"):
        return True
    if s in ("false", "no", "0", "off", "n"):
        return False
    if s in ("", "auto", "none", "null"):
        return None
    raise UsageError(f"not a boolean: {v!r} (true | false | auto)")


def is_frontend(m):
    """Explicit m['frontend'] wins; else any area under frontend/flutter/lib (or *.dart) -> True; known areas
    without one -> False; no areas -> title/goal mention flutter/frontend/dart."""
    flag = m.get("frontend")
    if isinstance(flag, bool):
        return flag
    areas = [str(a).replace("\\", "/").strip().lstrip("./") for a in m.get("areas") or [] if str(a).strip()]
    if areas:
        return any(_FE_AREA.search(a) for a in areas)
    return bool(_FE_TEXT.search(f"{m.get('title') or ''} {m.get('goal') or ''}"))


PAUSED_NOTE = "Tests not run: paused by the repo owner; the full test run is deferred."


def tests_paused(ctx):
    """Owner switch: tests paused while <repo>/.missions/tests-paused exists (delete it to re-enable)."""
    return ctx.p("tests-paused").exists()


def paused_rules(key):
    """Rules block for workers while tests are paused (dispatch template, resume prompts, mm test SKIP)."""
    return (
        f"TESTS PAUSED by the repo owner (full test run deferred to another day). These rules override the test and "
        f"merge steps while it lasts:\n"
        f"- Implement. Run NO tests of any kind: no MM test gate, dotnet test, flutter test, npm test, "
        f"run_all_tests, docker compose, emulator (MM test only prints SKIP). Allowed: a compile-only check "
        f"(dotnet build or flutter analyze), one at a time.\n"
        f"- MM commit, then MM rebase {key} (skips analyze/tests), then MM pr {key} (--tests optional; it adds "
        f"\"{PAUSED_NOTE}\" to the body and the tests comment). Never claim tests passed. (Push delivery: no PR; "
        f"`git push -u origin <your branch>`, then report awaiting_tests.)\n"
        f"- One review: MM pr triggers it. Review loop as usual for every finding EXCEPT ones only about tests not "
        f"run / missing verification evidence: reply those `MM review reply {key} <thread> --declined \"deferred by "
        f"owner\"` (no fix). Fix the rest, commit, push, reply --fixed, re-trigger. Same maxRounds; when the only "
        f"open findings left are about tests, the loop is done (also past maxRounds).\n"
        f"- Then `MM report {key} --status awaiting_tests --summary \"<one line>\" --areas \"<dirs>\" --notes "
        f"\"<fixed vs deferred>\"` and stop. Never merge (MM review merge / MM push refuse while paused). Never "
        f"report needs_decision only because tests are paused.")


def lane(st, lane_id):
    return next((l for l in st.get("lanes", []) if l.get("id") == lane_id), None)


def lane_of(st, key):
    for l in st.get("lanes", []):
        if l.get("current") == key or key in l.get("queue", []):
            return l
    m = mission(st, key)
    return lane(st, m.get("lane")) if m else None


def done_keys(st):
    return set(st.get("doneKeys", []))


def add_done(st, key):
    keys = st.setdefault("doneKeys", [])
    if key not in keys:
        keys.append(key)


def in_flight(st):
    return [m for m in st.get("missions", []) if m.get("status") in IN_FLIGHT]


def slots_used(st):
    return len({m.get("lane") for m in in_flight(st)})


def dependents(st, key):
    """Missions that (transitively) wait on key."""
    found, frontier = [], {key}
    while frontier:
        nxt = set()
        for m in st.get("missions", []):
            if m["id"] not in found and frontier & set(m.get("blockedBy", [])):
                found.append(m["id"])
                nxt.add(m["id"])
        frontier = nxt
    return found


def remove_mission(st, key):
    st["missions"] = [m for m in st.get("missions", []) if m.get("id") != key]
    for l in st.get("lanes", []):
        if key in l.get("queue", []):
            l["queue"] = [k for k in l["queue"] if k != key]
        if l.get("current") == key:
            l["current"] = None


def remove_lane(st, lane_id):
    st["lanes"] = [l for l in st.get("lanes", []) if l.get("id") != lane_id]


def archive(ctx, missions=(), lanes=(), date=None):
    """Read-merge-write into archived/archive-<date>.json; same id replaces older entry."""
    missions, lanes = list(missions), list(lanes)
    if not missions and not lanes:
        return None
    date = date or clock.today()
    path = ctx.p("archived", f"archive-{date}.json")
    if ctx.dry:
        emit("DRY", f"archive {len(missions)} missions, {len(lanes)} lanes → archived/{path.name}")
        return path
    data = load_json(path) if path.exists() else {"archivedAt": date, "missions": [], "lanes": []}
    for field, items in (("missions", missions), ("lanes", lanes)):
        ids = {i.get("id") for i in items}
        data[field] = [x for x in data.get(field, []) if x.get("id") not in ids] + items
    dump_json(path, data)
    return path


def archived_ids(ctx):
    """Mission ids found in any archive file."""
    ids = set()
    for f in sorted(ctx.p("archived").glob("archive-*.json")):
        try:
            ids |= {m.get("id") for m in load_json(f).get("missions", [])}
        except (json.JSONDecodeError, OSError):
            pass
    return ids
