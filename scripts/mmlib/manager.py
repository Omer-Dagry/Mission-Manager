"""Manager commands: config-init/check, manager, init, add, status, sync, ingest, done, record, scrub, drain, set,
move, config, migrate."""
import contextlib
import json
import re
import shutil
import tempfile
from pathlib import Path

from . import clock, emulator, heartbeat, limits, reports, run, schedule, t3, threads, watch
from . import config as C
from . import state as S
from .fsio import FileLock, dump_json, load_json, move, read_text, write_atomic
from .out import MMError, UsageError, emit, short, sub

RUN_DIRS = ["reports", "reports/ingested", "status", "locks", "prompts", "logs", "archived", "hooks"]
NO_WORKER = {"threadId": None, "tier": None, "mission": None}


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


def ensure_dirs(ctx):
    for d in RUN_DIRS:
        ctx.p(*d.split("/")).mkdir(parents=True, exist_ok=True)


def new_lane(lid, queue):
    return {"id": lid, "queue": list(queue), "current": None, "worktree": None,
            "worker": dict(NO_WORKER), "workersUsed": [], "missionsDone": [], "hold": None}


def pending_reports(ctx, settle=0):
    """[(key, path)] for reports/*.md not yet ingested, oldest first."""
    d = ctx.p("reports")
    if not d.is_dir():
        return []
    now = clock.now().timestamp()
    files = [f for f in d.glob("*.md") if f.is_file() and not f.name.startswith(".")]
    files = [f for f in files if now - f.stat().st_mtime >= settle]
    return [(f.stem, f) for f in sorted(files, key=lambda f: f.stat().st_mtime)]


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
    """Opt-in (config.removeBindMountContainers): containers bind-mounting dirs under the worktree pin it on Windows."""
    if not C.load(ctx).get("removeBindMountContainers"):
        return
    for name, src in mounting_containers(wt):
        ctx.act(f"docker rm -f {name}", run.run, ["docker", "rm", "-f", name], timeout=120)
        emit("WARN", f"{ln['id']}: removed container {name} (bind-mounted {short(src, 80)}); volumes kept, "
                     "next `docker compose up` recreates it")


def sweep_leftovers(ctx, ln, wt):
    """git dropped the worktree but the directory survived (a process, e.g. the worker's thread, still holds it open).
    True when git no longer lists it, it is the lane's own directory and holds no files: the worktree is gone, and
    the empty folder is removed now if the OS allows (dispatch reuses an empty one)."""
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
    if not ctx.dry and path.exists():
        emit("WARN", f"{ln['id']}: empty folder {wt} is still held open by a process; left in place")
    return True


def lane_project(iso, lane_id):
    """testIsolation.project with {lane} filled: L1 -> e.g. app-test-l1."""
    return iso["project"].replace("{lane}", re.sub(r"[^a-z0-9_-]", "-", (lane_id or "L0").lower()))


def compose_down(ctx, project):
    """Tear a lane's own test stack down, volumes included (`down -v`): the test stack is disposable and a killed
    run or a finished lane would otherwise leave its volumes behind. Best effort."""
    r = ctx.act(f"docker compose -p {project} down -v", run.run,
                ["docker", "compose", "-p", project, "down", "-v", "--remove-orphans"], timeout=300)
    if r is not None and not r.ok and r.code != 127:  # 127 = no docker here
        emit("WARN", f"test stack {project} not torn down: {short(r.err, 160)} → docker compose -p {project} down -v")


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
    iso = C.load(ctx).get("testIsolation")
    if iso:
        compose_down(ctx, lane_project(iso, ln["id"]))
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


def clean_dirs(ctx, ln):
    """Delete config.cleanDirs (build output) in a lane worktree that is kept after a merge or park. Only folders
    git ignores and tracks nothing in. Best effort, never blocks ingest. Returns a line suffix."""
    wt = (ln or {}).get("worktree")
    if not wt or not Path(wt).exists():
        return ""
    removed = []
    for rel in C.load(ctx).get("cleanDirs") or []:
        path = Path(wt) / rel
        if not path.is_dir():
            continue
        tracked = git(ctx, "-C", wt, "ls-files", "--", rel)
        if (path.is_symlink() or Path(wt).resolve() not in path.resolve().parents
                or not git(ctx, "-C", wt, "check-ignore", "-q", "--", rel + "/").ok
                or not tracked.ok or tracked.out.strip()):
            emit("WARN", f"{ln['id']}: cleanDirs {rel} kept (not an ignored, untracked folder inside the worktree)")
            continue
        ctx.act(f"delete {fwd(path)}", shutil.rmtree, path, ignore_errors=True)
        if not ctx.dry and path.exists():
            emit("WARN", f"{ln['id']}: could not fully delete {fwd(path)}")
            continue
        removed.append(rel)
    return f"; cleaned {','.join(removed)}" if removed else ""


