"""Dispatch commands: next, reuse, prompt, dispatch, resume."""
import re
import shutil
import sys
from pathlib import Path

from . import clock, heartbeat, jira, schedule, sessions
from . import state as S
from .fsio import read_text, write_atomic
from .manager import RETIRE_REASONS, dirty_lines, fwd, git, record_dispatch, record_resume, state_lock
from .out import MMError, UsageError, emit, short, sub

TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "worker.txt"
# Worker-side call: same interpreter (3.13) and script as this manager run, forward slashes for Bash + PowerShell.
MM_CALL = f'"{fwd(sys.executable)}" "{fwd(Path(__file__).resolve().parent.parent / "mm.py")}"'

REUSE_PREFIX = ("New mission. Previous PR merged. Fetch, create branch below from origin/{base}, reuse what you know "
                "of {areas}; re-read files only if maybe changed. Same rules; full prompt follows.\n\n")
RETRY_SAME = ("Retry {key}: last attempt failed: {err}. Review git diff, branch {branch} and PR; fix and continue. "
              "Same rules as before. Write a new final report when done.")
RETRY_NEW = ("\n\nRetry note: a previous session on {key} failed: {err}. Branch {branch} may already hold work: "
             "review git diff, branch and PR, then continue.")
DECISION = ("Decision on {key}: {answer}. Continue where you stopped; same rules. "
            "Write a new final report when done.")
LIMIT = ("Usage limit has reset. Continue {key} from heartbeat phase {phase}. What was done so far: {report}. "
         "Keep the same test baseline; same rules. Finish with a final report.")
STUCK = "Continue {key} from heartbeat phase {phase}; finish with final report. Same rules."
UNPAUSED = ("Tests are no longer paused (the TESTS PAUSED rules are void). {key} was parked awaiting_tests with its PR "
            "open on branch {branch} (checked out in your worktree). Now: MM rebase {key} (analyze + tests), "
            "fix failures (pre-existing ones on {base}: say so), post the real tests status with "
            "MM review comment, update the PR body's verification text, re-trigger review, finish the review loop "
            "and merge (MM review merge). Normal final report.")

KINDS = ("new", "lane-new", "reuse", "retry", "retry-new", "decision", "limit", "stuck")


# ---------- prompt ----------

def kebab(title):
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return s[:40].rstrip("-") or "work"


def branch_for(m):
    return m.get("branch") or f"{m.get('type') or 'feat'}/{m['id']}-{kebab(m.get('title'))}"


def merged_text(ln):
    lines = []
    for d in ln.get("missionsDone", []):
        if isinstance(d, dict):
            lines.append(f"- {d.get('key')}: {d.get('summary') or '-'} (areas: {', '.join(d.get('areas') or []) or '-'})")
        else:
            lines.append(f"- {d}")
    return "\n" + "\n".join(lines) if lines else "none"


def render(template, values, delivery, paused=False):
    """{{#pr}}/{{#push}} blocks by delivery; {{#paused}} block only while tests are paused."""
    t = template
    for name, keep in (("pr", delivery == "pr"), ("push", delivery != "pr"), ("paused", bool(paused))):
        if keep:
            t = re.sub(r"\{\{[#/]%s\}\}\n?" % name, "", t)
        else:
            t = re.sub(r"\{\{#%s\}\}\n?.*?\{\{/%s\}\}\n?" % (name, name), "", t, flags=re.S)

    def fill(m):
        if m.group(1) not in values:
            raise MMError(f"template placeholder {{{{{m.group(1)}}}}} has no value")
        return str(values[m.group(1)])
    return re.sub(r"\{\{(\w+)\}\}", fill, t)


