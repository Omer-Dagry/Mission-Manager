"""Android emulator policy: ONE emulator machine-wide (config emulatorAvd / emulatorSerial), booted only by mm.

ensure(): an emulator online in adb -> its serial; an emulator process for the configured AVD already starting ->
wait for boot; no emulator process at all -> boot the AVD detached, then wait. Refuses to boot while any other
emulator / qemu-system* process exists. ensure() never kills anything; the one thing mm ever closes is an idle
emulator it booted itself (owned marker, worker's idle reaper). Serializing callers (locks/emulator-boot.lock) is
worker.ensure_emulator's job; serializing gates on the device (locks/emulator.lock) is mm test's.
"""
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone

from . import clock, liveness, run
from .out import MMError, emit, sub

DEFAULTS = {"emulatorAvd": "Test_Phone", "emulatorSerial": "emulator-5554", "androidSdk": r"X:\Android\Sdk",
            "emulatorHeadless": False, "emulatorBootMaxMin": 4, "emulatorIdleCloseMin": 5}
BOOT_POLL_SEC = 5
QEMU_PREFIX = "qemu-system"
LAUNCHERS = {"emulator.exe", "emulator"}
_AVD_RE = re.compile(r"""(?:^|\s)-avd\s+["']?([^\s"']+)""")


def conf(cfg, key):
    v = (cfg or {}).get(key)
    return DEFAULTS[key] if v is None else v


def _sdk_exe(cfg, *parts):
    sdk = conf(cfg, "androidSdk")
    name = parts[-1] + (".exe" if os.name == "nt" else "")
    return os.path.join(sdk, *parts[:-1], name) if sdk else parts[-1]


def adb_exe(cfg):
    return _sdk_exe(cfg, "platform-tools", "adb")


def emulator_exe(cfg):
    return _sdk_exe(cfg, "emulator", "emulator")


def boot_args(cfg):
    args = [emulator_exe(cfg), "-avd", conf(cfg, "emulatorAvd"), "-no-snapshot-save", "-no-audio"]
    return args + (["-no-window"] if conf(cfg, "emulatorHeadless") else [])


# ---------- adb ----------

def online_devices(cfg):
    """Serials of emulators in `adb devices` state `device` (offline / unauthorized ones are not usable)."""
    r = run.run([adb_exe(cfg), "devices"], timeout=30)
    out = []
    for line in (r.out or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device" and parts[0].startswith("emulator-"):
            out.append(parts[0])
    return out


def booted(cfg, serial):
    r = run.run([adb_exe(cfg), "-s", serial, "shell", "getprop", "sys.boot_completed"], timeout=30)
    return r.ok and (r.out or "").strip() == "1"


# ---------- process table ----------

@dataclass
class EmuProc:
    pid: int
    ppid: int
    name: str
    avd: str  # "?" when the command line is unreadable
    started: float | None  # epoch seconds

    @property
    def qemu(self):
        return self.name.lower().startswith(QEMU_PREFIX)

    def describe(self):
        when = clock.iso(datetime.fromtimestamp(self.started, timezone.utc)) if self.started else "?"
        return f"pid {self.pid} {self.name} AVD {self.avd} started {when}"


def _cmdlines(pids):
    """{pid: command line} for pids. Best effort ({} on failure): Windows CIM, else ps."""
    if not pids:
        return {}
    if os.name == "nt":
        flt = " or ".join(f"ProcessId={p}" for p in pids)
        script = (f"Get-CimInstance Win32_Process -Filter '{flt}' | "
                  "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }")
        args = ["pwsh" if shutil.which("pwsh") else "powershell", "-NoProfile", "-NonInteractive", "-Command", script]
    else:
        args = ["ps", "-o", "pid=,args=", "-p", ",".join(str(p) for p in pids)]
    r = run.run(args, timeout=60)
    out = {}
    for line in (r.out or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            out[int(parts[0])] = parts[1]
    return out


def emulator_processes(table=None):
    """Emulator launchers + qemu-system* processes (any AVD), or None when the process table is unreadable."""
    table = table if table is not None else liveness.proc_table()
    if table is None:
        return None
    pids = sorted(pid for pid, n in table.names.items()
                  if (n or "").lower().startswith(QEMU_PREFIX) or (n or "").lower() in LAUNCHERS)
    cmd = _cmdlines(pids)
    out = []
    for pid in pids:
        m = _AVD_RE.search(cmd.get(pid, ""))
        out.append(EmuProc(pid, table.parents.get(pid, 0), table.names[pid], m.group(1) if m else "?",
                           table.created(pid)))
    return out


def spawn_detached(args, log_path=None):
    """Start args outside mm's process tree / kill-on-close job (the emulator must outlive mm). Returns the pid."""
    out = open(log_path, "ab") if log_path else subprocess.DEVNULL
    try:
        if os.name == "nt":
            base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            for flags in (base | subprocess.CREATE_BREAKAWAY_FROM_JOB, base):  # breakaway is refused in some jobs
                try:
                    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                            close_fds=True, creationflags=flags).pid
                except PermissionError:
                    continue
            raise MMError("cannot start the emulator detached (job object refuses breakaway)")
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                close_fds=True, start_new_session=True).pid
    except FileNotFoundError:
        raise MMError(f"emulator not found: {args[0]} (config androidSdk)") from None
    finally:
        if log_path:
            out.close()


# ---------- ensure ----------