def remove_reviewer_worktrees(ctx, keys):
    """Remove the worktrees and branches t3code made for the reviewers of finished missions, found by the branch
    name mm asked for. Never forced: uncommitted files or commits found on no remote keep both. Returns how many
    went."""
    if not keys:
        return 0
    listed = git(ctx, "worktree", "list", "--porcelain")
    if not listed.ok:
        return 0
    ours = re.compile(r"mm/review-(?:%s)-\d+-\d{8}t\d{6}z" % "|".join(re.escape(k.lower()) for k in keys))
    removed, path = 0, None
    for line in listed.out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
            continue
        branch = line.removeprefix("branch refs/heads/")
        if branch == line or not path or not ours.fullmatch(branch):
            continue
        if Path(path).exists():
            dirty = dirty_lines(ctx, fwd(path))
            if dirty is None or dirty:
                emit("TODO", f"ask user: reviewer worktree {path} has uncommitted files, kept: "
                             f"{short(' | '.join((dirty or ['status unreadable'])[:6]), 200)}")
                continue
        unsaved = git(ctx, "log", "--oneline", branch, "--not", "--remotes")
        if not unsaved.ok or unsaved.out.strip():
            emit("TODO", f"ask user: reviewer branch {branch} has commits on no remote, kept with {path}")
            continue
        r = ctx.act(f"git worktree remove {path}", git, ctx, "worktree", "remove", path)
        if r is not None and not r.ok and not sweep_leftovers(ctx, {"id": Path(path).name}, path):
            emit("WARN", f"reviewer worktree {path} not removed (mm scrub retries): {short(r.err, 160)}")
            continue
        r = ctx.act(f"git branch -D {branch}", git, ctx, "branch", "-D", branch)  # nothing on it is only local
        if r is not None and not r.ok:
            emit("WARN", f"reviewer branch {branch} not deleted: {short(r.err, 160)}")
        removed += 1
    return removed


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

def merge_config(ctx, plan):
    """config.json with the plan's config block (per-run choices: base, delivery, limits) laid over it."""
    return S.deep_merge(C.load(ctx), plan.get("config", {}))


def build_state(ctx, plan, cfg):
    errs = C.validate(cfg, ctx.repo)
    if errs:
        raise UsageError(".missions/config.json invalid:\n  " + "\n  ".join(errs))
    done = list(plan.get("doneKeys", []))
    missions = parse_missions(plan, cfg, errs)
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
    return {"schemaVersion": S.SCHEMA, "source": plan.get("source", {}), "config": {**cfg, "draining": False},
            "doneKeys": done, "missions": missions,
            "lanes": [new_lane(lid, q) for lid, q in queues.items()]}


def parse_missions(plan, cfg, errs):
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
             "base": raw.get("base"), "tier": raw.get("tier") or cfg["models"]["default"],
             "lane": raw.get("lane"), "status": "pending", "branch": None, "attempts": 0,
             "summary": None, "pr": None}
        if raw.get("emulator") is not None:  # explicit override; absent = derived (S.needs_emulator)
            try:
                m["emulator"] = S.parse_bool(raw["emulator"])
            except UsageError as e:
                errs.append(f"{key}: emulator {e}")
        if m["tier"] not in cfg["models"]["tiers"]:
            errs.append(f"{key}: tier {m['tier']!r} not in models.tiers ({', '.join(cfg['models']['tiers'])})")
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
    plan = load_json(args.plan)
    if not (plan.get("config") or {}).get("providers"):
        raise UsageError("plan config.providers missing: ask the user which of t3code's available providers this run "
                         "may use (orchestrator_capabilities), then put the answer in the plan's config block")
    cfg = merge_config(ctx, plan)
    st = build_state(ctx, plan, cfg)
    base = cfg["baseBranch"]
    r = git(ctx, "ls-remote", "--heads", "origin", base)
    if not r.ok:
        raise MMError(f"git ls-remote failed: {short(r.err, 160)}")
    if not r.out.strip():
        raise MMError(f"base branch {base} not on origin; ask user to push it first")
    ctx.act("create .missions dirs", ensure_dirs, ctx)
    ctx.act("add .missions/ to .git/info/exclude", add_exclude, ctx)
    with state_lock(ctx):
        if plan.get("config"):
            ctx.act("save config.json (plan choices applied)", C.save, ctx, cfg)
        S.save(ctx, st)
    emit("OK", f"state written: {len(st['lanes'])} lanes, {len(st['missions'])} missions, "
               f"base={base}, delivery={cfg['delivery']}")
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
        C.require_valid(cfg, ctx.repo)
        missions = parse_missions(plan, cfg, errs)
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
                st.setdefault("lanes", []).append(new_lane(lid, q))
                added.append(f"{lid}(new)")
            else:
                ln["queue"] = list(ln.get("queue", [])) + q
                added.append(lid)
        ctx.act("create .missions dirs", ensure_dirs, ctx)
        S.save(ctx, st)
    emit("OK", f"added {len(missions)} missions to lanes {','.join(added)} → mm next")
    return 0


