"""Manager commands: init, add, status, watch, ingest, nudge, scrub, drain, set, move, config, migrate."""
import contextlib
import json
import os
import re
import shutil
from pathlib import Path

from . import clock, emulator, heartbeat, liveness, reports, run, schedule, sessions
from . import state as S
from .fsio import FileLock, dump_json, load_json, move, move_tree, read_text, write_atomic
from .out import MMError, UsageError, emit, short, sub

RUN_DIRS = ["reports", "reports/ingested", "status", "locks", "prompts", "logs", "archived"]
NO_SESSION = {"short": None, "uuid": None, "model": None}


# ---------- shared helpers ----------

def state_lock(ctx):
    return contextlib.nullcontext() if ctx.dry else FileLock(ctx.p("locks", "state.lock"))


def git(ctx, *args):
    return run.run(["git", *args], cwd=ctx.repo)


def worktree_paths(ctx):
    r = git(ctx, "worktree", "list", "--porcelain")
    if not r.ok:
        return None
    return {Path(l[len("worktree "):]).resolve() for l in r.out.splitlines() if l.startswith("worktree ")}


def dirty_lines(ctx, wt):
    r = git(ctx, "-C", wt, "status", "--porcelain")
    return [l for l in r.out.splitlines() if l.strip()] if r.ok else None


def fwd(path):
    return str(path).replace("\\", "/")


def ensure_dirs(ctx, lane_ids):
    for d in RUN_DIRS:
        ctx.p(*d.split("/")).mkdir(parents=True, exist_ok=True)
    for lid in lane_ids:
        ctx.p("events", lid, "done").mkdir(parents=True, exist_ok=True)


def new_lane(ctx, lid, queue):
    return {"id": lid, "queue": list(queue), "current": None, "worktree": None,
            "eventsDir": fwd(ctx.p("events", lid)), "session": dict(NO_SESSION),
            "sessionsUsed": [], "missionsDone": [], "hold": None}


def pending_reports(ctx, settle=0):
    """[(key, path)] for reports/*.md not yet ingested, oldest first."""
    d = ctx.p("reports")
    if not d.is_dir():
        return []
    now = clock.now().timestamp()
    files = [f for f in d.glob("*.md") if f.is_file() and not f.name.startswith(".")]
    files = [f for f in files if now - f.stat().st_mtime >= settle]
    return [(f.stem, f) for f in sorted(files, key=lambda f: f.stat().st_mtime)]


def stop_session(ctx, sess, why):
    short_id = (sess or {}).get("short")
    if not short_id:
        return
    r = ctx.act(f"claude stop {short_id}", sessions.stop, short_id)
    if r is not None and not r.ok and "not running" not in (r.err + r.out).lower():
        emit("WARN", f"claude stop {short_id} ({why}): {short(r.err or r.out, 120)}")


def retire_session(ctx, ln, reason, stop=True):
    sess = ln.get("session") or {}
    if sess.get("short"):
        if stop:
            stop_session(ctx, sess, reason)
        r = ctx.act(f"claude rm {sess['short']}", sessions.rm, sess["short"])
        if r is not None and not r.ok:
            emit("WARN", f"claude rm {sess['short']}: {short(r.err or r.out, 120)}")
        ln.setdefault("sessionsUsed", []).append({**sess, "retiredReason": reason})
    ln["session"] = dict(NO_SESSION)


def _norm(path):
    """Comparable form of a host path: lower-case, forward slashes, Docker Desktop /run/desktop/mnt/host/x/… → x:/…"""
    p = str(path).replace("\\", "/").rstrip("/").lower()
    m = re.match(r"^/run/desktop/mnt/host/([a-z])/(.*)$", p)
    return f"{m.group(1)}:/{m.group(2)}" if m else p


def mounting_containers(wt):
    """[(name, source)] of containers (any state) with a bind mount at or under wt. [] when docker is absent."""
    ids = run.run(["docker", "ps", "-a", "-q"], timeout=30)
    if not ids.ok or not ids.out.split():
        return []
    r = run.run(["docker", "inspect", *ids.out.split(), "--format", "{{.Name}}|{{range .Mounts}}{{.Source}};{{end}}"],
                timeout=60)
    if not r.ok:
        return []
    base, hits = _norm(wt), []
    for line in r.out.splitlines():
        name, _, srcs = line.partition("|")
        for src in filter(None, srcs.split(";")):
            n = _norm(src)
            if n == base or n.startswith(base + "/"):
                hits.append((name.lstrip("/"), src))
                break
    return hits


def release_worktree(ctx, ln, wt):
    """Free what pins a lane worktree on Windows (delete then fails with 'permission denied'): the lane's session
    (its cwd; `claude stop` is async) and containers bind-mounting dirs under it (the dev compose stack)."""
    short_id = (ln.get("session") or {}).get("short")
    if short_id and not ctx.dry and not sessions.stop_and_wait(short_id):
        emit("WARN", f"{ln['id']}: session {short_id} still alive; worktree delete may fail")
    for name, src in mounting_containers(wt):
        ctx.act(f"docker rm -f {name}", run.run, ["docker", "rm", "-f", name], timeout=120)
        emit("WARN", f"{ln['id']}: removed container {name} (bind-mounted {short(src, 80)}); volumes kept, "
                     "next `docker compose up` recreates it")


def sweep_leftovers(ctx, ln, wt):
    """git dropped the worktree but the directory survived (a handle was open during the delete). Remove it when it
    holds no files, is the lane's own directory, and git no longer lists it."""
    git(ctx, "worktree", "prune")
    path = Path(wt)
    if not path.exists():
        return True
    listed = worktree_paths(ctx)
    if path.name != ln["id"] or (listed is not None and path.resolve() in listed):
        return False
    if any(p.is_file() for p in path.rglob("*")):
        return False
    ctx.act(f"remove leftover empty tree {wt}", shutil.rmtree, path, ignore_errors=True)
    return ctx.dry or not path.exists()


def remove_worktree(ctx, ln):
    """True when the lane has no worktree left. Never forces; dirty trees are kept and reported."""
    wt = ln.get("worktree")
    if not wt:
        return True
    if not Path(wt).exists():
        ln["worktree"] = None
        return True
    dirty = dirty_lines(ctx, wt)
    if dirty:
        ln["cleanup"] = "dirty"
        emit("TODO", f"ask user: {ln['id']} worktree dirty, kept ({wt}): {short(' | '.join(dirty[:6]), 200)}")
        return False
    release_worktree(ctx, ln, wt)
    r = None
    for attempt in range(3):  # transient handles (indexer, AV, just-stopped process) clear within seconds
        r = ctx.act(f"git worktree remove {wt}", git, ctx, "worktree", "remove", wt)
        if r is None or r.ok:
            break
        clock.sleep(2 * (attempt + 1))
    if r is not None and not r.ok and not sweep_leftovers(ctx, ln, wt):
        ln["cleanup"] = "remove-failed"
        emit("WARN", f"{ln['id']} git worktree remove failed: {short(r.err, 160)}")
        return False
    ln["worktree"] = None
    ln.pop("cleanup", None)
    return True


def refresh_blocked(st):
    """blocked → pending once every blocker is done."""
    done = S.done_keys(st)
    freed = []
    for m in st.get("missions", []):
        if m.get("status") == "blocked" and all(b in done for b in m.get("blockedBy", [])):
            m["status"] = "pending"
            freed.append(m["id"])
    return freed


# ---------- init ----------

