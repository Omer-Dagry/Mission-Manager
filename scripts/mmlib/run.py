"""Single subprocess gateway (git, gh, acli, ...). Tests swap it with set_runner()."""
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Result:
    code: int
    out: str = ""
    err: str = ""
    timed_out: bool = False  # run_watched killed the tree at its deadline (exit 124 alone is ambiguous)

    @property
    def ok(self):
        return self.code == 0


_runner = None
_observer = None
_tools = {}


def set_tools(tools):
    """config.tools: {"gh": path, ...}; null entries = look on PATH."""
    _tools.clear()
    _tools.update({k: v for k, v in (tools or {}).items() if v})


def set_runner(fn):
    """fn(args: list[str], cwd[, input]) -> Result. None restores real subprocess calls."""
    global _runner
    _runner = fn


def set_observer(fn):
    """fn(args, result) after every run(); None turns it off."""
    global _observer
    _observer = fn


def _is_wsl_launcher(path):
    low = str(path).replace("/", "\\").lower()
    return "\\system32\\" in low or "\\windowsapps\\" in low


def find_bash(windows=None):
    """The shell for configured test commands: tools.bash, else on Windows the bash that ships with git, else the
    one on PATH. Windows' own bash.exe starts WSL, which cannot run Windows paths, and which of the two comes first
    on PATH differs between agent environments. None = no usable bash."""
    if _tools.get("bash"):
        return _tools["bash"]
    windows = os.name == "nt" if windows is None else windows
    found = shutil.which("bash")
    if not windows:
        return found
    git = shutil.which("git")
    for folder in list(Path(git).parents)[:3] if git else []:
        for candidate in (folder / "bin" / "bash.exe", folder / "usr" / "bin" / "bash.exe"):
            if candidate.is_file():
                return str(candidate)
    return None if not found or _is_wsl_launcher(found) else found


def tool(name):
    if name == "bash":
        return find_bash() or name
    return _tools.get(name) or shutil.which(name) or name


def run(args, cwd=None, timeout=120, input=None):
    args = [str(a) for a in args]
    result = _run(args, cwd, timeout, input)
    if _observer is not None:
        try:
            _observer(args, result)
        except Exception:  # noticing a logout must never break the command being watched
            pass
    return result


def _run(args, cwd, timeout, input):
    if _runner is not None:
        where = str(cwd) if cwd else None
        return _runner(args, where) if input is None else _runner(args, where, input)
    try:
        proc = subprocess.run(
            [tool(args[0]), *args[1:]], cwd=cwd, input=input, timeout=timeout,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        return Result(127, "", f"{args[0]}: not found")
    except subprocess.TimeoutExpired:
        return Result(124, "", f"{args[0]}: timeout after {timeout}s")
    return Result(proc.returncode, proc.stdout or "", proc.stderr or "")

def kill_tree(proc):
    """Kill proc and all its descendants (no orphan test processes left behind)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=60)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _kill_on_close_job():
    """Windows Job Object that kills every member when its last handle closes (also if mm.py dies).
    Returns the handle, or None when unsupported/failed (callers fall back to kill_tree only)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("a", "b", "c", "d", "e", "f")]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = EXT()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return None
        return job
    except Exception:
        return None


def _job_assign(job, proc):
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        return bool(k32.AssignProcessToJobObject(job, int(proc._handle)))
    except Exception:
        return False


def _job_close(job):
    if job:
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32")
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle(job)
        except Exception:
            pass


def sweep_path_orphans(prefix):
    """Windows: kill processes whose command line contains `prefix` (a lane's own folder, matched by path,
    never by name). Best effort; the prefix goes via env so the sweeper's own command line cannot match."""
    if os.name != "nt" or _runner is not None or not prefix:
        return
    script = ("$p=$env:MM_SWEEP_PREFIX; Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
              "$_.CommandLine -and $_.CommandLine.IndexOf($p,[StringComparison]::OrdinalIgnoreCase) -ge 0 } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    try:
        subprocess.run([tool("pwsh") if shutil.which("pwsh") else "powershell", "-NoProfile", "-NonInteractive",
                        "-Command", script], env={**os.environ, "MM_SWEEP_PREFIX": prefix},
                       capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        pass


def run_watched(args, cwd=None, timeout=3600, env=None, on_tick=None, tick=60, on_output=None):
    """Long run: calls on_tick() every `tick`s (heartbeat, lock refresh); on timeout (seconds; None/0 = none)
    kills the whole process tree and returns code 124 with timed_out=True. Output goes to temp files so a
    chatty child cannot block. `on_output(stdout so far)` runs on each tick (POSIX only)."""
    args = [str(a) for a in args]
    if _runner is not None:
        return _runner(args, str(cwd) if cwd else None)
    full_env = {**os.environ, **env} if env else None
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        try:
            proc = subprocess.Popen([tool(args[0]), *args[1:]], cwd=cwd, env=full_env, stdout=fo, stderr=fe,
                                    stdin=subprocess.DEVNULL, **kw)
        except FileNotFoundError:
            return Result(127, "", f"{args[0]}: not found")
        job = _kill_on_close_job()  # children die with mm.py; stays None (old behaviour) if the API fails
        if job and not _job_assign(job, proc):
            _job_close(job)
            job = None
        deadline = time.monotonic() + timeout if timeout else None  # None/0 = no wall-clock limit
        timed_out = False
        while True:
            try:
                proc.wait(timeout=tick if deadline is None else max(0.1, min(tick, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                if deadline is not None and time.monotonic() >= deadline:
                    kill_tree(proc)
                    proc.wait()
                    timed_out = True
                    break
                if on_tick:
                    on_tick()
                if on_output and hasattr(os, "pread"):  # pread: the child shares this file offset, never seek it
                    on_output(os.pread(fo.fileno(), os.fstat(fo.fileno()).st_size, 0).decode("utf-8", "replace"))

        def text(f):
            f.seek(0)
            return f.read().decode("utf-8", "replace")

        out, err = text(fo), text(fe)
        _job_close(job)  # reaps anything the finished run left behind
    if timed_out:
        return Result(124, out, (err + "\n" if err else "") + f"{args[0]}: timeout after {timeout}s (process tree killed)",
                      timed_out=True)
    return Result(proc.returncode, out, err)