# ---------- status ----------

def review_state(ctx, key):
    """status/<KEY>.review.json (written by worker review commands), or {}."""
    path = ctx.p("status", f"{key}.review.json")
    try:
        return load_json(path) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def status_busy(ctx, ln, m, pending):
    key, status, lid = m["id"], m.get("status"), ln["id"]
    hb = heartbeat.read(ctx, key)
    worker = ln.get("worker") or {}
    age = hb.age if hb and hb.time else clock.age_min(clock.parse_iso(m.get("dispatchedAt")))
    pr = heartbeat.pr_number(ctx, key)
    parts = [key, status] + ([hb.phase] if hb else [])
    parts += [f"pr={pr}"] if pr else []
    parts.append(f"hb={round(age)}m" if age is not None else "hb=none")
    if worker.get("mission") == key:
        parts.append(f"thread={worker.get('threadId') or 'unrecorded'}")
    review = review_state(ctx, key)
    if review.get("awaiting") and review.get("reviewer"):
        parts.append(f"reviewer={review['reviewer'].get('thread') or 'unrecorded'}")
    line = " ".join(parts)
    if status == "waiting_user":
        emit(lid, f"{line} ASK: {short(m.get('question'), 300)} → mm resume {key} --kind decision --answer \"…\"")
    elif status == "waiting_limit":
        at = clock.parse_iso(m.get("resumeAt"))
        due = at is not None and at <= clock.now()
        when = m.get("resumeAt") or m.get("resumeHint") or "?"
        emit(lid, f"{line} resumeAt={when}" + (f" DUE → mm resume {key} --kind limit" if due else ""))
    elif status == "partial_retry":
        emit(lid, f"{line} PARTIAL (not a usage limit): {short(m.get('lastError'), 200)} → mm resume {key} --kind retry")
    elif status == "orphaned":
        emit(lid, f"{line} ORPHANED → inspect worktree + PR before re-dispatch")
    elif key in pending:
        emit(lid, f"{line} REPORT pending → mm ingest")
    else:
        emit(lid, line)


def cmd_status(ctx, args):
    st = S.load(ctx)
    cfg = st["config"]
    wts = worktree_paths(ctx)
    pending = {k for k, _ in pending_reports(ctx)}
    emit("SLOTS", f"{S.slots_used(st)}/{cfg['maxSessions']} tests<={cfg.get('maxTests') or 'any'} "
                  f"draining={'yes' if cfg.get('draining') else 'no'}"
                  + (" tests=PAUSED (workers deliver to awaiting_tests, never merge)" if S.tests_paused(ctx) else ""))
    lane_ids = set()
    for ln in st.get("lanes", []):
        lid = ln["id"]
        lane_ids.add(lid)
        state_, key, detail = schedule.lane_next(st, ln)
        if state_ == "busy":
            status_busy(ctx, ln, S.mission(st, key), pending)
        elif state_ == "ready":
            emit(lid, f"idle next={key} ready tier={(S.mission(st, key) or {}).get('tier')}")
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
            emit("WARN", f"{m['id']} lane {m.get('lane')} not in lanes")
    awaiting = [m for m in st.get("missions", []) if m.get("status") == S.AWAITING_TESTS]
    if awaiting:
        emit("AWAITING", f"{len(awaiting)} tests deferred: " + " ".join(
            f"{m['id']}#{(m.get('pr') or {}).get('number') or '-'}({m.get('lane')})" for m in awaiting)
            + (" (tests paused)" if S.tests_paused(ctx)
               else " → tests back: mm resume <KEY> --kind decision --answer \"…\" (needs a slot + idle lane)"))
    emit("REPORTS", f"pending={len(pending)}" + (f" {','.join(sorted(pending))} → mm ingest" if pending else ""))
    emulator.warn_duplicates(cfg)  # >1 qemu-system*: WARN only, never kills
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
        ln.setdefault("missionsDone", []).append(
            {"key": key, "pr": num, "summary": m["summary"], "areas": m.get("areas", [])})
    S.archive(ctx, missions=[m])
    S.remove_mission(st, key)
    freed = refresh_blocked(st)
    line = f"{key} merged pr={num or '-'} rounds={rounds} → archived"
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
    if ln and ln.get("queue"):  # an emptied lane loses its whole worktree
        line += clean_dirs(ctx, ln)
    if remove_reviewer_worktrees(ctx, [key]):
        line += "; reviewer worktree removed"
    emit("REPORT", line)
    if freed:
        sub(f"unblocked: {','.join(freed)}")
    if (st["config"].get("jira") or {}).get("doneOnMerge") == "manager":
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
    S.archive(ctx, lanes=[ln])
    S.remove_lane(st, lid)
    return f"; {lid} done → worktree removed, lane archived"