def build_state(ctx, plan):
    errs = []
    cfg = S.deep_merge(S.defaults(), plan.get("config", {}))
    if not cfg.get("worktreeRoot"):
        cfg["worktreeRoot"] = fwd(ctx.repo.parent / f"{ctx.repo.name}-worktrees")
    for k in ("baseBranch", "testCommand"):
        if not cfg.get(k):
            errs.append(f"config.{k} missing")
    if cfg.get("delivery") not in ("pr", "push"):
        errs.append("config.delivery must be pr | push")
    if cfg.get("delivery") == "pr" and not cfg["review"].get("hookUrl"):
        errs.append("config.review.hookUrl missing")
    if cfg.get("workerModelDefault") not in S.MODELS:
        errs.append(f"config.workerModelDefault not in {sorted(S.MODELS)}")
    if not _lanes_ok(cfg.get("maxSessions")):
        errs.append("config.maxSessions must be a whole number >= 1")
    if cfg.get("maxTests") is not None and not _lanes_ok(cfg.get("maxTests")):
        errs.append("config.maxTests must be null (unlimited) or a whole number >= 1")

    done = list(plan.get("doneKeys", []))
    missions = parse_missions(plan, cfg.get("workerModelDefault"), errs)
    queues = plan_queues(plan, missions, errs)
    by_id = {m["id"]: m for m in missions}
    for m in missions:
        q = queues.get(m["lane"], [])
        for b in m["blockedBy"]:
            if b in done:
                continue
            if b not in by_id:
                errs.append(f"{m['id']}: blocker {b} unknown (add to plan doneKeys if already merged)")
            elif b not in q or m["id"] not in q or q.index(b) > q.index(m["id"]):
                errs.append(f"{m['id']}: blocker {b} must sit earlier in the same lane")
    if errs:
        raise UsageError("plan invalid:\n  " + "\n  ".join(errs))
    return {"schemaVersion": S.SCHEMA, "source": plan.get("source", {}), "config": cfg,
            "doneKeys": done, "missions": missions,
            "lanes": [new_lane(ctx, lid, q) for lid, q in queues.items()]}


def parse_missions(plan, model_default, errs):
    """Plan missions → state missions; per-mission problems go to errs."""
    missions, seen = [], set()
    for raw in plan.get("missions", []):
        key = raw.get("id")
        if not key:
            errs.append("mission without id")
            continue
        if key in seen:
            errs.append(f"{key}: duplicate id")
            continue
        seen.add(key)
        m = {"id": key, "jira": raw.get("jira", key), "title": raw.get("title", ""),
             "goal": raw.get("goal", ""), "areas": list(raw.get("areas", [])),
             "blockedBy": list(raw.get("blockedBy", [])), "links": list(raw.get("links", [])),
             "base": raw.get("base"), "model": raw.get("model") or model_default,
             "lane": raw.get("lane"), "status": "pending", "branch": None, "attempts": 0,
             "summary": None, "pr": None}
        if raw.get("frontend") is not None:  # explicit override; absent = derived (S.is_frontend)
            try:
                m["frontend"] = S.parse_bool(raw["frontend"])
            except UsageError as e:
                errs.append(f"{key}: frontend {e}")
        if m["model"] not in S.MODELS:
            errs.append(f"{key}: model {m['model']!r} not in {sorted(S.MODELS)}")
        if not m["lane"]:
            errs.append(f"{key}: lane missing")
        if not str(m["goal"]).strip():
            errs.append(f"{key}: goal empty (paste ticket description + AC)")
        missions.append(m)
    if not missions:
        errs.append("plan has no missions")
    return missions


def plan_queues(plan, missions, errs):
    """{laneId: [keys]} from plan lanes (or mission order); each mission in exactly one queue."""
    if plan.get("lanes"):
        queues = {l["id"]: list(l.get("queue", [])) for l in plan["lanes"]}
    else:
        queues = {}
        for m in missions:
            if m["lane"]:
                queues.setdefault(m["lane"], []).append(m["id"])
    by_id = {m["id"]: m for m in missions}
    placed = {}
    for lid, q in queues.items():
        for k in q:
            if k not in by_id:
                errs.append(f"lane {lid}: unknown mission {k}")
            elif by_id[k]["lane"] != lid:
                errs.append(f"{k}: in lane {lid} queue but mission.lane={by_id[k]['lane']}")
            placed[k] = placed.get(k, 0) + 1
    for m in missions:
        if placed.get(m["id"], 0) != 1:
            errs.append(f"{m['id']}: must be in exactly one lane queue (found {placed.get(m['id'], 0)})")
    return queues


def add_exclude(ctx):
    r = git(ctx, "rev-parse", "--path-format=absolute", "--git-common-dir")
    gitdir = Path(r.out.strip()) if r.ok and r.out.strip() else ctx.repo / ".git"
    path = gitdir / "info" / "exclude"
    text = read_text(path) if path.exists() else ""
    if any(l.strip() in (".missions", ".missions/", "/.missions/", "/.missions") for l in text.splitlines()):
        return
    write_atomic(path, text + ("\n" if text and not text.endswith("\n") else "") + ".missions/\n")


def cmd_init(ctx, args):
    ctx.require_manager("init")
    if ctx.state_path.exists():
        raise UsageError("state.json exists; use mm set / mm config")
    st = build_state(ctx, load_json(args.plan))
    base = st["config"]["baseBranch"]
    r = git(ctx, "ls-remote", "--heads", "origin", base)
    if not r.ok:
        raise MMError(f"git ls-remote failed: {short(r.err, 160)}")
    if not r.out.strip():
        raise MMError(f"base branch {base} not on origin; ask user to push it first")
    ctx.act("create .missions dirs", ensure_dirs, ctx, [l["id"] for l in st["lanes"]])
    ctx.act("add .missions/ to .git/info/exclude", add_exclude, ctx)
    with state_lock(ctx):
        S.save(ctx, st)
    emit("OK", f"state written: {len(st['lanes'])} lanes, {len(st['missions'])} missions, "
               f"base={base}, delivery={st['config']['delivery']}")
    return 0


# ---------- add ----------

def wait_cycle(missions, queues, done):
    """First deadlock among unfinished missions as [k, ..., k], or None. Edges: blockers + lane order."""
    deps = {m["id"]: {b for b in m.get("blockedBy", []) if b not in done}
            for m in missions if m["id"] not in done}
    for q in queues.values():
        live = [k for k in q if k in deps]
        for prev, k in zip(live, live[1:]):
            deps[k].add(prev)
    seen, path = {}, []

    def visit(k):
        seen[k] = "open"
        path.append(k)
        for d in sorted(deps[k] & deps.keys()):
            if seen.get(d) == "open":
                return path[path.index(d):] + [d]
            if d not in seen and (cyc := visit(d)):
                return cyc
        seen[k] = "closed"
        path.pop()
        return None

    for k in deps:
        if k not in seen and (cyc := visit(k)):
            return cyc
    return None


def config_drift(cfg, over, prefix=""):
    """Dotted keys where the plan's config block differs from the run's."""
    out = []
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            out += config_drift(cfg[k], v, f"{prefix}{k}.")
        elif cfg.get(k) != v:
            out.append(prefix + k)
    return out


def cmd_add(ctx, args):
    """Append a plan's missions to a running state. Never touches a lane's current or in-flight mission."""
    ctx.require_manager("add")
    plan = load_json(args.plan)
    with state_lock(ctx):
        st = S.load(ctx)
        cfg = st["config"]
        errs = []
        model_default = cfg.get("workerModelDefault") or S.defaults().get("workerModelDefault")
        missions = parse_missions(plan, model_default, errs)
        queues = plan_queues(plan, missions, errs)
        errs += [f"bad lane id {lid!r} (letters, digits, - and _)" for lid in queues if not _LANE_ID.match(lid)]
        live, done_before, archived = {m["id"] for m in st.get("missions", [])}, S.done_keys(st), S.archived_ids(ctx)
        for m in missions:
            k = m["id"]
            if k in live:
                errs.append(f"{k}: already in state")
            elif k in done_before:
                errs.append(f"{k}: already in doneKeys")
            elif k in archived:
                errs.append(f"{k}: already archived")
        done = done_before | set(plan.get("doneKeys", []))
        known = live | {m["id"] for m in missions}
        for m in missions:
            q = queues.get(m["lane"], [])
            for b in m["blockedBy"]:
                if b in done:
                    continue
                if b not in known:
                    errs.append(f"{m['id']}: blocker {b} unknown (add to plan doneKeys if already merged)")
                elif b in q and m["id"] in q and q.index(b) > q.index(m["id"]):
                    errs.append(f"{m['id']}: blocker {b} must sit earlier in the same lane")
        if not errs:
            final = {l["id"]: list(l.get("queue", [])) for l in st.get("lanes", [])}
            for lid, q in queues.items():
                final.setdefault(lid, []).extend(q)
            cyc = wait_cycle(st.get("missions", []) + missions, final, done)
            if cyc:
                errs.append("blockers deadlock (blocker or lane order): " + " → ".join(cyc))
        if errs:
            raise UsageError("plan invalid:\n  " + "\n  ".join(errs))

        drift = config_drift(cfg, plan.get("config"))
        if drift:
            emit("WARN", f"plan config ignored; run keeps its own ({', '.join(drift)} differ)")
        for k in plan.get("doneKeys", []):
            m = S.mission(st, k)
            if m and m.get("status") != "merged":
                emit("WARN", f"plan doneKeys has {k}, live and {m.get('status')}: its lane will skip it")
            S.add_done(st, k)
        st.setdefault("missions", []).extend(missions)
        added = []
        for lid, q in queues.items():
            ln = S.lane(st, lid)
            if ln is None:
                st.setdefault("lanes", []).append(new_lane(ctx, lid, q))
                added.append(f"{lid}(new)")
            else:
                ln["queue"] = list(ln.get("queue", [])) + q
                added.append(lid)
        new_ids = [a[:-len("(new)")] for a in added if a.endswith("(new)")]
        if new_ids:
            ctx.act(f"create events/{','.join(new_ids)}", ensure_dirs, ctx, new_ids)
        S.save(ctx, st)
    emit("OK", f"added {len(missions)} missions to lanes {','.join(added)} → mm next")
    return 0


