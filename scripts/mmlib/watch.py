"""`mm watch`: the check-in without a model. mm starts one detached watcher per repo while missions are running. It
looks the threads up through the t3 CLI and stays silent while they are healthy, so the manager thread's context is
only spent when there is something to do.

- A finding counts only when it is still there on the next look (CONFIRM_SEC later): threads hand over to each other.
- A stopped reviewer, or a worker its reviewer did not wake, is simply continued. Everything else is one message to
  the manager thread, held back while that thread is busy.
- Each finding is told once, repeated hourly, at most TELL_LIMIT times. A thread that ran again is a new finding.

It exits when nothing is left to watch; the next dispatch, resume, tick or sync starts it again (also after a
restart of the PC, which kills it).
"""
import os
import sys
import uuid
from pathlib import Path

from . import clock, emulator, t3, threads
from . import config as C
from . import state as S
from .fsio import FileLock, dump_json, load_json
from .out import MMError, emit

CONFIRM_SEC = 90
BEAT_SEC = 30
DEAD_AFTER_SEC = 600  # no beat for this long = not running (one look can take a while)
TELL_LIMIT = 3
REMIND_MIN = 60
LIVE = ("running", "waiting_limit")  # a mission that can stop, or become due, without anyone telling the manager
NEWS = ("REPORT", "DUE", "STOPPED")
MESSAGE = ("mm watch, the automatic check that runs without a model, found work that needs you (`mm sync` is not "
           "needed first). Do what each line says:\n")


def log(text):
    print(f"{clock.iso()} {text}", flush=True)


def scheduled_check_in_todo(minutes):
    emit("TODO", f"keep ONE check-in scheduled for this run (list_scheduled_tasks first): schedule_task, interval "
                 f"{minutes * 60000} ms, bindToCurrentThread true, title \"mm check-in\", prompt "
                 f"\"mm check-in: run mm sync and follow its output.\"")


def anything_live(ctx):
    from .manager import pending_reports
    if not ctx.state_path.exists():
        return False
    st = S.load(ctx)
    current = [S.mission(st, ln["current"]) for ln in st.get("lanes", []) if ln.get("current")]
    return any(m and m.get("status") in LIVE for m in current) or bool(list(pending_reports(ctx)))


# ---------- one look ----------

def signature(finding, info, mission):
    runs = " ".join(f"{t}@{info[t]['run']}:{info[t]['status']}" for t in finding["threads"] if t in info)
    return f"{finding['kind']} {finding['key']} {runs} {(mission or {}).get('resumeAt') or ''}".strip()


def tick(ctx):
    """Look once. -> seconds until the next look, or None when nothing is left to watch."""
    from . import manager as M
    if not anything_live(ctx):
        return None
    cfg = C.load(ctx)
    interval = (cfg.get("checkInMinutes") or 5) * 60
    memory_path = ctx.p("watch-memory.json")
    memory = load_json(memory_path) if memory_path.exists() else {}
    sighted, told = set(memory.get("sighted", [])), dict(memory.get("told", {}))
    pending = {k for k, _ in M.pending_reports(ctx)}
    info = M.look_up(M.running_threads(ctx, S.load(ctx), pending))  # before the lock: each lookup is a CLI call
    seen = {t: i["status"] for t, i in info.items()}

    manager_thread = threads.manager_id(ctx)
    try:
        manager_busy = t3.info(manager_thread)["status"] in threads.ACTIVE
    except t3.Failed as e:
        log(f"manager thread unreadable: {e}")
        manager_busy = True

    now = clock.now()
    current, unknown, act = {}, set(), []
    with M.state_lock(ctx):
        st = S.load(ctx)
        for finding in M.judge(ctx, st, pending, seen, listed=True):
            mission = S.mission(st, finding["key"])
            if finding["kind"] == "CHECK":
                unknown.add(finding["key"])
            if finding["kind"] == "OK":
                mission.pop("stalls", None)  # working again: earlier stops are not "in a row" with later ones
            if finding["kind"] not in NEWS:
                continue
            mark = signature(finding, info, mission)
            current[mark] = finding
            if mark not in sighted:
                continue
            count, last = told.get(mark, [0, None])
            if count >= TELL_LIMIT or (last and (now - clock.parse_iso(last)).total_seconds() < REMIND_MIN * 60):
                continue
            if not finding["send"] and manager_busy:
                continue
            if finding["stalled"] and not count:
                finding = M.count_stall(mission, finding)
                if not finding["send"] and manager_busy:
                    mission["stalls"] -= 1
                    continue
            act.append((mark, finding))
        S.save(ctx, st)

    def delivered(thread, text, marks):
        try:
            t3.send(thread, text)
        except t3.Failed as e:
            log(f"could not message {thread}: {e}")
            return
        for mark in marks:
            told[mark] = [told.get(mark, [0, None])[0] + 1, clock.iso()]
        log(f"messaged {thread}: {' | '.join(marks)}")

    for mark, finding in act:
        if finding["send"]:
            _, thread, text = finding["send"]
            delivered(thread, text, [mark])
    for_manager = [(mark, f) for mark, f in act if not f["send"]]
    if for_manager:
        lines = "\n".join(f"- {f['kind']} {f['text']}" for _, f in for_manager)
        delivered(manager_thread, MESSAGE + lines, [mark for mark, _ in for_manager])

    told = {mark: v for mark, v in told.items() if mark in current or mark.split()[1] in unknown}
    dump_json(memory_path, {"sighted": sorted(current), "told": told})
    fresh = any(mark not in sighted for mark in current)
    return min(CONFIRM_SEC, interval) if fresh else interval


