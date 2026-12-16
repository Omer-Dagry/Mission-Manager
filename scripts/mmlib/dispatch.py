"""Dispatch commands: next, prompt, dispatch, resume.

A worker has to be launched into its lane worktree, which the t3code CLI cannot do: dispatch prepares the worktree,
prompt and state, then prints `LAUNCH <KEY> {t3_thread_launch arguments}` for the manager model. Messages to a running
worker are sent by mm itself, or printed as `SEND <KEY> {t3_thread_send arguments}` if it cannot (threads.py).
"""
import os
import re
import shutil
import sys
from pathlib import Path

from . import config as C
from . import clock, codegraph, heartbeat, hooks, jira, schedule, threads, watch
from . import state as S
from .fsio import read_text, write_atomic
from .manager import NO_WORKER, dirty_lines, fwd, git, record_resume, state_lock
from .out import MMError, UsageError, emit, short, sub

TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "worker.txt"
# Worker-side call: same interpreter and script as this manager run, forward slashes for any shell.
MM_CALL = f'"{fwd(sys.executable)}" "{fwd(Path(__file__).resolve().parent.parent / "mm.py")}"'

LAUNCH_TASK = ("You are the Mission Manager worker for {key}, in your own t3code thread inside your lane worktree. Read "
               "the file {prompt} in full and follow it exactly. Use no subagents and no delegate_task. The only thread "
               "you may start is the reviewer thread that file describes.")
RETRY_SAME = ("Retry {key}: last attempt failed: {err}. Review git diff, branch {branch} and PR; fix and continue. "
              "Same rules as before. Write a new final report when done.")
RETRY_NEW = ("\n\nRetry note: a previous worker on {key} stopped: {err}. Branch {branch} may already hold work: "
             "review git diff, branch and PR, then continue (switch to the branch instead of creating it).")
DECISION = ("Decision on {key}: {answer}. Continue where you stopped; same rules. "
            "Write a new final report when done.")
LIMIT = ("Usage limit has reset. Continue {key} from heartbeat phase {phase}. What was done so far: {report}. "
         "Keep the same test baseline; same rules. Finish with a final report.")
STUCK = ("Your turn on {key} stopped before you reported (usage limit, restart or interrupt). Your context is intact. "
         "Continue from where you stopped (last heartbeat phase: {phase}): check git status and your PR first; "
         "uncommitted work in your worktree is yours. Same rules; finish with a final report.")
UNPAUSED = ("Tests are no longer paused (the TESTS PAUSED rules are void). {key} was parked awaiting_tests with its PR "
            "open on branch {branch} (checked out in your worktree). Now: MM rebase {key} (analyze + tests), "
            "fix failures (pre-existing ones on {base}: say so), post the real tests status with "
            "MM review comment, update the PR body's verification text, request review, finish the review loop "
            "and merge (MM review merge). Normal final report.")

KINDS = ("new", "retry", "retry-new", "decision", "limit", "stuck")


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


def render(template, values, delivery, flags=None):
    """{{#name}}…{{/name}} blocks are kept when name is on (pr/push by delivery, plus flags), else dropped."""
    on = {"pr": delivery == "pr", "push": delivery != "pr", "paused": False, **(flags or {})}
    t = template
    for name, keep in on.items():
        if keep:
            t = re.sub(r"\{\{[#/]%s\}\}\n?" % name, "", t)
        else:
            t = re.sub(r"\{\{#%s\}\}\n?.*?\{\{/%s\}\}\n?" % (name, name), "", t, flags=re.S)

    def fill(m):
        if m.group(1) not in values:
            raise MMError(f"template placeholder {{{{{m.group(1)}}}}} has no value")
        return str(values[m.group(1)])
    return re.sub(r"\{\{(\w+)\}\}", fill, t)


def emulator_rule(cfg, m):
    """One prompt line: does this mission run the emulator stage."""
    emu = cfg.get("emulator")
    if not emu:
        return ""
    if cfg.get("suiteSelection"):
        return ("MM test picks the suites from your diff when it runs the full command: components you did not touch "
                "(frontend and emulator included) are skipped. Never add -Skip flags yourself. Copy the sentence of "
                "its NOTE line into the PR body AND the --tests text. If you change something another component "
                "consumes (an API route, request or response shape), update that component too, so both sets of tests "
                "run. --all-suites runs everything.")
    if S.needs_emulator(cfg, m):
        return f"This mission needs the emulator stage; never add {emu['skipArg']} to the test command."
    return (f"This mission does not need the emulator stage: never pass --emulator. MM test adds {emu['skipArg']} "
            f"itself (NOTE line). Put this exact sentence in the PR body AND the --tests text: \"{emu['waiver']}\". "
            f"If the change turns out to need it, say so in report NOTES and run `MM test --emulator` instead "
            f"(no waiver sentence then).")