def _wait(cfg, on_tick, prefer):
    max_min = float(conf(cfg, "emulatorBootMaxMin"))
    for _ in range(max(1, int(max_min * 60 // BOOT_POLL_SEC))):
        clock.sleep(BOOT_POLL_SEC)
        if on_tick:
            on_tick()
        for serial in sorted(online_devices(cfg), key=lambda s: s != prefer):
            if booted(cfg, serial):
                return serial
    raise MMError(f"emulator not booted after {max_min:g}m (emulatorBootMaxMin; left running, nothing killed) "
                  f"→ retry `mm emulator ensure`; still failing → report it, do not boot one yourself")


def ensure(cfg, on_tick=None, log_path=None):
    """(serial, how): how = online | waited | booted. Raises MMError when no booted emulator can be had."""
    avd, want = conf(cfg, "emulatorAvd"), conf(cfg, "emulatorSerial")
    devs = online_devices(cfg)
    if devs:
        serial = want if want in devs else devs[0]
        if len(devs) > 1:
            emit("WARN", f"{len(devs)} emulators online ({', '.join(devs)}), policy is one; using {serial}")
        if booted(cfg, serial):
            return serial, "online"
        emit("WAIT", f"{serial} online, waiting for boot (max {conf(cfg, 'emulatorBootMaxMin')}m)")
        return _wait(cfg, on_tick, serial), "waited"
    procs = emulator_processes()
    if procs is None:
        raise MMError("process table unreadable: not booting an emulator blind → retry `mm emulator ensure`")
    others = [p for p in procs if p.avd not in (avd, "?")]
    if others:
        raise MMError(f"refusing to boot {avd}: another emulator is running ({'; '.join(p.describe() for p in others)})"
                      f" → wait for it to come online in adb and use it; never start a second emulator")
    if procs:
        emit("WAIT", f"emulator already starting ({'; '.join(p.describe() for p in procs)}); waiting for boot "
                     f"(max {conf(cfg, 'emulatorBootMaxMin')}m)")
        return _wait(cfg, on_tick, want), "waited"
    args = boot_args(cfg)
    pid = spawn_detached(args, log_path)
    emit("BOOT", f"started {avd} (pid {pid}): {' '.join(args[1:])}; waiting for boot "
                 f"(max {conf(cfg, 'emulatorBootMaxMin')}m)")
    return _wait(cfg, on_tick, want), "booted"


# ---------- idle close (only what mm booted) ----------

# Host processes that can drive the device outside mm's emulator lock (manual checks, IDE runs).
DRIVER_NAMES = {"adb.exe", "adb", "dart.exe", "dart", "dartvm.exe", "dartvm", "dartaotruntime.exe", "dartaotruntime",
                "java.exe", "java", "cmd.exe", "pwsh.exe", "pwsh", "bash.exe", "bash"}
_DRIVER_RE = re.compile(
    r"""integration_test[\\/]|emulator-\d{4}|flutter(?:\.bat|_tools\.snapshot)?["']?\s+(?:run|drive|attach)\b|"""
    r"""\badb(?:\.exe)?["']?\s+(?:-[de]\s+)?(?:shell|install|uninstall|logcat|exec-out|push|pull|forward|reverse)\b""",
    re.IGNORECASE)
_LOGCAT_RE = re.compile(r"""\badb(?:\.exe)?["']?\s+(?:-s\s+\S+\s+)?(?:shell\s+(?:-x\s+)?)?logcat\b""", re.IGNORECASE)


def qemu_identities():
    """[[pid, started]] of running qemu-system* processes, or None when the process table is unreadable."""
    procs = emulator_processes()
    return None if procs is None else [[p.pid, p.started] for p in procs if p.qemu]


def device_driven(table=None):
    """True when some host process is working with the device. Unreadable = True (never close blind)."""
    table = table if table is not None else liveness.proc_table()
    if table is None:
        return True
    pids = sorted(pid for pid, n in table.names.items() if (n or "").lower() in DRIVER_NAMES)
    cmd = _cmdlines(pids)
    if pids and not cmd:
        return True
    return any(_DRIVER_RE.search(line) and not _orphan_logcat(table, pid, line) for pid, line in cmd.items())


def _orphan_logcat(table, pid, line):
    """`flutter test` / `run` leave their `adb ... logcat` reader behind; with its parent gone nobody reads it."""
    parent = table.parents.get(pid)
    return bool(_LOGCAT_RE.search(line)) and parent is not None and parent not in table.names


def close(cfg, serial):
    """Ask the emulator to shut down (adb emu kill). True when adb accepted it."""
    return run.run([adb_exe(cfg), "-s", serial, "emu", "kill"], timeout=30).ok


# ---------- duplicate guard (mm status) ----------

def _owner(table, pid, agents):
    """Claude session that (transitively) started pid, e.g. `session ab12`, else `session ?`."""
    by_pid = {a.get("pid"): a for a in agents or [] if isinstance(a.get("pid"), int)}
    seen = set()
    while table is not None and pid and pid not in seen and len(seen) < 16:
        seen.add(pid)
        if pid in by_pid:
            return f"session {by_pid[pid].get('id') or by_pid[pid].get('sessionId') or pid}"
        pid = table.parents.get(pid)
    return "session ?"


def warn_duplicates(cfg, agents=None):
    """WARN when more than one qemu-system* runs (policy: one emulator). Never kills. Returns the count."""
    qemu = [p for p in emulator_processes() or [] if p.qemu]
    if len(qemu) < 2:
        return len(qemu)
    table = liveness.proc_table()  # parent chains (rare path: only with duplicates)
    emit("WARN", f"{len(qemu)} emulators running, policy is ONE ({conf(cfg, 'emulatorAvd')} "
                 f"{conf(cfg, 'emulatorSerial')}); mm closes none of them here: user decides which to keep")
    for p in qemu:
        sub(f"{p.describe()} parent {_owner(table, p.ppid, agents)}")
    return len(qemu)
