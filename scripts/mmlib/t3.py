"""The t3code CLI (`t3 thread send|show|start`), which talks to the running server without any model.

Every function raises Failed when the CLI is missing or refuses, so the caller can fall back to printing the tool call
for its agent. `Failed.maybe_done` marks a timeout: the server may have done the work anyway.
"""
import json
import os
import re
from pathlib import Path

from . import run

TIMEOUT = 180  # seconds; a launch can include creating a worktree
# On Windows the CLI is a batch file, so cmd.exe reads its arguments again: these could end one command and start
# another. Message text never goes on the command line (stdin); every other argument must be free of them.
UNSAFE = re.compile(r'[&|<>^%!"\r\n]')


class Failed(Exception):
    def __init__(self, message, maybe_done=False, missing=False):
        super().__init__(message)
        self.maybe_done = maybe_done
        self.missing = missing  # there is no CLI at all: normal in some environments, nothing to warn about


def find():
    """tools.t3, else `t3` on PATH, else the command the desktop app installs. None = no CLI here."""
    configured = run.tool("t3")
    if configured != "t3":
        return configured
    installed = Path.home() / ".t3" / "bin" / ("t3.cmd" if os.name == "nt" else "t3")
    return str(installed) if installed.is_file() else None


def _call(args, message=None):
    """Run the CLI. -> its stdout"""
    exe = find()
    if not exe:
        raise Failed("no t3 CLI here", missing=True)
    bad = next((a for a in args if UNSAFE.search(a)), None)
    if bad is not None:
        raise Failed(f"argument not safe for the CLI: {bad!r}")
    result = run.run([exe, *args], timeout=TIMEOUT, input=message)
    if not result.ok:
        lines = (result.err or result.out).strip().splitlines()
        raise Failed(lines[-1][:300] if lines else f"t3 exit {result.code}", maybe_done=result.code == 124)
    return result.out


def _json(args, message=None):
    out = _call(args, message)
    try:
        return json.loads(out)
    except ValueError:
        raise Failed("t3 returned no JSON", maybe_done=True) from None


def send(thread, message):
    """Starts an idle thread; a busy one gets the message as its next turn."""
    _call(["thread", "send", "--json", thread, "-"], message)


def _info(data):
    """{status, run}. A thread whose turn ended but that still has background work (a long test run, a wait on
    another thread) wakes itself, so it counts as waiting. `run` changes every time the thread runs again."""
    status = data["status"]
    if data.get("pendingBackgroundTasks") or data.get("blockedOnThreadWait"):
        status = "waiting"
    return {"status": status, "run": data.get("latestRunId")}


def info(thread):
    try:
        return _info(_json(["thread", "show", "--json", "--messages", "0", thread])["thread"])
    except (KeyError, TypeError):
        raise Failed("t3 thread show: no status") from None


def project_threads(project):
    """{thread id: {status, run}} for every thread of the project at this path: one call, whatever their number."""
    try:
        return {data["threadId"]: _info(data) for data in _json(["thread", "list", "--json", "--project", project])}
    except (KeyError, TypeError):
        raise Failed("t3 thread list: unexpected output") from None


def start(project, message, title, spec, base_ref, branch):
    """A new thread in its own new worktree from `base_ref` (the CLI cannot pick an existing folder). -> thread id"""
    args = ["thread", "start", "--json", "--title", UNSAFE.sub(" ", title), "--provider", spec["provider"],
            "--model", spec["model"]]
    for key, value in (spec.get("options") or {}).items():
        args += ["--option", f"{key}={str(value).lower() if isinstance(value, bool) else value}"]
    data = _json([*args, "--worktree", base_ref, "--branch", branch, project, "-"], message)
    thread = data.get("threadId") if isinstance(data, dict) else None
    if not thread:
        raise Failed("t3 thread start printed no thread id", maybe_done=True)
    return thread