# ---------- status ----------

STUCK_IDLE_MIN = 20  # idle session: every legit wait refreshes the heartbeat (test 60 s, queue 30 s, review re-arm 10 m)


def stale_thresholds(cfg):
    """(busy, idle) last-activity ages in minutes (liveness.py: max of heartbeat, transcript mtime, running tool
    shell). busy = staleBusyMin, else legacy review.timeoutMin + 15; idle/stopped = stuckIdleMin. Independent: a busy
    session writes its transcript on every model step, an idle one only refreshes the heartbeat (review re-arm 10 m)."""
    busy = cfg.get("staleBusyMin") or cfg.get("review", {}).get("timeoutMin", 30) + 15
    return busy, cfg.get("stuckIdleMin") or STUCK_IDLE_MIN


def liveness_probe(cfg):
    return liveness.Probe(cfg.get("liveToolMaxMin") or liveness.LIVE_TOOL_MAX_MIN)


def status_busy(ctx, st, ln, m, agents, pending, stale_after, reconcile, probe=None):
    """stale_after = (busy, idle) minutes from stale_thresholds(); staleness = last activity (liveness.py)."""
    key, status = m["id"], m.get("status")
    hb = heartbeat.read(ctx, key)
    sess = ln.get("session") or {}
    a = sessions.find(agents, sess) if agents is not None else None
    lab = sessions.label(a) if agents is not None else "?"
    hb_age = hb.age if hb and hb.time else clock.age_min(clock.parse_iso(m.get("dispatchedAt")))
    age, via = hb_age, "hb"
    if status == "running":
        age, via = (probe or liveness.Probe()).activity(hb, sess, a, m.get("dispatchedAt"))
    pr = heartbeat.pr_number(ctx, key)
    parts = [key, status] + ([hb.phase] if hb else []) + [f"fe={'yes' if S.is_frontend(m) else 'no'}"]
    parts += [f"pr={pr}"] if pr else []
    parts.append(f"hb={round(hb_age)}m" if hb_age is not None else "hb=none")
    if status == "running" and age is not None:
        parts.append(f"act={round(age)}m via {via}")
    if sess.get("short"):
        parts.append(f"session={sess['short']} {lab}")
    line = " ".join(parts)
    lid = ln["id"]

    if status == "waiting_user":
        emit(lid, f"{line} ASK: {short(m.get('question'), 300)} → mm resume {key} --kind decision --answer \"…\"")
        return False
    if status == "waiting_limit":
        at = clock.parse_iso(m.get("resumeAt"))
        due = at is not None and at <= clock.now()
        when = m.get("resumeAt") or m.get("resumeHint") or "?"
        emit(lid, f"{line} resumeAt={when}" + (f" DUE → mm resume {key} --kind limit" if due else ""))
        return False
    if status == "partial_retry":
        emit(lid, f"{line} PARTIAL (not a usage limit): {short(m.get('lastError'), 200)} → mm resume {key} --kind retry")
        return False
    if status == "orphaned":
        emit(lid, f"{line} ORPHANED → inspect worktree + PR before re-dispatch")
        return False
    if key in pending:
        emit(lid, f"{line} REPORT pending → mm ingest")
        return False
    if agents is not None and lab in ("gone", "failed"):
        if reconcile:
            m["status"] = "orphaned"
        emit(lid, f"{line} ORPHANED (session {lab})" + ("" if reconcile else " → mm status --reconcile"))
        return reconcile
    busy_after, idle_after = stale_after
    stale = age is None or age > (busy_after if lab in ("busy", "?") else idle_after)
    if not stale:
        emit(lid, line)
    elif lab == "busy":
        emit(lid, f"{line} STALE busy (no transcript/tool activity) → likely permission prompt or hang: "
                  f"tell user `claude attach {sess.get('short')}`")
    elif lab == "?":
        emit(lid, f"{line} STALE (session state unknown)")
    else:
        emit(lid, f"{line} STUCK → resume once: mm resume {key} --kind stuck")
        if sess.get("short"):
            tail = sessions.logs_tail(sess["short"], 40)
            is_limit, reset = sessions.limit_hint(tail)
            if is_limit:
                sub(f"LIMIT reset={reset or '?'} → usage-limit row")
            for l in tail[-12:]:
                sub(short(l, 160))
    return False


def cmd_status(ctx, args):
    if args.reconcile:
        ctx.require_manager("status --reconcile")
    with state_lock(ctx) if args.reconcile else contextlib.nullcontext():
        st = S.load(ctx)
        cfg = st["config"]
        stale_after = stale_thresholds(cfg)
        probe = liveness_probe(cfg)
        agents = sessions.agents()
        if agents is None:
            emit("WARN", "claude agents unavailable; session checks skipped")
        wts = worktree_paths(ctx)
        pending = {k for k, _ in pending_reports(ctx)}
        emit("SLOTS", f"{S.slots_used(st)}/{cfg.get('maxSessions', 3)} "
                      f"tests<={cfg.get('maxTests') or ('1' if cfg.get('serializeTests') else 'any')} "
                      f"draining={'yes' if cfg.get('draining') else 'no'}"
                      + (" tests=PAUSED (workers deliver to awaiting_tests, never merge)" if S.tests_paused(ctx) else ""))
        changed = False
        lane_ids = set()
        for ln in st.get("lanes", []):
            lid = ln["id"]
            lane_ids.add(lid)
            state_, key, detail = schedule.lane_next(st, ln)
            if state_ == "busy":
                changed |= status_busy(ctx, st, ln, S.mission(st, key), agents, pending, stale_after, args.reconcile,
                                       probe)
            elif state_ == "ready":
                nm = S.mission(st, key) or {}
                emit(lid, f"idle next={key} ready fe={'yes' if S.is_frontend(nm) else 'no'}")
            elif state_ in ("blocked", "held"):
                emit(lid, f"idle next={key} {state_} by {detail}")
            elif state_ == "failed":
                emit(lid, f"{key} FAILED: {short(detail, 200)}")
            elif state_ == "missing":
                emit("WARN", f"{lid}: {key} {detail}")
            else:
                emit(lid, "queue empty" + (f" (worktree kept: {ln.get('cleanup', 'present')})" if ln.get("worktree") else ""))
            wt = ln.get("worktree")
            if wt and wts is not None and Path(wt).resolve() not in wts:
                emit("WARN", f"{lid} worktree not in git worktree list: {wt}")
        for m in st.get("missions", []):
            if m.get("lane") not in lane_ids:
                emit("WARN", f"{m['id']} lane {m.get('lane')} not in lanes (mm migrate recreates it)")
        awaiting = [m for m in st.get("missions", []) if m.get("status") == S.AWAITING_TESTS]
        if awaiting:
            emit("AWAITING", f"{len(awaiting)} tests deferred: " + " ".join(
                f"{m['id']}#{(m.get('pr') or {}).get('number') or '-'}({m.get('lane')})" for m in awaiting)
                + (" (tests paused)" if S.tests_paused(ctx)
                   else " → tests back: mm resume <KEY> --kind decision --answer \"…\" (needs a slot + idle lane)"))
        emit("REPORTS", f"pending={len(pending)}" + (f" {','.join(sorted(pending))} → mm ingest" if pending else ""))
        emulator.warn_duplicates(cfg, agents)  # >1 qemu-system*: WARN only, never kills
        if changed:
            S.save(ctx, st)
    return 0