def repo_rules(cfg):
    lines = []
    if cfg.get("workerInstructions"):
        lines.append("Read these repo instruction files before coding (paths relative to the worktree): "
                     + ", ".join(cfg["workerInstructions"]))
    if cfg.get("workerNotes"):
        lines.append(str(cfg["workerNotes"]))
    return "\n".join(lines)


def manager_thread(ctx):
    try:
        return threads.manager_id(ctx)
    except MMError:
        return ""


def prompt_values(ctx, st, m, ln, worktree=None):
    cfg = st["config"]
    rev = cfg.get("review") or {}
    coding = C.companion_skill("ponytail")
    return {"key": m["id"], "title": m.get("title", ""), "goal": m.get("goal") or "(see ticket)",
            "worktree": worktree or ln.get("worktree") or "<lane worktree>", "lane": ln["id"],
            "base": m.get("base") or cfg["baseBranch"], "delivery": cfg["delivery"],
            "branch": branch_for(m), "areas": ", ".join(m.get("areas", [])) or "unknown",
            "merged": merged_text(ln), "testCommand": cfg.get("testCommand", ""),
            "maxRounds": rev.get("maxRounds", ""), "selfTag": rev.get("selfTag", ""),
            "levelGuide": rev.get("levelGuide", ""), "levels": ", ".join(rev.get("levels") or {}),
            "defaultLevel": rev.get("default", ""), "mm": MM_CALL, "emulatorRule": emulator_rule(cfg, m),
            "repoRules": repo_rules(cfg), "pausedRules": S.paused_rules(cfg, m["id"]),
            "manager": manager_thread(ctx), "codingSkill": fwd(coding) if coding else ""}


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
    flags = {"paused": paused, "emulator": bool(st["config"].get("emulator")), "repoRules": bool(v["repoRules"]),
             "manager": bool(v["manager"]), "codingSkill": bool(v["codingSkill"]),
             "codeGraph": codegraph.available()}

    def full():
        return render(read_text(TEMPLATE), v, v["delivery"], flags)

    if kind == "new":
        text = full()
    elif kind == "retry":
        text = RETRY_SAME.format(err=err, **v)
    elif kind == "retry-new":
        text = full() + RETRY_NEW.format(err=err, **v)
        if answer:
            text += f"\n\nDecision: {answer}"
    elif kind == "decision":
        if not answer:
            raise UsageError("--answer required for kind decision")
        text = DECISION.format(answer=answer.strip().rstrip("."), **v)
    elif kind == "limit":
        text = LIMIT.format(phase=phase, report=last_ingested(ctx, m["id"], "partial"), **v)
    else:
        text = STUCK.format(phase=phase, **v)
    if m.get("status") == S.AWAITING_TESTS and not paused:
        text += "\n\n" + UNPAUSED.format(**v)
    if paused and kind in ("retry", "decision", "limit", "stuck"):  # template kinds carry the {{#paused}} block
        text += "\n\n" + S.paused_rules(st["config"], m["id"])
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


# ---------- t3code requests ----------

def tier_spec(st, m):
    tiers = st["config"]["models"]["tiers"]
    if m.get("tier") not in tiers:
        raise UsageError(f"{m['id']}: tier {m.get('tier')!r} is not in models.tiers ({', '.join(tiers)})")
    return tiers[m["tier"]]


def worker_launch(st, m, ln, prompt_path, worktree):
    key = m["id"]
    return threads.launch_request(key, f"mm {ln['id']} {key}", tier_spec(st, m),
                                  {"type": "existing_worktree", "worktreePath": fwd(worktree)},
                                  LAUNCH_TASK.format(key=key, prompt=fwd(prompt_path)))


def emit_launch(key, request):
    threads.line("LAUNCH", key, request)
    emit("TODO", f"call t3_thread_launch with exactly that JSON, then: mm record {key} --thread <threadId> "
                 f"(launch failed: mm record {key} --failed \"<error>\")")


def emit_send(ctx, key, thread, text):
    if not threads.deliver(ctx, key, thread, text):
        emit("TODO", f"call t3_thread_send with exactly that JSON (send failed: mm record {key} --failed \"<error>\")")


# ---------- next ----------

def mission_and_lane(st, key):
    m = S.mission(st, key)
    if m is None:
        raise UsageError(f"no mission {key}")
    ln = S.lane_of(st, key)
    if ln is None:
        raise UsageError(f"{key}: lane {m.get('lane')} not in state")
    return m, ln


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