def ingest_failed(ctx, st, m, f):
    key = m["id"]
    m["status"] = "failed"
    m["lastError"] = short(f.get("NOTES") or f.get("TESTS") or "no NOTES", 300)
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
    emit("REPORT", f"{key} needs_decision → ASK: {short(m['question'], 600)}")
    sub(f"after AskUserQuestion: mm resume {key} --kind decision --answer \"…\"")


def park_stopped(ctx, m, text, note):
    """A worker stopped without finishing. Usage-limit evidence in text → waiting_limit, else partial_retry."""
    key = m["id"]
    if not limits.is_usage_limit(text):
        m["status"] = "partial_retry"
        m["lastError"] = short("stopped early (no usage limit): " + (note or "no detail"), 300)
        emit("REPORT", f"{key} stopped early, not a usage limit → partial_retry (keeps slot): {short(note, 200)}")
        emit("TODO", f"mm resume {key} --kind retry")
        return
    at = clock.parse_iso(note)
    hint = limits.reset_hint(text)
    m["status"] = "waiting_limit"
    m["resumeAt"] = clock.iso(at) if at else None
    m["resumeHint"] = hint
    emit("REPORT", f"{key} usage limit → waiting_limit resumeAt={m['resumeAt'] or hint or '?'}; "
                   f"after reset: mm resume {key} --kind limit")
    if at or hint:
        emit("TODO", f"after the reset (mm watch, or mm sync, says DUE once resumeAt passes): "
                     f"mm resume {key} --kind limit (same thread, context kept)")
    else:
        emit("TODO", f"ask user: when does the usage limit for {key}'s worker reset? then mm set {key} resumeAt=<iso>")