def prompt_values(ctx, st, m, ln, worktree=None):
    cfg = st["config"]
    rev, jira = cfg.get("review", {}), cfg.get("jira", {})
    return {"key": m["id"], "title": m.get("title", ""), "goal": m.get("goal") or "(see ticket)",
            "worktree": worktree or ln.get("worktree") or "<lane worktree>", "lane": ln["id"],
            "base": m.get("base") or cfg["baseBranch"], "delivery": cfg.get("delivery", "pr"),
            "branch": branch_for(m), "areas": ", ".join(m.get("areas", [])) or "unknown",
            "merged": merged_text(ln), "missions": fwd(ctx.missions), "testCommand": cfg.get("testCommand", ""),
            "siteUrl": jira.get("siteUrl") or "<jira site url>", "cloudId": jira.get("cloudId") or "<cloudId>",
            "hookUrl": rev.get("hookUrl", ""), "eventsDir": fwd(ctx.p("events", ln["id"])),
            "timeoutMin": rev.get("timeoutMin", 30), "maxRounds": rev.get("maxRounds", 4),
            "selfTag": rev.get("selfTag", "🤖 Claude:"), "mm": MM_CALL, "frontendRule": frontend_rule(m),
            "pausedRules": S.paused_rules(m["id"])}


def frontend_rule(m):
    """One prompt line: does this mission run the emulator lane (S.is_frontend)."""
    if S.is_frontend(m):
        return ("FRONTEND ticket (Flutter): the full gate includes the emulator lane; never add "
                "-SkipUiTests to it.")
    return ("NON-frontend ticket: never run the emulator lane. MM test adds -SkipUiTests to the gate "
            "itself (NOTE line); never pass --emulator. Put this exact sentence in the PR body AND the --tests text: "
            f"\"{S.FRONTEND_WAIVER}\". Change turns out to touch src/frontend, tests/frontend or Flutter code → "
            "report NOTES says so and the gate runs with `MM test --emulator`; no waiver sentence then.")


def last_ingested(ctx, key, status):
    d = ctx.p("reports", "ingested")
    files = sorted(d.glob(f"{key}.*.{status}.md"), key=lambda f: f.stat().st_mtime) if d.is_dir() else []
    return fwd(files[-1]) if files else "see heartbeat + git log"


def build_prompt(ctx, st, m, ln, kind, answer=None, worktree=None):
    if kind not in KINDS:
        raise UsageError(f"kind must be one of {', '.join(KINDS)}")
    v = prompt_values(ctx, st, m, ln, worktree)
    hb = heartbeat.read(ctx, m["id"])
    phase = hb.phase if hb else "unknown"
    err = m.get("lastError") or "unknown error"
    paused = S.tests_paused(ctx)
    if kind in ("new", "lane-new"):
        text = render(read_text(TEMPLATE), v, v["delivery"], paused)
    elif kind == "reuse":
        text = REUSE_PREFIX.format(**v) + render(read_text(TEMPLATE), v, v["delivery"], paused)
    elif kind == "retry":
        text = RETRY_SAME.format(err=err, **v)
    elif kind == "retry-new":
        text = render(read_text(TEMPLATE), v, v["delivery"], paused) + RETRY_NEW.format(err=err, **v)
        if answer:
            text += f"\n\nDecision: {answer}"
    elif kind == "decision":
        if not answer:
            raise UsageError("--answer required for kind decision")
        text = DECISION.format(answer=answer, **v)
    elif kind == "limit":
        text = LIMIT.format(phase=phase, report=last_ingested(ctx, m["id"], "partial"), **v)
    else:
        text = STUCK.format(phase=phase, **v)
    if m.get("status") == S.AWAITING_TESTS and not paused:
        text += "\n\n" + UNPAUSED.format(**v)
    if paused and kind in ("retry", "decision", "limit", "stuck"):  # template kinds carry the {{#paused}} block
        text += "\n\n" + S.paused_rules(m["id"])
    path = ctx.p("prompts", f"{m['id']}.{kind}.txt")
    ctx.act(f"write prompts/{path.name}", write_atomic, path, text)
    return text, path


def cmd_prompt(ctx, args):
    ctx.require_manager("prompt")
    st = S.load(ctx)
    m, ln = mission_and_lane(st, args.key)
    text, path = build_prompt(ctx, st, m, ln, args.kind, args.answer)
    emit("OK", f"prompts/{path.name} ({len(text.encode('utf-8')) / 1024:.1f} KB)")
    return 0


# ---------- reuse / next ----------

def mission_and_lane(st, key):
    m = S.mission(st, key)
    if m is None:
        raise UsageError(f"no mission {key}")
    ln = S.lane_of(st, key)
    if ln is None:
        raise UsageError(f"{key}: lane {m.get('lane')} not in state")
    return m, ln