def dispatch_plan(ctx, st):
    """[(tag, message, key-to-dispatch or None)] for every lane that has a candidate mission."""
    cfg = st["config"]
    if cfg.get("draining"):
        return [("NONE", "draining", None)]
    free = cfg["maxSessions"] - S.slots_used(st)
    cands = candidates(st)
    if not cands:
        return [("NONE", "no ready lane", None)]
    out, shown = [], 0
    for ln, m, hold in cands:
        if hold:
            out.append(("HELD", f"{ln['id']} {m['id']} by {hold['lane']} ({hold['mission']}: {','.join(hold['areas'])})", None))
            continue
        if shown >= free:
            out.append(("WAIT", f"{ln['id']} {m['id']} slots full", None))
            continue
        shown += 1
        out.append(("READY", f"{ln['id']} {m['id']} tier={m.get('tier')} → mm dispatch {m['id']}", m["id"]))
    return out


def cmd_next(ctx, args):
    for tag, msg, _ in dispatch_plan(ctx, S.load(ctx)):
        emit(tag, msg)
    return 0


# ---------- dispatch ----------

def guard_worktree(ctx, st, ln, wt, base):
    error = hooks.install(lambda *a: git(ctx, *a), ctx.p("hooks", ln["id"]), wt, base, st["config"]["delivery"],
                          ctx.p("tested"))
    if error:
        raise MMError(f"cannot install the pre-push guard in {wt}: {error}")


def create_worktree(ctx, st, ln, base):
    cfg = st["config"]
    # absolute: t3code and the lane guard use it from other folders (a relative worktreeRoot is relative to the repo)
    wt = fwd(Path(os.path.abspath(ctx.repo / cfg["worktreeRoot"] / ln["id"])))
    if Path(wt).exists() and (not Path(wt).is_dir() or any(Path(wt).iterdir())):  # an empty leftover is fine
        raise MMError(f"{wt} exists but is not recorded as {ln['id']}'s worktree; inspect it (never deleted)")
    for args in (("fetch", "origin", base), ("worktree", "add", "--detach", wt, f"origin/{base}")):
        r = ctx.act(f"git {' '.join(args)}", git, ctx, *args)
        if r is not None and not r.ok:
            raise MMError(f"git {args[0]} {args[1]} failed: {short(r.err, 200)}")
    for rel in cfg.get("envFiles", []):
        src, dst = ctx.repo / rel, Path(wt) / rel
        if not src.exists():
            emit("WARN", f"env file missing in main checkout: {rel}")
            continue
        def copy(s=src, d=dst):  # copy, never read
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)
        ctx.act(f"copy env file {rel}", copy)
    codegraph.setup(ctx, wt)
    return wt


def cmd_dispatch(ctx, args):
    ctx.require_manager("dispatch")
    with state_lock(ctx):
        st = S.load(ctx)
        C.require_valid(st["config"], ctx.repo)
        m, ln = mission_and_lane(st, args.key)
        cfg = st["config"]
        key = m["id"]
        if not args.force:
            if cfg.get("draining"):
                raise UsageError("draining: no new dispatches")
            nstate, nkey, det = schedule.lane_next(st, ln)
            if (nstate, nkey) != ("ready", key):
                raise UsageError(f"{ln['id']} not ready for {key}: {nstate} {nkey or ''} {det}".strip())
            if S.slots_used(st) >= cfg["maxSessions"]:
                raise UsageError("slots full")
            hold = schedule.overlap_holds(st, ln, m.get("areas", []))
            if hold:
                raise UsageError(f"{key} areas overlap {hold['lane']} ({hold['mission']}: {','.join(hold['areas'])}); wait")
        tier_spec(st, m)  # fail before touching git
        threads.manager_id(ctx)  # the worker's report must have somewhere to go
        base = m.get("base") or cfg["baseBranch"]
        wt = ln.get("worktree")
        if wt and Path(wt).exists():
            dirty = dirty_lines(ctx, wt)
            if dirty:  # e.g. a parked mission left work behind: never carried into the next branch
                emit("TODO", f"ask user: {ln['id']} worktree dirty: {' | '.join(dirty[:6])} (never deleted)")
                return 1
        else:
            wt = create_worktree(ctx, st, ln, base)
            ln["worktree"] = wt
            S.save(ctx, st)  # keep the worktree on record even if a later step fails
        if not ctx.dry:
            guard_worktree(ctx, st, ln, wt, base)
        m["branch"] = args.branch or branch_for(m)
        _, path = build_prompt(ctx, st, m, ln, "new", worktree=wt)
        if ctx.dry:
            emit("DRY", f"launch a worker thread with prompts/{path.name}, then record")
            return 0
        retire_worker(ln, "lane-next")
        m["status"] = "running"
        m["attempts"] = m.get("attempts", 0) + 1
        m["dispatchedAt"] = clock.iso()
        ln["current"], ln["hold"] = key, None
        ln["worker"] = {**NO_WORKER, "tier": m["tier"], "mission": key}
        request = worker_launch(st, m, ln, path, wt)
        S.save(ctx, st)
    try:  # the tracker label goes on as soon as work starts; never blocks the dispatch
        tagged = jira.tag(ctx, st, m)
        if tagged:
            sub(tagged)
    except MMError as e:
        emit("WARN", f"{e} (worker's mm jira start retries)")
    emit("OK", f"{key} → {ln['id']} tier={m['tier']} branch={m['branch']} worktree={wt}")
    emit_launch(key, request)
    watch.ensure(ctx)
    return 0