def ingest_partial(ctx, st, m, f):
    """partial = usage-limit wait only with evidence in NOTES/TESTS/SUMMARY; anything else → partial_retry."""
    text = "\n".join(str(f.get(k) or "") for k in ("NOTES", "TESTS", "SUMMARY"))
    park_stopped(ctx, m, text, f.get("NOTES") or "")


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
    """awaiting_tests (tests paused by the owner): PR open, review fixed except 'tests not run'. Park it: worker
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
    line = f"{key} awaiting_tests pr={num or '-'} → parked (branch + PR kept, ticket untouched)"
    if ln:
        worker = ln.get("worker") or {}
        if worker.get("threadId"):
            m["worker"] = dict(worker)  # restored by mm resume; the lane's next mission gets a fresh worker
            ln.setdefault("workersUsed", []).append({**worker, "retiredReason": "awaiting_tests"})
        ln["worker"] = dict(NO_WORKER)
        if ln.get("current") == key:
            ln["current"] = None
        ln["hold"] = None
        line += park_worktree(ctx, st, ln, m)
        line += clean_dirs(ctx, ln)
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
                S.save(ctx, st)
            dst = ctx.p("reports", "ingested", f"{key}.{next_ingest_index(ctx, key)}.{fields['STATUS']}.md")
            ctx.act(f"move reports/{path.name} → reports/ingested/{dst.name}", move, path, dst)
    return code


# ---------- scrub ----------

def _dot_key(name):
    return name.split(".")[0]


def _log_key(name):
    return name.split("-test-")[0]


def archive_files(ctx, live_keys):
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
    if remove_reviewer_worktrees(ctx, sorted(S.done_keys(st))):  # retry: one held open or kept earlier
        emit("OK", "removed leftover reviewer worktrees")
    wts = worktree_paths(ctx)
    lanes_gone = []
    for ln in list(st.get("lanes", [])):
        if ln.get("queue") or ln.get("current"):
            continue
        wt = ln.get("worktree")
        if wt and (wts is None or Path(wt).resolve() in wts):
            if not (ln.get("cleanup") == "remove-failed" and remove_worktree(ctx, ln)):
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
    moved, deleted = archive_files(ctx, live_keys)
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
            attention.append(f"- {m['id']}: orphaned worker; inspect worktree + PR")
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
                continue  # parked: keeps worker + worktree for the resume
            wt = ln.get("worktree")
            if not remove_worktree(ctx, ln):
                dirty.append((ln["id"], dirty_lines(ctx, wt) or [ln.get("cleanup", "remove failed")]))
                continue
        scrub(ctx, st)
        st["config"]["draining"] = False
        S.save(ctx, st)
    ctx.act("stop the watcher", watch.stop, ctx)
    emit("TODO", "if this run has an \"mm check-in\" scheduled task, delete it (list_scheduled_tasks, "
                 "delete_scheduled_task)")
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


# ---------- record / done (t3code bookkeeping) ----------

def record_resume(st, key):
    m = S.mission(st, key)
    if m is None:
        raise UsageError(f"no mission {key}")
    was = m.get("status")
    if was not in ("waiting_user", "waiting_limit", "partial_retry", "failed", "orphaned", S.AWAITING_TESTS):
        raise UsageError(f"{key} is {was}; resume needs waiting_user | waiting_limit | partial_retry | failed | "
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
    """Store the thread id t3_thread_launch returned, or that a launch / send failed."""
    ctx.require_manager("record")
    if bool(args.thread) == bool(args.failed):
        raise UsageError("pass exactly one of --thread <threadId> or --failed \"<error>\"")
    with state_lock(ctx):
        st = S.load(ctx)
        m = S.mission(st, args.key)
        ln = S.lane_of(st, args.key)
        if m is None or ln is None:
            raise UsageError(f"no mission {args.key}")
        worker = ln.get("worker") or {}
        if ln.get("current") != args.key or worker.get("mission") != args.key:
            raise UsageError(f"{args.key} has no pending worker in {ln['id']}: dispatch or resume it first")
        if args.failed:
            m["status"] = "partial_retry"
            m["lastError"] = short(f"worker launch or send failed: {args.failed}", 300)
            S.save(ctx, st)
            emit("OK", f"{args.key}: call failed → partial_retry; fix the cause, then mm resume {args.key} --kind retry")
            return 0
        worker["threadId"] = args.thread
        ln["worker"] = worker
        S.save(ctx, st)
    emit("OK", f"{args.key} worker recorded thread={args.thread}")
    return 0


def cmd_manager(ctx, args):
    """Which t3code thread manages this run: workers and the intake reviewer message it when they finish."""
    ctx.require_manager("manager")
    if args.thread:
        ctx.act("record manager thread", threads.set_manager, ctx, args.thread)
    emit("OK", f"manager thread {args.thread or threads.manager_id(ctx)}")
    return 0


STALL_LIMIT = 3


def lane_threads(ctx, ln, key):
    """(worker thread, reviewer thread being waited on) of the lane's current mission."""
    worker = ln.get("worker") or {}
    review = review_state(ctx, key)
    return (worker.get("threadId") if worker.get("mission") == key else None,
            (review.get("reviewer") or {}).get("thread") if review.get("awaiting") else None)


def running_threads(ctx, st, pending):
    """Every thread sync will have to judge."""
    out = []
    for ln in st.get("lanes", []):
        key = ln.get("current")
        m = S.mission(st, key) if key else None
        if m and key not in pending and m.get("status") == "running":
            wid, rid = lane_threads(ctx, ln, key)
            out += [wid, rid] if wid else []
    return [t for t in out if t]


def look_up(ctx, ids):
    """{thread: {status, run}} for every thread the t3 CLI can answer for. One list of the repo's project covers
    them; only a thread outside it (another project) costs a call of its own."""
    if not ids:
        return {}
    try:
        listed = t3.project_threads(Path(ctx.repo).resolve().as_posix())
    except t3.Failed:
        listed = {}
    found = {}
    for thread in ids:
        try:
            info = listed.get(thread) or t3.info(thread)
        except t3.Failed:
            continue
        if info["status"] in threads.ACTIVE + threads.STOPPED:
            found[thread] = info
    return found