def reuse_check(ctx, st, ln, m, agent_list=None, check_connected=True):
    """(decision, detail, tokens). decision: REUSE | NEW | DIRTY | BUSY. NEW detail = retire reason or no-session."""
    sess = ln.get("session") or {}
    if not sess.get("short"):
        return "NEW", "no-session", None
    wt = ln.get("worktree")
    if wt and Path(wt).exists():
        dirty = dirty_lines(ctx, wt)
        if dirty:
            return "DIRTY", " | ".join(dirty[:6]), None
    rcfg = st["config"].get("reuse", {})
    done = ln.get("missionsDone", [])
    last = done[-1] if done and isinstance(done[-1], dict) else None
    if check_connected and rcfg.get("requireConnected", True) and last:
        lk = last.get("key")
        if not (lk in m.get("links", []) or lk in m.get("blockedBy", [])
                or schedule.areas_overlap(last.get("areas", []), m.get("areas", []))):
            return "NEW", "unconnected", None
    if rcfg.get("requireSameModel", True) and sess.get("model") != m.get("model"):
        return "NEW", "model", None
    path = sessions.transcript(sess.get("uuid"))
    tokens = sessions.context_tokens(path) if path else None
    if tokens is None:
        return "NEW", "context", None  # no transcript: cannot prove it is small
    if tokens >= rcfg.get("maxContextTokens", 80000):
        return "NEW", "context", tokens
    agent_list = sessions.agents() if agent_list is None else agent_list
    if sessions.label(sessions.find(agent_list, sess)) == "busy":
        return "BUSY", sess["short"], tokens
    return "REUSE", sess["short"], tokens


def fmt_reuse(dec, det, tokens):
    tok = f" tokens={tokens}" if tokens is not None else ""
    if dec == "NEW":
        return f"NEW {det}{tok}"
    return f"{dec} {det}{tok}"


def candidates(st):
    """[(lane, mission, hold|None)] for lanes whose next mission is ready, in lane order."""
    out = []
    for ln in st.get("lanes", []):
        state_, key, _ = schedule.lane_next(st, ln)
        if state_ != "ready":
            continue
        m = S.mission(st, key)
        out.append((ln, m, schedule.overlap_holds(st, ln, m.get("areas", []))))
    return out


def cmd_reuse(ctx, args):
    st = S.load(ctx)
    m = S.mission(st, args.key)
    ln = S.lane(st, args.lane) if args.lane else S.lane_of(st, args.key)
    if m is None or ln is None:
        raise UsageError(f"no mission {args.key} / lane {args.lane}")
    dec, det, tokens = reuse_check(ctx, st, ln, m)
    if dec == "DIRTY":
        emit("DIRTY", f"{ln['id']}: {det} → TODO ask user (never deleted)")
    else:
        emit(dec, fmt_reuse(dec, det, tokens).split(" ", 1)[1])
    return 0


def dispatch_plan(ctx, st):
    """[(tag, message, key-to-dispatch or None)] for every lane that has a candidate mission."""
    cfg = st["config"]
    if cfg.get("draining"):
        return [("NONE", "draining", None)]
    free = cfg.get("maxSessions", 3) - S.slots_used(st)
    cands = candidates(st)
    if not cands:
        return [("NONE", "no ready lane", None)]
    agent_list = sessions.agents()
    out, shown = [], 0
    for ln, m, hold in cands:
        if hold:
            out.append(("HELD", f"{ln['id']} {m['id']} by {hold['lane']} ({hold['mission']}: {','.join(hold['areas'])})", None))
            continue
        if shown >= free:
            out.append(("WAIT", f"{ln['id']} {m['id']} slots full", None))
            continue
        shown += 1
        dec, det, tokens = reuse_check(ctx, st, ln, m, agent_list)
        out.append(("DISPATCH", f"{ln['id']} {m['id']} model={m.get('model')} reuse={fmt_reuse(dec, det, tokens)} fe={'yes' if S.is_frontend(m) else 'no'} → mm dispatch {m['id']}", m["id"]))
    return out


def cmd_next(ctx, args):
    for tag, msg, _ in dispatch_plan(ctx, S.load(ctx)):
        emit(tag, msg)
    return 0


# ---------- dispatch ----------

