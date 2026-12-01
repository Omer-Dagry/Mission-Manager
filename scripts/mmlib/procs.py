"""Process-table snapshot, used by the emulator guard and its idle close."""
import os
import sys

from . import clock, run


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


def proc_table():
    """Snapshot of running processes, or None when unavailable."""
    try:
        return _win_table() if sys.platform == "win32" else _posix_table()
    except Exception:  # noqa: BLE001 - best effort
        return None