def judge(ctx, st, pending, seen, listed):
    """What each running mission needs, as findings {kind, key, text, send, stalled, threads}. `seen` =
    {thread: status}. `listed`: a thread without a status is one to look up (CHECK) rather than one the caller left
    out (MISSING). `send` = (who, thread, message) when a message to that thread is all it takes; `stalled` = its
    threads stopped (counts toward STALL_LIMIT). Changes nothing."""
    def found(kind, key, text, send=None, stalled=False, ids=()):
        return {"kind": kind, "key": key, "text": text, "send": send, "stalled": stalled,
                "threads": [t for t in ids if t]}

    out = []
    for ln in st.get("lanes", []):
        key = ln.get("current")
        m = S.mission(st, key) if key else None
        if not m:
            continue
        if key in pending:
            out.append(found("REPORT", key, f"{key} report pending → mm done {key}"))
            continue
        if m.get("status") == "waiting_limit":
            at = clock.parse_iso(m.get("resumeAt"))
            if at and at <= clock.now():
                out.append(found("DUE", key, f"{key} usage limit reset → mm resume {key} --kind limit"))
            continue
        if m.get("status") != "running":
            continue
        wid, rid = lane_threads(ctx, ln, key)
        if not wid:
            out.append(found("STOPPED", key, f"{key} no worker thread recorded → t3_thread_list titleContains "
                             f"\"mm {ln['id']} {key}\": found → mm record {key} --thread <id>; none → "
                             f"mm record {key} --failed \"launch lost\""))
            continue
        ids = (wid, rid)
        if any(t and t not in seen for t in ids):
            if listed:
                out.append(found("CHECK", key, f"{key} worker={wid}" + (f" reviewer={rid}" if rid else ""), ids=ids))
            else:
                missing = ", ".join(t for t in ids if t and t not in seen)
                out.append(found("MISSING", key, f"{key}: no status given for {missing}"))
        elif seen[wid] in threads.ACTIVE:
            out.append(found("OK", key, f"{key} worker {seen[wid]}"))
        elif rid and seen[rid] in threads.ACTIVE:
            out.append(found("OK", key, f"{key} waiting on its reviewer ({seen[rid]})"))
        elif rid and seen[rid] in ("interrupted", "failed", "cancelled"):
            out.append(found("STOPPED", key, f"{key} reviewer {seen[rid]} → continue the SAME reviewer thread:",
                             (f"{key}-reviewer", rid, "Your review stopped before you finished (usage limit, restart "
                              "or interrupt). Your context is intact: continue from where you stopped and finish the "
                              "protocol, including the final message to the worker thread."), True, ids))
        elif rid:
            out.append(found("STOPPED", key, f"{key} reviewer finished but the worker was not woken:",
                             (key, wid, f"Your reviewer's turn ended. Run: MM review check {key} and continue your "
                              "review loop."), True, ids))
        elif seen[wid] == "failed":
            out.append(found("STOPPED", key, f"{key} worker failed → read its error (t3_thread_read), then "
                             f"mm done {key} --error \"<error text>\"", stalled=True, ids=ids))
        else:
            out.append(found("STOPPED", key, f"{key} worker {seen[wid]} without a report → mm resume {key} --kind "
                             "stuck (same thread, context kept)", stalled=True, ids=ids))
    return out


def count_stall(m, finding):
    """Count one more stop in a row; past STALL_LIMIT the finding becomes a question for the user."""
    m["stalls"] = m.get("stalls", 0) + 1
    if m["stalls"] <= STALL_LIMIT:
        return finding
    key = finding["key"]
    return {**finding, "kind": "ASK", "send": None,
            "text": f"{key} stopped {m['stalls']} times in a row → read its thread (t3_thread_read), tell the user "
                    "why and ask how to continue"}


def cmd_sync(ctx, args):
    """Find work that stopped without telling anyone. No arguments: mm looks the statuses up itself (t3 CLI) and
    continues what it can; threads it cannot look up are listed for the agent. With `threadId=status` pairs (from
    t3_thread_list): judge those. Changes nothing except a per-mission stall counter."""
    ctx.require_manager("sync")
    seen = {}
    for pair in args.pairs:
        thread, sep, status = pair.rpartition("=")
        if not sep or status not in threads.ACTIVE + threads.STOPPED:
            raise UsageError(f"bad pair {pair!r}: threadId=status, status one of "
                             f"{', '.join(threads.ACTIVE + threads.STOPPED)}")
        seen[thread] = status
    pending = {k for k, _ in pending_reports(ctx)}
    if not args.pairs:  # before the lock: each lookup is a CLI call
        found = look_up(ctx, running_threads(ctx, S.load(ctx), pending))
        seen = {thread: info["status"] for thread, info in found.items()}
    wanted = []
    sends = []  # delivered after the lock is released
    with state_lock(ctx):
        st = S.load(ctx)
        for finding in judge(ctx, st, pending, seen, listed=not args.pairs):
            m = S.mission(st, finding["key"])
            if finding["stalled"]:
                finding = count_stall(m, finding)
            elif finding["kind"] == "OK":
                m.pop("stalls", None)
            elif finding["kind"] == "CHECK":
                wanted += finding["threads"]
            emit(finding["kind"], finding["text"])
            if finding["send"]:
                sends.append(finding["send"])
        S.save(ctx, st)
    for who, thread, text in sends:
        threads.deliver(ctx, who, thread, text)
    if wanted:
        emit("TODO", "look up each listed thread's status (t3_thread_list, or t3_thread_read), then: mm sync "
                     + " ".join(f"{t}=<status>" for t in wanted))
    watch.ensure(ctx)
    return 0