def retire_worker(ln, reason):
    """Move the lane's worker to history. mm never stops or deletes threads."""
    old = ln.get("worker") or {}
    if old.get("threadId"):
        ln.setdefault("workersUsed", []).append({**old, "retiredReason": reason})
    ln["worker"] = dict(NO_WORKER)


# ---------- resume ----------

RESUME_FROM = {"retry": {"failed", "partial_retry"}, "decision": {"waiting_user", "partial_retry", S.AWAITING_TESTS},
               "limit": {"waiting_limit", "partial_retry"}, "stuck": {"running", "orphaned", "partial_retry"}}


def prepare_awaiting(ctx, st, m, ln):
    """awaiting_tests → back into its lane once tests are un-paused. Refuses while paused, with slots full, or while
    the lane runs another mission (resume once idle). Checks the mission branch out in the lane worktree (created if
    missing; dirty → refuse, never discarded) and puts the parked worker back on the lane. Returns the worktree."""
    key, cfg = m["id"], st["config"]
    if S.tests_paused(ctx):
        raise UsageError(f"tests still paused (.missions/tests-paused exists): {key} stays awaiting_tests until the "
                         "owner lifts the pause")
    if S.slots_used(st) >= cfg["maxSessions"]:
        raise UsageError(f"slots full ({S.slots_used(st)}/{cfg['maxSessions']}): resume {key} once one frees")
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
    saved = m.pop("worker", None) or {}
    if (ln.get("worker") or {}).get("threadId") != saved.get("threadId"):
        retire_worker(ln, "awaiting-resume")  # the lane's last worker makes way for the parked one
    ln["worker"] = dict(saved) if saved.get("threadId") else dict(NO_WORKER)
    ln["current"], ln["hold"] = key, None
    return wt


def cmd_resume(ctx, args):
    ctx.require_manager("resume")
    with state_lock(ctx):
        st = S.load(ctx)
        C.require_valid(st["config"], ctx.repo)
        m, ln = mission_and_lane(st, args.key)
        key, kind = m["id"], args.kind
        if m.get("status") not in RESUME_FROM[kind]:
            raise UsageError(f"{key} is {m.get('status')}; --kind {kind} needs {'|'.join(sorted(RESUME_FROM[kind]))}")
        if kind == "decision" and not args.answer:
            raise UsageError("--answer required")
        if m.get("status") == S.AWAITING_TESTS:
            prepare_awaiting(ctx, st, m, ln)
        threads.manager_id(ctx)
        wt = ln.get("worktree")
        if not wt or not Path(wt).exists():
            raise MMError(f"{ln['id']} has no worktree; inspect, then mm set {key} status=pending + mm dispatch")
        worker = dict(ln.get("worker") or {})
        thread = worker.get("threadId") if worker.get("mission") == key else None
        fresh = args.fresh or not thread or worker.get("tier") != m.get("tier")
        if not ctx.dry:
            guard_worktree(ctx, st, ln, wt, m.get("base") or st["config"]["baseBranch"])
        text, path = build_prompt(ctx, st, m, ln, "retry-new" if fresh else kind, args.answer, worktree=wt)
        if ctx.dry:
            emit("DRY", f"{'new worker' if fresh else 'message ' + thread} with prompts/{path.name}")
            return 0
        if kind == "decision":
            m.setdefault("answers", []).append(args.answer)
        if m["status"] == "running":
            m["resumedAt"] = clock.iso()
        else:
            record_resume(st, key)
        if fresh:
            retire_worker(ln, "replaced")
            ln["worker"] = {**NO_WORKER, "tier": m["tier"], "mission": key}
            request = worker_launch(st, m, ln, path, wt)
        S.save(ctx, st)
    emit("OK", f"{key} resumed ({kind}) → running")
    if fresh:
        emit_launch(key, request)
    else:
        emit_send(ctx, key, thread, text)
    watch.ensure(ctx)
    return 0
