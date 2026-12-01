"""Worker Jira lifecycle via acli: start | review | done, own ticket only.

acli bulk commands (assign, edit, transition, comment) exit 0 even when the item failed, so every
write runs with --json and is judged by successCount. Each stage reads the ticket first and skips
what is already true, so a retried stage is safe.
"""
import json

from . import run
from . import state as S
from .out import MMError, short

STAGES = ("start", "review", "done")
FIELDS = "key,status,assignee,labels"


def jira_cfg(st):
    return S.deep_merge(S.defaults().get("jira", {}), st["config"].get("jira", {}))


def ticket_key(st, m):
    """Jira key of mission m, or None when the run is not Jira-backed (requirements doc)."""
    cfg = st["config"].get("jira", {})
    if (st.get("source") or {}).get("type") != "jira" and not (cfg.get("siteUrl") or cfg.get("cloudId")):
        return None
    return m.get("jira") or None


def acli(args, timeout=90):
    return run.run(["acli", "jira", "workitem", *args], timeout=timeout)


def view(key):
    r = acli(["view", key, "--fields", FIELDS, "--json"])
    if not r.ok:
        raise MMError(f"acli view {key} failed: {short(r.err or r.out, 200)}")
    try:
        return json.loads(r.out).get("fields") or {}
    except json.JSONDecodeError as e:
        raise MMError(f"acli view {key} returned non-JSON: {e}")


def write(desc, args):
    """Run a bulk acli write; raise unless it reports success."""
    r = acli([*args, "--json"])
    try:
        data = json.loads(r.out) if r.out.strip() else {}
    except json.JSONDecodeError:
        data = {}
    if r.ok and data.get("successCount", 0) >= 1:
        return
    msgs = [x.get("message") for x in data.get("results", []) if x.get("status") != "SUCCESS"]
    raise MMError(f"{desc} failed: {short('; '.join(m for m in msgs if m) or r.err or r.out, 200)}")


def status_name(fields):
    return ((fields.get("status") or {}).get("name") or "").strip()


def transition(ctx, key, fields, target, done):
    if not target:
        return
    if status_name(fields).lower() == target.lower():
        done.append(f"already {target}")
        return
    ctx.act(f"acli transition {key} → {target}", write, f"transition {key} → {target}",
            ["transition", "--key", key, "--status", target, "--yes"])
    done.append(f"{status_name(fields) or '?'} → {target}")


def tag(ctx, st, m):
    """Add config.jira.label to the mission's ticket (manager-side, at dispatch). Idempotent; None = nothing to do."""
    key, label = ticket_key(st, m), jira_cfg(st).get("label")
    if key is None or not label:
        return None
    labels = list(view(key).get("labels") or [])
    if label in labels:
        return None
    full = ",".join(labels + [label])
    ctx.act(f"acli edit {key} labels={full}", write, f"label {key}", ["edit", "--key", key, "--labels", full, "--yes"])
    return f"jira {key}: label {label}"


def apply(ctx, st, m, stage, pr=None, comment=True):
    """Run one stage for mission m. Returns the summary line, or None when not Jira-backed."""
    key = ticket_key(st, m)
    if key is None:
        return None
    cfg = jira_cfg(st)
    statuses = cfg.get("statuses", {})
    fields = view(key)
    done = []
    if stage == "start":
        if not fields.get("assignee"):
            ctx.act(f"acli assign {key} @me", write, f"assign {key}",
                    ["assign", "--key", key, "--assignee", "@me", "--yes"])
            done.append("assigned @me")
        label, labels = cfg.get("label"), list(fields.get("labels") or [])
        if label and label not in labels:
            full = ",".join(labels + [label])  # full list: right whether --labels replaces or appends
            ctx.act(f"acli edit {key} labels={full}", write, f"label {key}",
                    ["edit", "--key", key, "--labels", full, "--yes"])
            done.append(f"label {label}")
    elif stage == "review":
        if comment:
            if not pr:
                raise MMError("review stage needs the PR url (--pr, or run mm review trigger first)")
            ctx.act(f"acli comment {key}: PR {pr}", write, f"comment {key}",
                    ["comment", "create", "--key", key, "--body", f"PR: {pr}"])
            done.append("PR comment")
        else:
            done.append("PR comment already posted")
    elif stage != "done":
        raise MMError(f"stage must be one of {', '.join(STAGES)}")
    transition(ctx, key, fields, statuses.get(stage), done)
    return f"jira {key} {stage}: {', '.join(done) or 'nothing to do'}"