def cmd_done(ctx, args):
    """A worker reported (it messaged the manager), or its thread stopped with an error. Apply its report; with
    none, classify the stop from --error. Then one full tick (scrub, ingest, next dispatches)."""
    ctx.require_manager("done")
    pending = {k for k, _ in pending_reports(ctx)}
    if args.key not in pending:
        with state_lock(ctx):
            st = S.load(ctx)
            m = S.mission(st, args.key)
            if m and m.get("status") == "running":
                if not args.error:
                    raise UsageError(f"{args.key} has no report: pass --error \"<why its thread stopped>\", or run "
                                     "mm sync to see whether it stopped at all")
                park_stopped(ctx, m, args.error, args.error)
                S.save(ctx, st)
            else:
                emit("OK", f"{args.key}: nothing new ({m.get('status') if m else 'already archived'})")
    from . import tick
    args.no_dispatch = False
    return tick.cmd_tick(ctx, args)


# ---------- set / config ----------

def _list(v):
    return [x.strip() for x in v.split(",") if x.strip()]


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
              "tier": str, "areas": _list, "blockedBy": _list, "links": _list,
              "status": _status, "resumeAt": _iso,
              "emulator": S.parse_bool}  # true|false = override; auto = derive from areas (S.needs_emulator)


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
            if field == "tier" and m[field] not in st["config"]["models"]["tiers"]:
                raise UsageError(f"tier must be one of {', '.join(st['config']['models']['tiers'])}")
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
            dest = new_lane(args.lane, [])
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
            ctx.act("create .missions dirs", ensure_dirs, ctx)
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


def cmd_config(ctx, args):
    """Change config.json: dotted.key=value pairs and/or --unset key. Refuses a result that does not validate."""
    ctx.require_manager("config")
    if not args.pairs and not args.unset:
        raise UsageError("give key=value pairs and/or --unset key")
    with state_lock(ctx):
        cfg = C.load(ctx)
        keys = []
        for pair in args.pairs:
            dotted, sep, raw = pair.partition("=")
            if not sep:
                raise UsageError(f"bad pair {pair!r}")
            *parents, leaf = dotted.split(".")
            node = cfg
            for p in parents:
                if node.get(p) is None:
                    node[p] = {}
                node = node[p]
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
            node[leaf] = value
            keys.append(dotted)
        for dotted in args.unset or []:
            *parents, leaf = dotted.split(".")
            node = cfg
            for p in parents:
                node = node.get(p, {}) if isinstance(node, dict) else {}
            if isinstance(node, dict) and node.pop(leaf, None) is not None:
                keys.append(f"-{dotted}")
        C.require_valid(cfg, ctx.repo)
        ctx.act("save config.json", C.save, ctx, cfg)
    emit("OK", f"config: {', '.join(keys) or 'no change'}")
    if "maxSessions" in keys and ctx.state_path.exists():
        used = S.slots_used(S.load(ctx))
        if used > cfg["maxSessions"]:
            emit("WARN", f"{used} lanes in flight > maxSessions={cfg['maxSessions']}; "
                         "they finish, no new dispatch until under")
    return 0


def cmd_config_init(ctx, args):
    ctx.require_manager("config-init")
    if C.path(ctx).exists():
        raise UsageError(".missions/config.json exists; edit it, or use mm config key=value")
    ctx.missions.mkdir(parents=True, exist_ok=True)
    add_exclude(ctx)
    cfg = C.template()
    cfg["worktreeRoot"] = fwd(C.home() / ctx.repo.name / "worktrees")
    ctx.act("write config.json", C.save, ctx, cfg)
    emit("OK", f"template written: {fwd(C.path(ctx))}")
    emit("TODO", "fill it with the user (reference.md, Config), then mm config-check")
    return 0