# ---------- watch ----------

def cmd_watch(ctx, args):
    """Exit on a pending report or timeout. --ingest applies reports first; --tick runs the whole manager wake-up."""
    ctx.require_manager("watch")
    elapsed = 0
    seen = set()
    _newly_stuck(ctx, seen)  # already stale at start: the last wake-up saw them, do not wake again for them
    while True:
        ready = pending_reports(ctx, settle=2)
        if ready:
            emit("REPORT", " ".join(k for k, _ in ready))
            return _after_watch(ctx, args)
        if elapsed and elapsed % 60 < args.interval:  # cheap heartbeat scan once a minute
            stuck = _newly_stuck(ctx, seen)
            if stuck:
                emit("STUCK", " ".join(stuck) + ("" if args.tick else " → mm status"))
                return _after_watch(ctx, args) if args.tick else 0
        if elapsed >= args.timeout:
            emit("TIMEOUT", f"{args.timeout // 60}m" + ("" if args.tick else " → mm status --reconcile"))
            return _after_watch(ctx, args) if args.tick else 0
        clock.sleep(args.interval)
        elapsed += args.interval


def _newly_stuck(ctx, seen):
    """Running missions whose last activity (heartbeat, transcript, running tool; liveness.py) is past the
    threshold for their session state (busy: staleBusyMin, else stuckIdleMin), not reported before. `seen` keeps
    reported keys; fresh activity clears one."""
    try:
        st = S.load(ctx)
    except (UsageError, OSError, ValueError):
        return []
    cfg = st.get("config", {})
    busy_after, idle_after = stale_thresholds(cfg)
    crossed = []  # cheap prefilter: a fresh heartbeat is fresh activity whatever the session does
    for m in st.get("missions", []):
        if m.get("status") != "running":
            continue
        hb = heartbeat.read(ctx, m["id"])
        age = hb.age if hb and hb.time else clock.age_min(clock.parse_iso(m.get("dispatchedAt")))
        if age is None or age <= min(busy_after, idle_after):
            seen.discard(m["id"])
        else:
            crossed.append((m, hb))
    if not crossed:
        return []
    agents = sessions.agents()
    if agents is None:
        return []
    probe = liveness_probe(cfg)
    out = []
    for m, hb in crossed:
        key = m["id"]
        sess = (S.lane(st, m.get("lane")) or {}).get("session") or {}
        a = sessions.find(agents, sess)
        age, _ = probe.activity(hb, sess, a, m.get("dispatchedAt"))
        if age is None or age <= (busy_after if sessions.label(a) == "busy" else idle_after):
            seen.discard(key)
        elif key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _after_watch(ctx, args):
    if args.tick:
        from . import tick
        args.no_dispatch = False
        return tick.cmd_tick(ctx, args)
    if args.ingest:
        return cmd_ingest(ctx, args)
    return 0


# ---------- ingest ----------

def next_ingest_index(ctx, key):
    d = ctx.p("reports", "ingested")
    return 1 + sum(1 for _ in d.glob(f"{key}.*.md")) if d.is_dir() else 1


def ingest_merged(ctx, st, m, f):
    key = m["id"]
    ln = S.lane_of(st, key)
    num, url = reports.pr_info(f)
    rounds = reports.rounds(f)
    m["status"] = "merged"
    m["mergedAt"] = clock.iso()
    if num or url:
        m["pr"] = {"number": num, "url": url, "branch": m.get("branch"), "rounds": rounds}
    m["summary"] = f.get("SUMMARY") or m.get("summary")
    if f.get("AREAS"):
        m["areas"] = f["AREAS"]
    S.add_done(st, key)
    if ln:
        stop_session(ctx, ln.get("session"), "merged")
        ln.setdefault("missionsDone", []).append(
            {"key": key, "pr": num, "summary": m["summary"], "areas": m.get("areas", [])})
    S.archive(ctx, missions=[m])
    S.remove_mission(st, key)
    freed = refresh_blocked(st)
    line = f"{key} merged pr={num or '-'} rounds={rounds} → archived, session stopped"
    if ln:
        if ln.get("queue"):
            nstate, nkey, ndet = schedule.lane_next(st, ln)
            nm = S.mission(st, nkey) if nkey else None
            hold = schedule.overlap_holds(st, ln, m.get("areas", []) + (nm.get("areas", []) if nm else []))
            ln["hold"] = hold
            if hold:
                line += f"; {ln['id']} next={nkey} HELD by {hold['lane']} ({hold['mission']}: {','.join(hold['areas'])})"
            else:
                line += f"; {ln['id']} next={nkey} {nstate}" + (f" {ndet}" if ndet else "")
        else:
            line += close_lane(ctx, st, ln)
    line += delete_local_branch(ctx, st, ln, m)
    emit("REPORT", line)
    if freed:
        sub(f"unblocked: {','.join(freed)}")
    if st["config"].get("jira", {}).get("doneOnMerge") == "manager":
        emit("TODO", f"jira {key}: transition Done")


