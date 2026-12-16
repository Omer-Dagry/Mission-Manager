"""Logged-out tools: noticed where mm runs them, remembered in .missions/auth.json, told to the user.

Most acli/gh calls happen in worker processes, where a failure ends up as one line in a report. So every command
that goes through run.run is looked at, a logout is written to the shared marker, and the manager side (any mm
command, and the watcher) says it until a probe shows the login works again.
"""
import re
from pathlib import Path

from . import clock, run
from .fsio import dump_json, load_json
from .out import MMError, emit

# tool -> (service, what the user runs, what a logged-out failure looks like)
TOOLS = {
    "acli": ("Jira", "acli jira auth login --web", r"unauthori[sz]ed|acli \w+ auth login"),
    "gh": ("GitHub", "gh auth login", r"gh auth login|HTTP 401|Bad credentials|not logged in|token .{0,80}invalid"),
    "git": ("GitHub (git push/fetch)", "ssh -T git@github.com (fix the SSH key; for an HTTPS remote: gh auth login)",
            r"Authentication failed|could not read Username|Permission denied \(publickey\)|terminal prompts disabled"),
    "t3": ("t3code CLI", "`t3 auth --help` and sign the t3 CLI in again", r"unauthori[sz]ed|not authenticated|invalid token"),
}
# some failures do not say why (`acli ... view` only reports "failed to fetch"): ask the tool itself
STATUS = {"acli": ["acli", "jira", "auth", "status"], "gh": ["gh", "auth", "status"]}
GIT_REMOTE = ("push", "fetch", "pull", "ls-remote")

_path = None
_said = set()


def watch_commands(path):
    """Remember logouts in `path`; called once per mm process. None turns it off."""
    global _path
    _path = Path(path) if path else None
    _said.clear()
    run.set_observer(observe if _path else None)


def marked():
    try:
        return load_json(_path) if _path and _path.exists() else {}
    except (OSError, ValueError, MMError):
        return {}


def _store(data):
    if _path and _path.parent.is_dir():
        dump_json(_path, data)


def clear(tool):
    data = marked()
    if data.pop(tool, None) is not None:
        _store(data)


def line(tool):
    service, fix, _ = TOOLS[tool]
    return f"{service} is logged out → tell the user now to run: {fix}"


def logged_out(tool, result):
    return not result.ok and bool(re.search(TOOLS[tool][2], f"{result.err}\n{result.out}", re.I))


def observe(args, result):
    tool = Path(args[0]).stem.lower()
    if tool not in TOOLS or "auth" in args[1:3]:  # "auth": the status probe itself
        return
    if tool == "git" and not any(a in GIT_REMOTE for a in args[1:]):
        return  # a local git command says nothing about the login
    if result.ok:
        clear(tool)
        return
    out = logged_out(tool, result) or (tool in STATUS and logged_out(tool, run.run(STATUS[tool], timeout=30)))
    if not out:
        return
    data = marked()
    if tool not in data:
        data[tool] = {"since": clock.iso()}
        _store(data)
    if tool not in _said:
        _said.add(tool)
        emit("AUTH", line(tool))


def pending():
    """Tools still logged out. A marker whose login works again is dropped."""
    for tool in list(marked()):
        if tool in STATUS and run.run(STATUS[tool], timeout=30).ok:
            clear(tool)
        elif tool == "git":
            run.run(["git", "-C", str(_path.parent.parent), "ls-remote", "origin", "HEAD"], timeout=60)  # observe clears
    return [t for t in marked() if t in TOOLS]


def report():
    for tool in pending():
        if tool not in _said:
            _said.add(tool)
            emit("AUTH", line(tool))
