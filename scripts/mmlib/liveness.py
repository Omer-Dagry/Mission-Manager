"""Worker liveness independent of worker discipline.

last activity = newest of:
- hb:         worker-written heartbeat (mm commands; `mm test` ticks every 60 s)
- transcript: mtime of the session transcript ~/.claude/projects/*/<uuid>.jsonl. Appended on every model message,
              tool call and tool result, so a thinking/reading/editing worker keeps it fresh. A tool call that is
              still running appends nothing until it returns, hence:
- tool:       a live shell (Bash/PowerShell tool, foreground or background) that the session process started after
              its own startup (MCP servers start within seconds of it and are ignored). Counts as "active now" for
              at most liveToolMaxMin after the newest such shell started, so a hung background command cannot keep a
              worker alive forever.
- dispatch:   mission dispatchedAt, when nothing else exists.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

from . import clock, run, sessions

LIVE_TOOL_MAX_MIN = 60
STARTUP_GRACE_S = 90  # children started this soon after the session process = MCP/LSP servers, not tool calls
SHELLS = {"cmd.exe", "pwsh.exe", "powershell.exe", "bash.exe", "sh.exe", "zsh.exe", "bash", "sh", "zsh", "dash", "fish"}


def transcript_mtime(uuid):
    path = sessions.transcript(uuid)
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) if path else None
    except OSError:
        return None


# ---------- process table ----------

def _win_table():
    import ctypes
    from ctypes import wintypes as W

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ProcessID", W.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", W.DWORD), ("cntThreads", W.DWORD),
                    ("th32ParentProcessID", W.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", W.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = W.HANDLE
    k32.OpenProcess.restype = W.HANDLE
    snap = k32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == W.HANDLE(-1).value:
        return None
    rows = []
    try:
        pe = PE()
        pe.dwSize = ctypes.sizeof(PE)
        ok = k32.Process32FirstW(W.HANDLE(snap), ctypes.byref(pe))
        while ok:
            rows.append((pe.th32ProcessID, pe.th32ParentProcessID, pe.szExeFile))
            ok = k32.Process32NextW(W.HANDLE(snap), ctypes.byref(pe))
    finally:
        k32.CloseHandle(W.HANDLE(snap))

    def created(pid):
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            c, e, kt, ut = W.FILETIME(), W.FILETIME(), W.FILETIME(), W.FILETIME()
            if not k32.GetProcessTimes(W.HANDLE(h), ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            ticks = (c.dwHighDateTime << 32) | c.dwLowDateTime
            return (ticks - 116444736000000000) / 1e7
        finally:
            k32.CloseHandle(W.HANDLE(h))

    return ProcTable(rows, created)


def _posix_table():
    r = run.run(["ps", "-A", "-o", "pid=,ppid=,etimes=,comm="], timeout=30)
    if not r.ok:
        return None
    now, rows, starts = clock.now().timestamp(), [], {}
    for line in r.out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit():
            pid = int(parts[0])
            rows.append((pid, int(parts[1]), os.path.basename(parts[3].strip())))
            starts[pid] = now - int(parts[2])
    return ProcTable(rows, starts.get)


class ProcTable:
    """rows = (pid, ppid, exe name); created(pid) -> epoch seconds | None (looked up lazily, cached)."""

    def __init__(self, rows, created):
        self.children, self.names, self.parents = {}, {}, {}
        for pid, ppid, name in rows:
            self.names[pid] = name
            self.parents[pid] = ppid
            if pid != ppid:
                self.children.setdefault(ppid, []).append(pid)
        self._created, self._cache = created, {}

    def created(self, pid):
        if pid not in self._cache:
            try:
                self._cache[pid] = self._created(pid)
            except (OSError, ValueError):
                self._cache[pid] = None
        return self._cache[pid]

    def newest_tool_shell(self, root_pid):
        """Start (epoch s) of the newest shell the session process `root_pid` started after its startup grace."""
        root_start = self.created(root_pid)
        if root_start is None:
            return None
        newest = None
        for pid in self.children.get(root_pid, []):
            start = self.created(pid)
            # a child older than its parent is a reused pid, not ours
            if start is None or start < root_start or start - root_start < STARTUP_GRACE_S:
                continue
            if (self.names.get(pid) or "").lower() in SHELLS:
                newest = start if newest is None else max(newest, start)
        return newest


def proc_table():
    """Snapshot of running processes, or None when unavailable."""
    try:
        return _win_table() if sys.platform == "win32" else _posix_table()
    except Exception:  # noqa: BLE001 - liveness is best effort; heartbeat + transcript still decide
        return None


# ---------- last activity ----------

def last_activity(hb_time=None, transcript_time=None, tool_start=None, dispatched=None, cap_min=LIVE_TOOL_MAX_MIN):
    """(time, source) of the newest activity signal; (None, None) without any. A running tool counts as activity
    now, but never later than tool_start + cap_min."""
    cands = []
    if hb_time is not None:
        cands.append((hb_time, "hb"))
    if transcript_time is not None:
        cands.append((transcript_time, "transcript"))
    if tool_start is not None:
        cands.append((min(clock.now(), tool_start + timedelta(minutes=cap_min)), "tool"))
    if not cands and dispatched is not None:
        cands.append((dispatched, "dispatch"))
    if not cands:
        return None, None
    return max(cands, key=lambda c: c[0])


class Probe:
    """One liveness check per status/watch pass: the process table is read once, only when needed."""

    def __init__(self, cap_min=None):
        self.cap_min = cap_min or LIVE_TOOL_MAX_MIN
        self._table, self._loaded = None, False

    def table(self):
        if not self._loaded:
            self._table, self._loaded = proc_table(), True
        return self._table

    def tool_start(self, agent):
        pid = (agent or {}).get("pid")
        if not isinstance(pid, int) or sessions.label(agent) not in ("busy", "idle"):
            return None
        t = self.table()
        start = t.newest_tool_shell(pid) if t else None
        return datetime.fromtimestamp(start, timezone.utc) if start is not None else None

    def activity(self, hb, session, agent, dispatched_at):
        """(age_min | None, source | None) for a running mission."""
        when, source = last_activity(hb.time if hb else None, transcript_mtime((session or {}).get("uuid")),
                                     self.tool_start(agent), clock.parse_iso(dispatched_at), self.cap_min)
        return clock.age_min(when), source
