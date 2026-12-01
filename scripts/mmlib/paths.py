"""Repo discovery and command context. Works from the main checkout and from any lane worktree."""
import os
from dataclasses import dataclass
from pathlib import Path

from . import run
from .out import UsageError, emit


@dataclass
class Ctx:
    repo: Path
    is_worktree: bool = False
    dry: bool = False

    @property
    def missions(self):
        return self.repo / ".missions"

    def p(self, *parts):
        return self.missions.joinpath(*parts)

    @property
    def state_path(self):
        return self.p("state.json")

    def require_manager(self, cmd):
        if self.is_worktree:
            raise UsageError(f"`mm {cmd}` is manager-only; refused inside a lane worktree")

    def act(self, desc, fn, *args, **kwargs):
        """Run a mutating step, or print it under --dry-run."""
        if self.dry:
            emit("DRY", desc)
            return None
        return fn(*args, **kwargs)


def discover(repo_arg=None, dry=False):
    explicit = repo_arg or os.environ.get("MM_REPO")
    if explicit:
        return Ctx(Path(explicit).resolve(), False, dry)
    r = run.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"])
    if not r.ok:
        raise UsageError("not inside a git repo (or pass --repo)")
    lines = r.out.strip().splitlines()
    if len(lines) < 2:
        raise UsageError("cannot resolve repo from git rev-parse")
    repo = Path(lines[0]).resolve().parent
    return Ctx(repo, Path(lines[1]).resolve() != repo, dry)