def deny_list(cfg, base):
    pats = ["git push --force *", "git push -f *", "git reset --hard*", "git clean *", "git worktree *",
            "git rebase -i*", "gh pr merge * --admin*"]
    if cfg.get("delivery", "pr") == "pr":
        pats += [f"git push origin HEAD:{base}*", f"git push origin {base}*"]
    return [f"{tool}({p})" for p in pats for tool in ("Bash", "PowerShell")]


def create_worktree(ctx, st, ln, base):
    cfg = st["config"]
    wt = fwd(Path(cfg["worktreeRoot"]) / ln["id"])
    if Path(wt).exists():
        raise MMError(f"{wt} exists but is not recorded as {ln['id']}'s worktree; inspect it (never deleted)")
    for args in (("fetch", "origin", base), ("worktree", "add", "--detach", wt, f"origin/{base}")):
        r = ctx.act(f"git {' '.join(args)}", git, ctx, *args)
        if r is not None and not r.ok:
            raise MMError(f"git {args[0]} {args[1]} failed: {short(r.err, 200)}")
    for rel in cfg.get("envFiles", []):
        src, dst = ctx.repo / rel, Path(wt) / rel
        if not src.exists():
            emit("WARN", f"env file missing in main checkout: {rel} (docker compose may serve a stale container)")
            continue
        def copy(s=src, d=dst):  # copy, never read
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)
        ctx.act(f"copy env file {rel}", copy)
    return wt


def retire_old(ctx, sess):
    short_id = (sess or {}).get("short")
    if not short_id or ctx.dry:
        return
    if not sessions.stop_and_wait(short_id):
        emit("WARN", f"session {short_id} did not stop in time")
    r = sessions.rm(short_id)
    if not r.ok:
        emit("WARN", f"claude rm {short_id}: {short(r.err or r.out, 120)}")


def resume_session(ctx, wt, sess, prompt):
    """Resume a session in place. Returns short id. Never leaves a copy running."""
    if not sessions.stop_and_wait(sess["short"]):
        raise MMError(f"session {sess['short']} still running; resuming now would start a copy")
    r = sessions.launch_resume(wt, sess["uuid"], prompt)
    new_short, copy = sessions.parse_launch(r.out + r.err)
    if copy:
        sessions.stop_and_wait(copy)
        sessions.rm(copy)
        raise MMError(f"resume started copy {copy} (removed); session {sess['short']} was still running. Retry.")
    if not r.ok or not new_short:
        raise MMError(f"claude --resume failed: {short(r.err or r.out, 200)}")
    if new_short != sess["short"]:
        emit("WARN", f"resume returned id {new_short}, expected {sess['short']}")
    return new_short


def launch_fresh(ctx, st, ln, m, wt, prompt, base):
    r = sessions.launch_new(wt, f"{ln['id']}-{m['id']}", m["model"], fwd(ctx.missions),
                            deny_list(st["config"], base), prompt)
    new_short, _ = sessions.parse_launch(r.out + r.err)
    if not r.ok or not new_short:
        raise MMError(f"claude --bg failed: {short(r.err or r.out, 200)}")
    uuid = sessions.uuid_for(new_short)
    if not uuid:
        emit("WARN", f"no sessionId for {new_short} yet; reuse checks need it (mm status later)")
    check = sessions.verify_model(uuid, m["model"]) if uuid else "unverified"
    if check.startswith("mismatch"):
        emit("WARN", f"model {check}: retire and relaunch (red flag: wrong model)")
    return new_short, uuid, check