def temp_folder_warnings(cfg, repo):
    """Folders a temp cleaner may empty. Only a warning: a one-off test may use them on purpose."""
    temp = Path(tempfile.gettempdir()).resolve()
    asked = [("worktreeRoot", cfg.get("worktreeRoot")),
             *[(f"testIsolation.env.{k}", v) for k, v in ((cfg.get("testIsolation") or {}).get("env") or {}).items()],
             ("testIsolation.sweepDir", (cfg.get("testIsolation") or {}).get("sweepDir"))]
    out = []
    for name, value in asked:
        if not isinstance(value, str) or not value:
            continue
        folder = Path(value)
        folder = (folder if folder.is_absolute() else Path(repo) / folder)
        try:
            inside = temp in (folder.resolve(), *folder.resolve().parents)
        except OSError:
            continue
        if inside:
            out.append(f"{name} is inside the system temp folder ({temp}): a temp cleaner can empty it mid-run → "
                       f"use a folder under {C.home().as_posix()}/{Path(repo).name}/")
    return out


def cmd_config_check(ctx, args):
    cfg = C.load(ctx)
    for warning in temp_folder_warnings(cfg, ctx.repo):
        emit("WARN", warning)
    errs = C.validate(cfg, ctx.repo)
    if not errs:
        emit("OK", "config.json valid")
        return 0
    emit("ERR", f"{len(errs)} problem(s) in config.json")
    for e in errs:
        sub(e)
    return 1


# ---------- migrate ----------

TIER_BY_NAME = (("haiku", "small"), ("sonnet", "medium"), ("opus", "large"))
CARRY = ("baseBranch", "delivery", "maxSessions", "maxTests", "worktreeRoot", "envFiles", "testCommand",
         "analyzeCommand", "ignoreOverlap", "minFreeRamGb", "ramWaitMaxMin")


def tier_of(model):
    return next((tier for name, tier in TIER_BY_NAME if name in str(model or "").lower()), "medium")


def config_from_v2(old):
    """New config.json from a v2 state's config block. Only carries what the run really set; anything the old
    skill hardcoded stays at the template value for the user to fill."""
    cfg = C.template()
    cfg.update({k: old[k] for k in CARRY if old.get(k) is not None})
    review = old.get("review") or {}
    for k in ("maxRounds",):
        if review.get(k) is not None:
            cfg["review"][k] = review[k]
    jira = old.get("jira") or {}
    if jira.get("siteUrl") or jira.get("cloudId"):
        cfg["jira"] = {"siteUrl": jira.get("siteUrl"), "jql": None,
                       "label": jira.get("label"), "doneOnMerge": jira.get("doneOnMerge") or "worker",
                       "statuses": jira.get("statuses") or {"start": None, "review": None, "done": None}}
    return cfg


def cmd_migrate(ctx, args):
    """state.json v2 → v3: config moves to config.json, models become tiers, sessions become workers.
    Refuses while missions are in flight: an old background session cannot be adopted as a t3code worker."""
    ctx.require_manager("migrate")
    with state_lock(ctx):
        st = S.load(ctx, any_schema=True)
        was = st.get("schemaVersion", 1)
        if was >= S.SCHEMA:
            emit("OK", f"state.json already schema v{was}")
            return 0
        if was < 2:
            raise UsageError("schema v1: run the previous skill version's mm migrate first")
        busy = [m["id"] for m in st.get("missions", []) if m.get("status") in S.IN_FLIGHT]
        if busy:
            raise UsageError(f"missions in flight: {', '.join(busy)}. Drain them with the previous skill version first")
        old = st.pop("config", {})
        backup = ctx.p("archived", f"state-v{was}-{clock.stamp()}.json")
        ctx.act(f"back up state.json → archived/{backup.name}", dump_json, backup, {**st, "config": old})
        wrote_config = not C.path(ctx).exists()
        if wrote_config:
            ctx.act("write config.json from the old config", C.save, ctx, config_from_v2(old))
        for m in st.get("missions", []):
            m["tier"] = tier_of(m.pop("model", None))
            if "frontend" in m:
                m["emulator"] = m.pop("frontend")
            m.pop("session", None)
        for ln in st.get("lanes", []):
            ln["workersUsed"] = ln.pop("sessionsUsed", [])
            ln.pop("session", None)
            ln.pop("eventsDir", None)
            ln["worker"] = dict(NO_WORKER)
        st["draining"] = bool(old.get("draining"))
        st["schemaVersion"] = S.SCHEMA
        ctx.act("create .missions dirs", ensure_dirs, ctx)
        ctx.act("save state.json", dump_json, ctx.state_path, st)
    emit("OK", f"schema {was}→{S.SCHEMA}; {len(st.get('missions', []))} missions, {len(st.get('lanes', []))} lanes")
    if wrote_config:
        emit("TODO", "complete .missions/config.json (models, review levels, jira, testIsolation, emulator, "
                     "conflictResolver, workerNotes), then mm config-check")
    return 0