# ---------- lifetime ----------

def record_path(ctx):
    return ctx.p("watch.json")


def record(ctx):
    try:
        return load_json(record_path(ctx))
    except (OSError, ValueError, MMError):
        return None


def watch_lock(ctx):
    return FileLock(ctx.p("locks", "watch.lock"), timeout=15, stale=60)


def pid_exists(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it is there
    code = wintypes.DWORD()
    alive = bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    k32.CloseHandle(handle)
    return alive


def alive(rec):
    beat = clock.parse_iso((rec or {}).get("beatAt"))
    if not beat or (clock.now() - beat).total_seconds() > DEAD_AFTER_SEC:
        return False
    return not rec.get("pid") or pid_exists(rec["pid"])  # no pid yet: just started


def ensure(ctx):
    """Have one watcher running while there is something to watch. Never fails the caller."""
    if ctx.dry:
        return
    try:
        minutes = C.load(ctx).get("checkInMinutes")
        if not minutes or not anything_live(ctx):
            return
        if not t3.find():
            scheduled_check_in_todo(minutes)
            return
        with watch_lock(ctx):
            if alive(record(ctx)):
                return
            token = uuid.uuid4().hex[:12]
            dump_json(record_path(ctx), {"token": token, "pid": None, "beatAt": clock.iso()})
            args = [sys.executable, str(Path(__file__).resolve().parent.parent / "mm.py"), "--repo", str(ctx.repo),
                    "watch", "run", "--token", token]
            ctx.p("logs").mkdir(parents=True, exist_ok=True)
            try:
                emulator.spawn_detached(args, ctx.p("logs", "watch.log"), hidden_console=True)
            except (MMError, OSError):
                record_path(ctx).unlink(missing_ok=True)
                raise
        emit("OK", f"watcher started: checks the threads every {minutes}m without a model, messages you only when "
                   f"needed (log .missions/logs/watch.log)")
    except (MMError, OSError) as e:
        emit("WARN", f"watcher not started: {e}")
        scheduled_check_in_todo(C.load(ctx).get("checkInMinutes") or 15)


def stop(ctx):
    """A running watcher notices within BEAT_SEC and exits."""
    with watch_lock(ctx):
        record_path(ctx).unlink(missing_ok=True)


def beat(ctx, token):
    """-> False when this watcher was stopped or replaced."""
    with watch_lock(ctx):
        if (record(ctx) or {}).get("token") != token:
            return False
        dump_json(record_path(ctx), {"token": token, "pid": os.getpid(), "beatAt": clock.iso()})
    return True


def loop(ctx, token):
    log(f"watching (pid {os.getpid()})")
    delay = BEAT_SEC
    while beat(ctx, token):
        try:
            delay = tick(ctx)
        except Exception as e:  # a bad look (state mid-edit, server restarting) must not end the watch
            log(f"look failed: {type(e).__name__}: {e}")
            delay = max(delay or CONFIRM_SEC, CONFIRM_SEC)
        if delay is None:
            with watch_lock(ctx):  # ensure() must not trust a record that is about to go
                if anything_live(ctx):
                    delay = CONFIRM_SEC
                else:
                    record_path(ctx).unlink(missing_ok=True)
                    log("nothing left to watch")
                    return
        left = delay
        while left > 0:
            clock.sleep(min(BEAT_SEC, left))
            left -= BEAT_SEC
            if not beat(ctx, token):
                break
    log("stopped or replaced")


def cmd_watch(ctx, args):
    ctx.require_manager("watch")
    if args.action == "run":
        loop(ctx, args.token)
    elif args.action == "start":
        ensure(ctx)
        if alive(record(ctx)):
            emit("OK", "watcher running")
    elif args.action == "stop":
        stop(ctx)
        emit("OK", "watcher stopped")
    else:
        rec = record(ctx)
        emit("OK", f"watcher running pid={rec.get('pid')} last beat {rec['beatAt']}" if alive(rec)
             else "watcher not running")
    return 0