def cmd_dispatch(ctx, args):
    ctx.require_manager("dispatch")
    with state_lock(ctx):
        st = S.load(ctx)
        m, ln = mission_and_lane(st, args.key)
        cfg = st["config"]
        key = m["id"]
        if not args.force:
            if cfg.get("draining"):
                raise UsageError("draining: no new dispatches")
            nstate, nkey, det = schedule.lane_next(st, ln)
            if (nstate, nkey) != ("ready", key):
                raise UsageError(f"{ln['id']} not ready for {key}: {nstate} {nkey or ''} {det}".strip())
            if S.slots_used(st) >= cfg.get("maxSessions", 3):
                raise UsageError("slots full")
            hold = schedule.overlap_holds(st, ln, m.get("areas", []))
            if hold:
                raise UsageError(f"{key} areas overlap {hold['lane']} ({hold['mission']}: {','.join(hold['areas'])}); wait")
        dec, det, tokens = reuse_check(ctx, st, ln, m)
        if dec == "DIRTY":
            emit("TODO", f"ask user: {ln['id']} worktree dirty: {det} (never deleted)")
            return 1
        if dec == "BUSY":
            raise MMError(f"lane session {det} busy; cannot hand off yet")
        base = m.get("base") or cfg["baseBranch"]
        wt = ln.get("worktree")
        if det == "no-session" and wt and Path(wt).exists():  # reuse_check skips the dirty check without a session
            dirty = dirty_lines(ctx, wt)
            if dirty:  # e.g. a parked awaiting_tests mission left work behind: never carried into the next branch
                emit("TODO", f"ask user: {ln['id']} worktree dirty: {' | '.join(dirty[:6])} (never deleted)")
                return 1
        if not wt or not Path(wt).exists():
            wt = create_worktree(ctx, st, ln, base)
            ln["worktree"] = wt
            S.save(ctx, st)  # keep the worktree on record even if the launch fails
        m["branch"] = args.branch or branch_for(m)
        old = dict(ln.get("session") or {})
        kind = "reuse" if dec == "REUSE" else ("lane-new" if ln.get("missionsDone") else "new")
        prompt, path = build_prompt(ctx, st, m, ln, kind, worktree=wt)
        if ctx.dry:
            emit("DRY", f"{'resume ' + old['short'] if dec == 'REUSE' else 'launch new session'} with prompts/{path.name}; "
                        f"retire={det if dec == 'NEW' and old.get('short') else '-'}; then record")
            return 0
        if dec == "REUSE":
            ln["session"]["short"] = resume_session(ctx, wt, old, prompt)
            record_dispatch(ctx, st, key, branch=m["branch"], worktree=wt, force=True)
            new_short, check = ln["session"]["short"], "reused"
        else:
            retired = det if det in RETIRE_REASONS else None
            if old.get("short"):
                retire_old(ctx, old)
            new_short, uuid, check = launch_fresh(ctx, st, ln, m, wt, prompt, base)
            record_dispatch(ctx, st, key, session=new_short, uuid=uuid, model=m["model"],
                            branch=m["branch"], worktree=wt, retired=retired, force=True)
        S.save(ctx, st)
    try:  # the mission-manager tag goes on as soon as work starts; never blocks the dispatch
        tagged = jira.tag(ctx, st, m)
        if tagged:
            sub(tagged)
    except MMError as e:
        emit("WARN", f"{e} (worker's mm jira start retries)")
    emit("OK", f"{key} → {ln['id']} session={new_short} model={m['model']} ({check}) "
               f"reuse={fmt_reuse(dec, det, tokens)} branch={m['branch']} fe={'yes' if S.is_frontend(m) else 'no'}")
    emit("TODO", "start mm watch if not running")
    return 0


# ---------- resume ----------

RESUME_FROM = {"retry": {"failed", "partial_retry"}, "decision": {"waiting_user", "partial_retry", S.AWAITING_TESTS},
               "limit": {"waiting_limit", "partial_retry"}, "stuck": {"running", "orphaned", "partial_retry"}}