def delete_local_branch(ctx, st, ln, m):
    """Drop the merged mission branch locally. A kept lane worktree is first detached onto origin/<base>
    (a checked-out branch cannot be deleted); dirty or missing-ref cases are left alone. Returns a line suffix."""
    branch, base = m.get("branch"), m.get("base") or st["config"]["baseBranch"]
    if not branch or branch == base:
        return ""
    wt = (ln or {}).get("worktree")
    if wt and Path(wt).exists():
        if dirty_lines(ctx, wt):
            return f"; local branch {branch} kept (worktree dirty)"
        cur = git(ctx, "-C", wt, "branch", "--show-current")
        if cur.ok and cur.out.strip() == branch:
            r = ctx.act(f"git -C {wt} switch --detach origin/{base}", git, ctx, "-C", wt, "switch", "--detach", f"origin/{base}")
            if r is not None and not r.ok:
                emit("WARN", f"{branch}: detach failed: {short(r.err, 160)}")
                return f"; local branch {branch} kept"
    if not git(ctx, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").ok:
        return ""
    r = ctx.act(f"git branch -D {branch}", git, ctx, "branch", "-D", branch)  # -D: rebase-merge never looks merged
    if r is not None and not r.ok:
        emit("WARN", f"local branch {branch} not deleted: {short(r.err, 160)}")
        return ""
    return f"; local branch {branch} deleted"


def close_lane(ctx, st, ln):
    lid = ln["id"]
    if not remove_worktree(ctx, ln):
        return f"; {lid} done, worktree kept"
    retire_session(ctx, ln, "lane-done", stop=False)  # already stopped by ingest_merged
    S.archive(ctx, lanes=[ln])
    S.remove_lane(st, lid)
    ctx.act(f"move events/{lid} → archived/events/{lid}", move_tree, ctx.p("events", lid), ctx.p("archived", "events", lid))
    return f"; {lid} done → worktree removed, lane archived"


def ingest_failed(ctx, st, m, f):
    key = m["id"]
    m["status"] = "failed"
    m["lastError"] = short(f.get("NOTES") or f.get("TESTS") or "no NOTES", 300)
    ln = S.lane_of(st, key)
    if ln:
        stop_session(ctx, ln.get("session"), "failed")
    deps = S.dependents(st, key)
    for d in deps:
        dm = S.mission(st, d)
        if dm and dm.get("status") == "pending":
            dm["status"] = "blocked"
    if m.get("attempts", 0) <= 1:
        emit("REPORT", f"{key} failed: {m['lastError']} → RETRY once: mm resume {key} --kind retry")
    else:
        emit("REPORT", f"{key} failed again: {m['lastError']}")
        emit("TODO", f"tell user: {key} failed after {m.get('attempts')} attempts; no blind retry")
    if deps:
        sub(f"blocked: {','.join(deps)}")


def ingest_decision(ctx, st, m, f):
    key = m["id"]
    m["status"] = "waiting_user"
    m["decisions"] = m.get("decisions", 0) + 1
    m["question"] = f.get("QUESTION") or f.get("NOTES") or "?"
    ln = S.lane_of(st, key)
    if ln:
        stop_session(ctx, ln.get("session"), "needs_decision")
    emit("REPORT", f"{key} needs_decision → ASK: {short(m['question'], 600)}")
    sub(f"after AskUserQuestion: mm resume {key} --kind decision --answer \"…\"")


def ingest_partial(ctx, st, m, f):
    """partial = usage-limit wait only with evidence (NOTES/TESTS/SUMMARY text, or the session log tail);
    anything else (memory reaper, test lock, env down) → partial_retry: resume same session, kind retry."""
    key = m["id"]
    notes = f.get("NOTES") or ""
    text = "\n".join(str(f.get(k) or "") for k in ("NOTES", "TESTS", "SUMMARY"))
    ln = S.lane_of(st, key)
    sess = (ln or {}).get("session") or {}
    is_limit = bool(sessions.USAGE_LIMIT_RE.search(text))
    log_hint, from_log = None, False
    if not is_limit and sess.get("short"):
        is_limit, log_hint = sessions.usage_limit_hint(sessions.logs_tail(sess["short"], 60))
        from_log = True
    if not is_limit:
        m["status"] = "partial_retry"
        m["lastError"] = short("stopped early (partial, no usage limit): " + (notes or "no NOTES"), 300)
        stop_session(ctx, sess, "partial")
        emit("REPORT", f"{key} partial, not a usage limit → partial_retry (keeps slot): {short(notes, 200)}")
        emit("TODO", f"mm resume {key} --kind retry (same session; it reruns what was left)")
        return
    m["status"] = "waiting_limit"
    at = clock.parse_iso(notes)
    hint = None
    m_reset = sessions.RESET_RE.search(notes)
    if m_reset:
        hint = m_reset.group(1).strip()
    if not at and not hint:
        hint = log_hint
    if not at and not hint and not from_log and sess.get("short"):
        _, hint = sessions.limit_hint(sessions.logs_tail(sess["short"], 60))
    m["resumeAt"] = clock.iso(at) if at else None
    m["resumeHint"] = hint
    stop_session(ctx, sess, "usage limit")
    emit("REPORT", f"{key} partial (usage limit) → waiting_limit resumeAt={m['resumeAt'] or hint or '?'}; after reset: mm resume {key} --kind limit")
    if not at and not hint:
        emit("TODO", f"ask user: when does the usage limit for {key}'s session reset? then mm set {key} resumeAt=<iso>")


def park_worktree(ctx, st, ln, m):
    """After awaiting_tests: move the lane worktree off the parked branch onto a fresh detached origin/<base>, so
    the lane's next mission starts clean. Only when clean; dirty → kept as is (next dispatch refuses). Line suffix."""
    wt, base = (ln or {}).get("worktree"), m.get("base") or st["config"]["baseBranch"]
    if not wt or not Path(wt).exists():
        return ""
    dirty = dirty_lines(ctx, wt)
    if dirty is None:
        emit("WARN", f"{ln['id']}: git status failed in {wt}; worktree left as is")
        return "; worktree left as is"
    if dirty:
        emit("TODO", f"ask user: {ln['id']} worktree dirty after {m['id']} parked, kept on its branch: "
                     f"{short(' | '.join(dirty[:6]), 200)} (never deleted; next dispatch refuses until clean)")
        return "; worktree dirty, kept"
    r = ctx.act(f"git fetch origin {base}", git, ctx, "fetch", "origin", base)
    if r is not None and not r.ok:
        emit("WARN", f"git fetch origin {base}: {short(r.err, 160)}")
    r = ctx.act(f"git -C {wt} switch --detach origin/{base}", git, ctx, "-C", wt, "switch", "--detach", f"origin/{base}")
    if r is not None and not r.ok:
        emit("WARN", f"{ln['id']}: detach failed: {short(r.err, 160)}")
        return f"; worktree still on {m.get('branch')}"
    return f"; worktree detached at origin/{base}"


def ingest_awaiting(ctx, st, m, f):
    """awaiting_tests (tests paused by the owner): PR open, review fixed except 'tests not run'. Park it: session
    stopped (kept on the mission for the later resume), branch/PR/lane kept, Jira untouched, not done (dependents
    wait), no slot, no area hold; the lane moves on to its next mission."""
    key = m["id"]
    ln = S.lane_of(st, key)
    num, url = reports.pr_info(f)
    m["status"] = S.AWAITING_TESTS
    m["awaitingSince"] = clock.iso()
    m["pr"] = {"number": num, "url": url, "branch": m.get("branch"), "rounds": reports.rounds(f)}
    m["summary"] = f.get("SUMMARY") or m.get("summary")
    if f.get("AREAS"):
        m["areas"] = f["AREAS"]
    if f.get("NOTES"):
        m["awaitingNotes"] = short(f["NOTES"], 300)
    line = f"{key} awaiting_tests pr={num or '-'} → parked (session stopped, branch + PR kept, Jira untouched)"
    if ln:
        sess = ln.get("session") or {}
        stop_session(ctx, sess, "awaiting_tests")
        if sess.get("short"):
            m["session"] = dict(sess)  # restored by mm resume; the lane's next mission gets a fresh session
            ln.setdefault("sessionsUsed", []).append({**sess, "retiredReason": "awaiting_tests"})
        ln["session"] = dict(NO_SESSION)
        if ln.get("current") == key:
            ln["current"] = None
        ln["hold"] = None
        line += park_worktree(ctx, st, ln, m)
        nstate, nkey, ndet = schedule.lane_next(st, ln)
        line += f"; {ln['id']} next={nkey or '-'} {nstate}" + (f" {ndet}" if ndet else "")
    emit("REPORT", line)
    deps = S.dependents(st, key)
    if deps:
        sub(f"still blocked by {key} until it merges: {','.join(deps)}")
    sub(f"tests un-paused later: mm resume {key} --kind decision --answer \"tests are back: run them, finish review, merge\"")


HANDLERS = {"merged": ingest_merged, "failed": ingest_failed,
            "needs_decision": ingest_decision, "partial": ingest_partial, S.AWAITING_TESTS: ingest_awaiting}


def cmd_ingest(ctx, args):
    ctx.require_manager("ingest")
    code = 0
    with state_lock(ctx):
        st = S.load(ctx)
        items = pending_reports(ctx)
        if not items:
            emit("OK", "no pending reports")
            return 0
        merged = []
        for key, path in items:
            try:
                fields = reports.parse(read_text(path))
            except reports.ReportError as e:
                emit("ERR", f"{key}: {e}; report left in place")
                code = 1
                continue
            m = S.mission(st, key)
            if m is None:
                if key in S.done_keys(st):
                    emit("WARN", f"{key}: already merged; duplicate report filed away")
                else:
                    emit("ERR", f"{key}: no such mission in state; report left in place")
                    code = 1
                    continue
            else:
                HANDLERS[fields["STATUS"]](ctx, st, m, fields)
                if fields["STATUS"] == "merged":
                    merged.append(key)
                S.save(ctx, st)
            dst = ctx.p("reports", "ingested", f"{key}.{next_ingest_index(ctx, key)}.{fields['STATUS']}.md")
            ctx.act(f"move reports/{path.name} → reports/ingested/{dst.name}", move, path, dst)
        if merged:
            nudge(ctx, st, merged)
    return code


# ---------- nudge ----------

def mergeable(ctx, pr):
    val = None
    for attempt in range(4):
        r = run.run(["gh", "pr", "view", str(pr), "--json", "mergeable"], cwd=ctx.repo, timeout=60)
        val = None
        if r.ok:
            try:
                val = json.loads(r.out).get("mergeable")
            except json.JSONDecodeError:
                pass
        if val in ("MERGEABLE", "CONFLICTING"):
            return val
        if attempt < 3:
            clock.sleep(5)  # GitHub computes mergeable lazily right after a sibling merge
    return val


def nudge(ctx, st, merged_keys):
    reason = f"{', '.join(merged_keys)} merged" if merged_keys else "base moved"
    checked = conflicts = 0
    for ln in st.get("lanes", []):
        key = ln.get("current")
        m = S.mission(st, key) if key else None
        if not m or m.get("status") not in S.IN_FLIGHT:
            continue
        pr = heartbeat.pr_number(ctx, key)
        if not pr:
            continue
        checked += 1
        val = mergeable(ctx, pr)
        if val == "CONFLICTING":
            conflicts += 1
            evdir = ctx.p("events", ln["id"])
            if any(evdir.glob("rebase-*.json")):
                emit("NUDGE", f"{ln['id']} {key} pr={pr} conflicting (rebase event already queued)")
                continue
            path = evdir / f"rebase-{clock.stamp()}.json"
            ctx.act(f"write events/{ln['id']}/{path.name}", dump_json, path, {"type": "rebase", "reason": reason})
            emit("NUDGE", f"{ln['id']} {key} pr={pr} conflicting → rebase event written")
        elif val != "MERGEABLE":
            emit("WARN", f"{ln['id']} {key} pr={pr} mergeable={val or 'error'} after retries; re-check later: mm nudge")
    if checked == 0:
        emit("NUDGE", "no in-flight PRs")
    elif conflicts == 0:
        emit("NUDGE", f"checked {checked} PRs, no conflicts")


def cmd_nudge(ctx, args):
    ctx.require_manager("nudge")
    nudge(ctx, S.load(ctx), [args.merged] if args.merged else [])
    return 0


# ---------- scrub ----------

def _dot_key(name):
    return name.split(".")[0]


def _log_key(name):
    return name.split("-test-")[0]


def archive_files(ctx, live_keys, live_lanes):
    moved = deleted = 0
    for src, dst, keyfn in (("reports/ingested", "reports", _dot_key), ("status", "status", _dot_key),
                            ("prompts", "prompts", _dot_key)):
        d = ctx.p(*src.split("/"))
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            if f.is_file() and not f.name.startswith(".") and keyfn(f.name) not in live_keys:
                ctx.act(f"move {src}/{f.name} → archived/{dst}/", move, f, ctx.p("archived", dst, f.name))
                moved += 1
    logs = ctx.p("logs")
    if logs.is_dir():
        for f in sorted(logs.iterdir()):
            if f.is_file() and _log_key(f.name) not in live_keys:
                def _unlink_log(p=f):
                    try:
                        p.unlink()
                    except OSError:  # still open (e.g. a running emulator's log): keep it, retry next scrub
                        pass
                ctx.act(f"delete logs/{f.name}", _unlink_log)
                deleted += 1
    events = ctx.p("events")
    if events.is_dir():
        for d in sorted(events.iterdir()):
            if d.is_dir() and d.name not in live_lanes:
                moved += ctx.act(f"move events/{d.name} → archived/events/", move_tree, d,
                                 ctx.p("archived", "events", d.name)) or 0
    return moved, deleted


def scrub(ctx, st):
    gone = []
    for m in list(st.get("missions", [])):
        if m.get("status") == "merged":
            S.add_done(st, m["id"])
            ln = S.lane_of(st, m["id"])
            if ln and not any((d.get("key") if isinstance(d, dict) else d) == m["id"] for d in ln.get("missionsDone", [])):
                ln.setdefault("missionsDone", []).append(
                    {"key": m["id"], "pr": (m.get("pr") or {}).get("number") if isinstance(m.get("pr"), dict) else None,
                     "summary": m.get("summary"), "areas": m.get("areas", [])})
            gone.append(m)
        elif m.get("status") == "abandoned":
            gone.append(m)
    for m in gone:
        S.remove_mission(st, m["id"])
    wts = worktree_paths(ctx)
    lanes_gone = []
    for ln in list(st.get("lanes", [])):
        if ln.get("queue") or ln.get("current"):
            continue
        wt = ln.get("worktree")
        if wt and (wts is None or Path(wt).resolve() in wts):
            if ln.get("cleanup") == "remove-failed" and remove_worktree(ctx, ln):
                retire_session(ctx, ln, "lane-done")
            else:
                emit("WARN", f"{ln['id']} done but worktree still present ({wt}); kept")
                continue
        lanes_gone.append(ln)
        S.remove_lane(st, ln["id"])
    S.archive(ctx, gone, lanes_gone)
    dropped = []
    for k in ("resumeNotes", "pendingQueue"):
        for holder in (st, st.get("config", {})):
            if holder.pop(k, None) is not None:
                dropped.append(k)
    live_keys = {m["id"] for m in st.get("missions", [])}
    moved, deleted = archive_files(ctx, live_keys, {l["id"] for l in st.get("lanes", [])})
    msg = f"scrubbed {len(gone)} missions, {len(lanes_gone)} lanes"
    if gone or lanes_gone:
        msg += f" → archived/archive-{clock.today()}.json"
    if moved or deleted:
        msg += f"; files: {moved} archived, {deleted} logs deleted"
    if dropped:
        msg += f"; dropped {','.join(sorted(set(dropped)))}"
    emit("OK", msg)


def cmd_scrub(ctx, args):
    ctx.require_manager("scrub")
    with state_lock(ctx):
        st = S.load(ctx)
        scrub(ctx, st)
        S.save(ctx, st)
    return 0


# ---------- drain ----------

def drain_blocking(st):
    return [m for m in st.get("missions", []) if m.get("status") in S.DRAIN_BLOCKING]


def emit_active(ctx, blocking):
    parts = []
    for m in blocking:
        hb = heartbeat.read(ctx, m["id"])
        parts.append(f"{m['id']} {hb.phase if hb and m['status'] == 'running' else m['status']}")
    emit("ACTIVE", f"{len(blocking)}: {', '.join(parts)}")


def handoff(st, dirty):
    attention = []
    done = S.done_keys(st)
    for m in st.get("missions", []):
        s = m.get("status")
        missing = [b for b in m.get("blockedBy", []) if b not in done]
        # A blocker that is gone, failed or abandoned never unblocks by itself.
        dead = [b for b in missing if (S.mission(st, b) or {}).get("status") in (None, "failed", "abandoned")]
        if s == "failed":
            attention.append(f"- {m['id']}: failed: {short(m.get('lastError'), 200)}")
        elif s == "blocked" or (s == "pending" and dead):
            attention.append(f"- {m['id']}: blocked by {', '.join(dead or missing) or '?'}")
        elif s == "waiting_limit":
            attention.append(f"- {m['id']}: usage limit, resumes {m.get('resumeAt') or m.get('resumeHint') or '?'}")
        elif s == "partial_retry":
            attention.append(f"- {m['id']}: stopped early ({short(m.get('lastError'), 160)}); mm resume {m['id']} --kind retry")
        elif s == "orphaned":
            attention.append(f"- {m['id']}: orphaned session; inspect worktree + PR")
        elif s == S.AWAITING_TESTS:
            attention.append(f"- {m['id']}: awaiting tests (PR #{(m.get('pr') or {}).get('number') or '?'}, never "
                             f"merged untested); tests back → mm resume {m['id']} --kind decision --answer \"…\"")
    for lid, lines in dirty:
        attention.append(f"- {lid}: worktree not removed: {short(' | '.join(lines[:4]), 160)}")
    out = ["Drained. State scrubbed, `draining` reset.", "", "Needs attention:"]
    out += attention or ["- none"]
    queued = []
    for ln in st.get("lanes", []):
        keys = [k for k in ln.get("queue", []) if (S.mission(st, k) or {}).get("status") == "pending"]
        if keys:
            queued.append(f"- {ln['id']}: {', '.join(keys)}")
    out += ["", "Queued:"] + (queued or ["- none"])
    return "\n".join(out)


def drain_finish(ctx):
    with state_lock(ctx):
        st = S.load(ctx)
        blocking = drain_blocking(st)
        if blocking:
            emit_active(ctx, blocking)
            return 1
        dirty = []
        for ln in st.get("lanes", []):
            cur = S.mission(st, ln.get("current")) if ln.get("current") else None
            if cur and cur.get("status") == "waiting_limit":
                continue  # parked: keeps session + worktree for the resume
            wt = ln.get("worktree")
            if not remove_worktree(ctx, ln):
                dirty.append((ln["id"], dirty_lines(ctx, wt) or [ln.get("cleanup", "remove failed")]))
                continue
            retire_session(ctx, ln, "drain")
            evdir = ctx.p("events", ln["id"])
            for f in list(evdir.glob("*.json")) + list(evdir.glob("*.tmp")) + list((evdir / "done").glob("*")):
                if f.is_file():
                    ctx.act(f"delete events/{ln['id']}/{f.name}", f.unlink)
        scrub(ctx, st)
        st["config"]["draining"] = False
        S.save(ctx, st)
    emit("HANDOFF", "paste below as-is")
    print(handoff(st, dirty), flush=True)
    return 0


def cmd_drain(ctx, args):
    ctx.require_manager("drain")
    if args.action in ("on", "off"):
        with state_lock(ctx):
            st = S.load(ctx)
            st["config"]["draining"] = args.action == "on"
            S.save(ctx, st)
        emit("OK", "drain on: no new dispatches" if args.action == "on" else "drain off")
        return 0
    if args.action == "status":
        blocking = drain_blocking(S.load(ctx))
        if blocking:
            emit_active(ctx, blocking)
        else:
            emit("DRAINED", "→ mm drain finish")
        return 0
    return drain_finish(ctx)


# ---------- record (dispatch / resume bookkeeping) ----------

RETIRE_REASONS = ("unconnected", "model", "context", "failed")


def record_dispatch(ctx, st, key, session=None, uuid=None, model=None, branch=None, worktree=None,
                    retired=None, force=False):
    """Mark KEY running in its lane with the given session. Shared with `mm dispatch` (phase 2)."""
    m = S.mission(st, key)
    if m is None:
        raise UsageError(f"no mission {key}")
    ln = S.lane_of(st, key)
    if ln is None:
        raise UsageError(f"{key}: lane {m.get('lane')} not in state")
    cfg = st["config"]
    if not force:
        if cfg.get("draining"):
            raise UsageError("draining: no new dispatches (mm drain off first)")
        nstate, nkey, detail = schedule.lane_next(st, ln)
        if (nstate, nkey) != ("ready", key):
            raise UsageError(f"{ln['id']} not ready for {key}: {nstate} {nkey or ''} {detail}".strip())
        if S.slots_used(st) >= cfg.get("maxSessions", 3):
            raise UsageError(f"slots full ({S.slots_used(st)}/{cfg.get('maxSessions', 3)})")
    if model and model not in S.MODELS:
        raise UsageError(f"model must be one of {sorted(S.MODELS)}")
    old = ln.get("session") or {}
    if session and old.get("short") and old["short"] != session:
        if retired not in RETIRE_REASONS:
            raise UsageError(f"lane has session {old['short']}: pass --retired {'|'.join(RETIRE_REASONS)}")
        ln.setdefault("sessionsUsed", []).append({**old, "retiredReason": retired})
        ln["session"] = dict(NO_SESSION)
    if session:
        cur = ln.get("session") or {}
        same = cur.get("short") == session
        ln["session"] = {"short": session, "uuid": uuid or (cur.get("uuid") if same else None),
                         "model": model or (cur.get("model") if same else None) or m.get("model"),
                         "missions": (cur.get("missions", []) if same else []) + [key]}
    elif not (ln.get("session") or {}).get("short"):
        raise UsageError("lane has no session: pass --session/--uuid/--model")
    else:
        ln["session"].setdefault("missions", []).append(key)
    if ln["session"].get("model") and ln["session"]["model"] != m.get("model"):
        emit("WARN", f"session model {ln['session']['model']} ≠ mission model {m.get('model')} (reuse rule 2)")
    m["status"] = "running"
    m["attempts"] = m.get("attempts", 0) + 1
    m["dispatchedAt"] = clock.iso()
    if branch:
        m["branch"] = branch
    ln["current"] = key
    if worktree:
        ln["worktree"] = fwd(worktree)
    ln["hold"] = None
    return m, ln


def record_resume(st, key):
    m = S.mission(st, key)
    if m is None:
        raise UsageError(f"no mission {key}")
    was = m.get("status")
    if was not in ("waiting_user", "waiting_limit", "partial_retry", "failed", "orphaned", S.AWAITING_TESTS):
        raise UsageError(f"{key} is {was}; --resumed needs waiting_user | waiting_limit | partial_retry | failed | "
                         "orphaned | awaiting_tests")
    if was == "failed":
        m["attempts"] = m.get("attempts", 0) + 1
        for d in S.dependents(st, key):
            dm = S.mission(st, d)
            if dm and dm.get("status") == "blocked":
                dm["status"] = "pending"
    m["status"] = "running"
    m["resumedAt"] = clock.iso()
    for k in ("question", "resumeAt", "resumeHint"):
        m.pop(k, None)
    return was


def cmd_record(ctx, args):
    ctx.require_manager("record")
    with state_lock(ctx):
        st = S.load(ctx)
        if args.resumed:
            was = record_resume(st, args.key)
            S.save(ctx, st)
            emit("OK", f"{args.key}: {was} → running")
            return 0
        m, ln = record_dispatch(ctx, st, args.key, args.session, args.uuid, args.model, args.branch,
                                args.worktree, args.retired, args.force)
        S.save(ctx, st)
    emit("OK", f"{args.key} running in {ln['id']} session={ln['session']['short']} "
               f"model={ln['session']['model']} attempt={m['attempts']}")
    return 0


# ---------- set / config ----------

def _list(v):
    return [x.strip() for x in v.split(",") if x.strip()]


def _model(v):
    if v not in S.MODELS:
        raise UsageError(f"model must be one of {sorted(S.MODELS)}")
    return v


def _status(v):
    if v not in ("pending", "blocked", "abandoned"):
        raise UsageError("status may only be set to pending | blocked | abandoned")
    return v


def _iso(v):
    dt = clock.parse_iso(v)
    if not dt:
        raise UsageError(f"not an ISO time: {v}")
    return clock.iso(dt)


SET_FIELDS = {"title": str, "goal": str, "summary": str, "branch": str, "base": lambda v: v or None,
              "model": _model, "areas": _list, "blockedBy": _list, "links": _list,
              "status": _status, "resumeAt": _iso,
              "frontend": S.parse_bool}  # true|false = override; auto = derive from areas (S.is_frontend)


def cmd_set(ctx, args):
    ctx.require_manager("set")
    with state_lock(ctx):
        st = S.load(ctx)
        m = S.mission(st, args.key)
        if m is None:
            raise UsageError(f"no mission {args.key}")
        changed = []
        for pair in args.pairs:
            field, sep, value = pair.partition("=")
            if not sep or field not in SET_FIELDS:
                raise UsageError(f"bad pair {pair!r}; fields: {', '.join(SET_FIELDS)}")
            m[field] = SET_FIELDS[field](value)
            changed.append(field)
        if m.get("status") == "abandoned":
            deps = S.dependents(st, args.key)
            if args.unblock_dependents:
                S.add_done(st, args.key)
            S.archive(ctx, missions=[m])
            S.remove_mission(st, args.key)
            if deps and not args.unblock_dependents:
                emit("WARN", f"still blocked by {args.key}: {','.join(deps)} → mm set <KEY> blockedBy=... "
                             f"(or re-run with --unblock-dependents)")
        freed = refresh_blocked(st)
        S.save(ctx, st)
    emit("OK", f"{args.key}: set {', '.join(changed)}" + (" → archived" if m.get("status") == "abandoned" else ""))
    if freed:
        sub(f"unblocked: {','.join(freed)}")
    return 0


# ---------- move ----------

MOVABLE = ("pending", "blocked")
_LANE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def order_errors(st, ln):
    """Blockers of each queued mission that are neither done nor earlier in this lane."""
    done, seen, errs = S.done_keys(st), set(), []
    for key in ln.get("queue", []):
        m = S.mission(st, key) or {}
        bad = [b for b in m.get("blockedBy", []) if b not in done and b not in seen]
        if bad:
            errs.append(f"{key}: blocker {','.join(bad)} not earlier in {ln['id']}")
        seen.add(key)
    return errs


def cmd_move(ctx, args):
    ctx.require_manager("move")
    if not _LANE_ID.match(args.lane):
        raise UsageError(f"bad lane id {args.lane!r} (letters, digits, - and _)")
    keys = list(dict.fromkeys(args.keys))
    if args.after in keys:
        raise UsageError("--after must name a mission that stays put")
    closed = ""
    with state_lock(ctx):
        st = S.load(ctx)
        for key in keys:
            m = S.mission(st, key)
            if m is None:
                raise UsageError(f"no mission {key}")
            if m.get("status") not in MOVABLE:
                raise UsageError(f"{key} is {m.get('status')}; only {' | '.join(MOVABLE)} missions move")
        dest = S.lane(st, args.lane)
        if dest is None and not args.new:
            raise UsageError(f"no lane {args.lane}; pass --new to create it")
        if dest is not None and args.new:
            raise UsageError(f"lane {args.lane} exists; drop --new")
        sources = []
        for key in keys:
            src = S.lane_of(st, key)
            if src is not None:
                src["queue"] = [k for k in src.get("queue", []) if k != key]
                if src is not dest and src not in sources:
                    sources.append(src)
        if dest is None:
            dest = new_lane(ctx, args.lane, [])
            st.setdefault("lanes", []).append(dest)
        q = dest["queue"]
        # Never ahead of the lane's in-flight mission.
        floor = q.index(dest["current"]) + 1 if dest.get("current") in q else 0
        if args.after:
            if args.after not in q:
                raise UsageError(f"--after {args.after} not queued in {args.lane}")
            pos = q.index(args.after) + 1
        else:
            pos = 0 if args.first else len(q)
        pos = max(pos, floor)
        dest["queue"] = q[:pos] + keys + q[pos:]
        for key in keys:
            S.mission(st, key)["lane"] = args.lane
        errs = [e for ln in [dest] + sources for e in order_errors(st, ln)]
        if errs:
            raise UsageError("move breaks blocker order (move them together, or --after): " + "; ".join(errs))
        if args.new:
            ctx.act(f"create events/{args.lane}", ensure_dirs, ctx, [args.lane])
        for src in sources:
            if not src.get("queue") and not src.get("current"):
                closed += close_lane(ctx, st, src)
        S.save(ctx, st)
    emit("OK", f"moved {','.join(keys)} → {args.lane} (queue: {','.join(dest['queue'])}){closed}")
    return 0


def _parse_value(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _lanes_ok(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def cmd_config(ctx, args):
    ctx.require_manager("config")
    if not args.pairs and not args.unset:
        raise UsageError("give key=value pairs and/or --unset key")
    with state_lock(ctx):
        st = S.load(ctx)
        cfg = st.setdefault("config", {})
        keys = []
        for pair in args.pairs:
            dotted, sep, raw = pair.partition("=")
            if not sep:
                raise UsageError(f"bad pair {pair!r}")
            *parents, leaf = dotted.split(".")
            node = cfg
            for p in parents:
                node = node.setdefault(p, {})
                if not isinstance(node, dict):
                    raise UsageError(f"{dotted}: {p} is not an object")
            value = _parse_value(raw)
            old = node.get(leaf)
            if old is not None and value is not None and type(old) is not type(value) and not (
                    isinstance(old, (int, float)) and isinstance(value, (int, float)) and not isinstance(value, bool)):
                if isinstance(old, str):
                    value = raw
                else:
                    raise UsageError(f"{dotted}: expected {type(old).__name__}, got {raw!r}")
            if dotted == "delivery" and value not in ("pr", "push"):
                raise UsageError("delivery must be pr | push")
            if dotted == "workerModelDefault":
                _model(value)
            if dotted == "maxSessions" and not _lanes_ok(value):
                raise UsageError("maxSessions must be a whole number >= 1 (use mm drain to stop dispatch)")
            if dotted == "maxTests" and value is not None and not _lanes_ok(value):
                raise UsageError("maxTests must be a whole number >= 1, or null for unlimited")
            node[leaf] = value
            keys.append(dotted)
        for dotted in args.unset or []:
            *parents, leaf = dotted.split(".")
            node = cfg
            for p in parents:
                node = node.get(p, {}) if isinstance(node, dict) else {}
            if isinstance(node, dict) and node.pop(leaf, None) is not None:
                keys.append(f"-{dotted}")
        S.save(ctx, st)
        used = S.slots_used(st)
    emit("OK", f"config: {', '.join(keys) or 'no change'}")
    if "maxSessions" in keys and used > cfg["maxSessions"]:
        emit("WARN", f"{used} lanes in flight > maxSessions={cfg['maxSessions']}; "
                     "they finish, no new dispatch until under")
    return 0


# ---------- migrate ----------

_MOJIBAKE = re.compile("[ÃÂâð×][\u0080-ÿŒ-Ÿˆ-™]")


def fix_mojibake(value):
    """Undo UTF-8 text that was decoded as cp1252 (e.g. 'ðŸ¤– Claude:' → '🤖 Claude:')."""
    if isinstance(value, dict):
        return {k: fix_mojibake(v) for k, v in value.items()}
    if isinstance(value, list):
        return [fix_mojibake(v) for v in value]
    if isinstance(value, str) and _MOJIBAKE.search(value):
        try:
            return value.encode("cp1252").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return value
    return value


def cmd_migrate(ctx, args):
    ctx.require_manager("migrate")
    notes = []
    with state_lock(ctx):
        st = S.load(ctx, any_schema=True)
        old_cfg = st.get("config", {})
        ctx.act("create .missions dirs", ensure_dirs, ctx, [l.get("id") for l in st.get("lanes", [])])

        n_arch = 0
        legacy_merged = []
        for f in sorted(ctx.missions.glob("archive-*.json")):
            data = load_json(f)
            legacy_merged += [m.get("id") for m in data.get("missions", []) if m.get("status") == "merged"]
            S.archive(ctx, data.get("missions", []), data.get("lanes", []), date=f.stem[len("archive-"):])
            ctx.act(f"delete {f.name} (merged into archived/)", f.unlink)
            n_arch += 1
        n_rep = ctx.act("move archive/ → archived/reports/", move_tree, ctx.p("archive"), ctx.p("archived", "reports")) or 0
        for sub_dir, status in (("partial", "partial"), ("decisions", "needs_decision")):
            d = ctx.p("reports", sub_dir)
            if not d.is_dir():
                continue
            for f in sorted(d.glob("*.md")):
                key, _, rest = f.stem.partition(".")
                n = re.sub(r"\D", "", rest) or "1"
                ctx.act(f"move reports/{sub_dir}/{f.name} → reports/ingested/", move, f,
                        ctx.p("reports", "ingested", f"{key}.{n}.{status}.md"))
                n_rep += 1
            if not ctx.dry:
                with contextlib.suppress(OSError):
                    d.rmdir()

        defaults = S.defaults()
        cfg = fix_mojibake(S.deep_merge(defaults, old_cfg))
        if cfg != S.deep_merge(defaults, old_cfg):
            notes.append("fixed mojibake text in config")
        st["config"] = cfg

        done = list(st.get("doneKeys", []))
        def add(k):
            if k and k not in done:
                done.append(k)
        for m in st.get("missions", []):
            if m.get("status") == "merged":
                add(m["id"])
        for k in legacy_merged:
            add(k)
        for ln in st.get("lanes", []):
            for d in ln.get("missionsDone", []):
                add(d.get("key") if isinstance(d, dict) else d)
        archive_dir = ctx.p("archived")
        for f in sorted(archive_dir.glob("archive-*.json")) if archive_dir.is_dir() else []:
            for m in load_json(f).get("missions", []):
                if m.get("status") == "merged":
                    add(m.get("id"))
        st["doneKeys"] = done

        lane_ids = {l.get("id") for l in st.get("lanes", [])}
        for ln in st.get("lanes", []):
            ln.setdefault("hold", None)
            ln.setdefault("missionsDone", [])
            ln.setdefault("sessionsUsed", [])
            ln.setdefault("session", dict(NO_SESSION))
        orphans = {}
        for m in st.get("missions", []):
            if m.get("lane") and m["lane"] not in lane_ids:
                orphans.setdefault(m["lane"], []).append(m["id"])
            if m.get("status") not in S.STATUSES:
                notes.append(f"{m['id']} has unknown status {m.get('status')!r}")
        for lid, keys in orphans.items():
            st.setdefault("lanes", []).append(new_lane(ctx, lid, keys))
            if not ctx.dry:
                ctx.p("events", lid, "done").mkdir(parents=True, exist_ok=True)
            notes.append(f"recreated lane {lid} for {','.join(keys)}")
        freed = refresh_blocked(st)
        if freed:
            notes.append(f"unblocked {','.join(freed)}")
        was = st.get("schemaVersion", 1)
        st = {"schemaVersion": S.SCHEMA, **{k: v for k, v in st.items() if k != "schemaVersion"}}
        S.save(ctx, st)
    emit("OK", f"schema {was}→{S.SCHEMA}; {n_arch} archive files merged, {n_rep} reports moved, "
               f"doneKeys={len(done)}")
    for n in notes:
        sub(n)
    return 0
