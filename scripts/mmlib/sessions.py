"""Background Claude sessions: `claude agents/stop/rm/logs/--bg`, transcripts.

Observed CLI behaviour:
- `status` busy/idle = process alive; `state` done/stopped without `status` = not running.
- `claude stop` is async: resuming before the agent drops its `status` starts a *copy*.
- Proper resume prints "woke session <id>" and keeps the id; a copy prints "started a copy as <id>".
- `claude rm` leaves an external git worktree (our lane worktrees) untouched.
"""
import glob
import json
import os
import re
from collections import Counter
from pathlib import Path

from . import clock, run

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
LIMIT_RE = re.compile(r"(usage limit|limit reached|rate.?limit|resets? (?:at|in) [^\n]{1,40})", re.I)
RESET_RE = re.compile(r"resets? (?:at|in) ([^\n.]{1,40})", re.I)
# Stricter than LIMIT_RE: evidence that a Claude usage/session limit stopped the worker (report text or session
# log). Product words ("request limit", "RateLimiter", "LimitReachedException") and memory/env kills must not match.
USAGE_LIMIT_RE = re.compile(r"(usage limit|session limit|hit (?:your|the|my) (?:\w+ )?limit|limit will reset"
                            r"|limit (?:reached|hit)[^\n]{0,40}reset|rate.?limit(?:ed)?[^\n]{0,40}(?:reset|try again)"
                            r"|resets? (?:(?:at|in) )?\d)", re.I)
LAUNCH_RE = re.compile(r"backgrounded\s*·\s*([0-9a-f]{8})")
COPY_RE = re.compile(r"started a copy as ([0-9a-f]{8})")
PROJECTS = Path(os.path.expanduser("~")) / ".claude" / "projects"


def agents():
    """List from `claude agents --json --all`, or None when the CLI is unavailable."""
    r = run.run(["claude", "agents", "--json", "--all"], timeout=60)
    if not r.ok:
        return None
    try:
        data = json.loads(r.out)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def find(agent_list, session):
    if not agent_list or not session:
        return None
    uuid, short = session.get("uuid"), session.get("short")
    for a in agent_list:
        if (uuid and a.get("sessionId") == uuid) or (short and a.get("id") == short):
            return a
    return None


def find_short(agent_list, short):
    return next((a for a in agent_list or [] if a.get("id") == short), None)


def label(agent):
    """gone | failed | busy | idle | stopped. busy/idle = process alive."""
    if agent is None:
        return "gone"
    state, status = agent.get("state"), agent.get("status")
    if state == "failed":
        return "failed"
    if status in ("busy", "idle"):
        return status
    if state in ("stopped", "done"):
        return "stopped"
    return "busy" if state == "working" else (state or status or "unknown")


def is_live(agent):
    return label(agent) in ("busy", "idle")


def stop(short):
    return run.run(["claude", "stop", short], timeout=60)


def stop_and_wait(short, tries=10, every=3):
    """Stop and wait until the process is gone (a resume before that makes a copy). True when stopped."""
    a = find_short(agents(), short)
    if not is_live(a):
        return True
    stop(short)
    for _ in range(tries):
        clock.sleep(every)
        if not is_live(find_short(agents(), short)):
            return True
    return False


def rm(short):
    return run.run(["claude", "rm", short], timeout=60)


def logs_tail(short, n=20):
    r = run.run(["claude", "logs", short], timeout=60)
    if not r.ok:
        return []
    lines = [l.rstrip() for l in _ANSI.sub("", r.out).replace("\r", "\n").splitlines()]
    return [l for l in lines if l.strip()][-n:]


def usage_limit_hint(lines):
    """(is_limit, reset_text|None) like limit_hint, with the stricter USAGE_LIMIT_RE."""
    text = "\n".join(lines or [])
    if not USAGE_LIMIT_RE.search(text):
        return False, None
    m = RESET_RE.search(text)
    return True, (m.group(1).strip() if m else None)


def limit_hint(lines):
    """(is_limit, reset_text|None) from log lines."""
    text = "\n".join(lines)
    if not LIMIT_RE.search(text):
        return False, None
    m = RESET_RE.search(text)
    return True, (m.group(1).strip() if m else None)


# ---------- launch ----------

def launch_new(cwd, name, model, add_dir, denied, prompt):
    args = ["claude", "--bg", "-n", name, "--model", model, "--permission-mode", "auto",
            "--add-dir", add_dir, "--disallowedTools", *denied, "--", prompt]
    return run.run(args, cwd=cwd, timeout=120)


def launch_resume(cwd, uuid, prompt):
    """No flags besides --bg --resume: any other flag silently makes a copy."""
    return run.run(["claude", "--bg", "--resume", uuid, prompt], cwd=cwd, timeout=120)


def parse_launch(out):
    """(short | None, copy_short | None)."""
    copy = COPY_RE.search(out or "")
    m = LAUNCH_RE.search(out or "")
    return (m.group(1) if m else None), (copy.group(1) if copy else None)


def uuid_for(short, tries=5, every=2):
    for i in range(tries):
        a = find_short(agents(), short)
        if a and a.get("sessionId"):
            return a["sessionId"]
        if i < tries - 1:
            clock.sleep(every)
    return None


# ---------- transcripts ----------

def transcript(uuid):
    if not uuid:
        return None
    hits = glob.glob(str(PROJECTS / "*" / f"{glob.escape(uuid)}.jsonl"))
    return Path(hits[0]) if hits else None


def _assistant_lines(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"assistant"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "assistant" and isinstance(obj.get("message"), dict):
                yield obj["message"]


def context_tokens(path):
    """input + cache_read + cache_creation of the last usage entry, or None."""
    last = None
    for msg in _assistant_lines(path):
        if isinstance(msg.get("usage"), dict):
            last = msg["usage"]
    if last is None:
        return None
    return sum(int(last.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def models(path):
    return Counter(m.get("model") for m in _assistant_lines(path) if m.get("model"))


def verify_model(uuid, want, tries=6, every=5):
    """'verified' | 'mismatch:<model>' | 'unverified'. One stray other-model line (side call) is ignored."""
    for i in range(tries):
        path = transcript(uuid)
        if path:
            counts = models(path)
            if counts:
                top = counts.most_common(1)[0][0]
                return "verified" if top == want else f"mismatch:{top}"
        if i < tries - 1:
            clock.sleep(every)
    return "unverified"