def prepare_awaiting(ctx, st, m, ln):
    """awaiting_tests → back into its lane once tests are un-paused. Refuses while paused, with slots full, or while
    the lane runs another mission (resume once idle). Checks the mission branch out in the lane worktree (created if
    missing; dirty → refuse, never discarded) and puts the parked session back on the lane. Returns the worktree."""
    key, cfg = m["id"], st["config"]
    if S.tests_paused(ctx):
        raise UsageError(f"tests still paused (.missions/tests-paused exists): {key} stays awaiting_tests until the "
                         "owner lifts the pause")
    if S.slots_used(st) >= cfg.get("maxSessions", 3):
        raise UsageError(f"slots full ({S.slots_used(st)}/{cfg.get('maxSessions', 3)}): resume {key} once one frees")
    lane_keys = list(dict.fromkeys(([ln["current"]] if ln.get("current") else []) + ln.get("queue", [])))
    busy = [k for k in lane_keys if k != key and (S.mission(st, k) or {}).get("status") in S.IN_FLIGHT]
    if busy:
        raise UsageError(f"{ln['id']} busy with {busy[0]} ({S.mission(st, busy[0]).get('status')}): resume {key} "
                         "once that lane is idle")
    branch = m.get("branch")
    if not branch:
        raise MMError(f"{key} has no branch recorded; inspect its PR")
    wt = ln.get("worktree")
    if not wt or not Path(wt).exists():
        wt = create_worktree(ctx, st, ln, m.get("base") or cfg["baseBranch"])
        ln["worktree"] = wt
    else:
        dirty = dirty_lines(ctx, wt)
        if dirty:
            raise MMError(f"{ln['id']} worktree dirty: {' | '.join(dirty[:6])} → ask user (never deleted)")
    r = ctx.act(f"git fetch origin {branch}", git, ctx, "fetch", "origin", branch)
    if r is not None and not r.ok:
        emit("WARN", f"git fetch origin {branch}: {short(r.err, 160)} (trying the local branch)")
    r = ctx.act(f"git -C {wt} switch {branch}", git, ctx, "-C", wt, "switch", branch)
    if r is not None and not r.ok:
        raise MMError(f"git switch {branch} in {wt} failed: {short(r.err, 200)}")
    saved, cur = m.pop("session", None) or {}, ln.get("session") or {}
    if cur.get("short") and cur["short"] != saved.get("short"):
        retire_old(ctx, cur)  # the lane's last session (a later mission's) makes way for the parked one
        ln.setdefault("sessionsUsed", []).append({**cur, "retiredReason": "awaiting-resume"})
    ln["session"] = dict(saved) if saved.get("short") else {"short": None, "uuid": None, "model": None}
    ln["current"], ln["hold"] = key, None
    return wt


def cmd_resume(ctx, args):
    ctx.require_manager("resume")
    with state_lock(ctx):
        st = S.load(ctx)
        m, ln = mission_and_lane(st, args.key)
        key, kind = m["id"], args.kind
        if m.get("status") not in RESUME_FROM[kind]:
            raise UsageError(f"{key} is {m.get('status')}; --kind {kind} needs {'|'.join(sorted(RESUME_FROM[kind]))}")
        if kind == "decision" and not args.answer:
            raise UsageError("--answer required")
        if m.get("status") == S.AWAITING_TESTS:
            prepare_awaiting(ctx, st, m, ln)
        wt = ln.get("worktree")
        if not wt or not Path(wt).exists():
            raise MMError(f"{ln['id']} has no worktree; inspect, then mm set {key} status=pending + mm dispatch")
        sess = dict(ln.get("session") or {})
        fresh, why = not sess.get("short"), "failed"
        if kind == "retry" and not fresh:
            dec, det, _ = reuse_check(ctx, st, ln, m, check_connected=False)
            if dec == "DIRTY":
                dec = "REUSE"  # retry continues the dirty work in place
            if dec == "NEW":
                fresh, why = True, det
        if kind == "stuck" and not fresh:
            if sessions.label(sessions.find(sessions.agents(), sess)) == "busy":
                raise MMError(f"{sess['short']} busy (permission prompt?) → tell user `claude attach {sess['short']}`")
        prompt, path = build_prompt(ctx, st, m, ln, "retry-new" if fresh else kind, args.answer, worktree=wt)
        if ctx.dry:
            emit("DRY", f"{'new session' if fresh else 'resume ' + sess['short']} with prompts/{path.name}")
            return 0
        if fresh:
            if sess.get("short"):
                retire_old(ctx, sess)
                ln.setdefault("sessionsUsed", []).append({**sess, "retiredReason": why if why in RETIRE_REASONS else "failed"})
            new_short, uuid, check = launch_fresh(ctx, st, ln, m, wt, prompt, m.get("base") or st["config"]["baseBranch"])
            ln["session"] = {"short": new_short, "uuid": uuid, "model": m["model"], "missions": [key]}
        else:
            new_short = resume_session(ctx, wt, sess, prompt)
            ln["session"]["short"] = new_short
            check = "same session"
        if kind == "decision":
            m.setdefault("answers", []).append(args.answer)
        if m["status"] == "running":
            m["resumedAt"] = clock.iso()
        else:
            record_resume(st, key)
        S.save(ctx, st)
    emit("OK", f"{key} resumed ({kind}) session={new_short} ({check}) → running")
    return 0
