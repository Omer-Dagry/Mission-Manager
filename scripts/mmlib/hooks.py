"""Per-lane-worktree git hooks. Provider-neutral replacement for a per-agent command blocklist.

The lane worktree gets its own core.hooksPath (needs extensions.worktreeConfig), so the main checkout is
untouched. Existing repo hooks keep running: each gets a shim, and pre-push chains after the guard.
With delivery = push it also refuses a base-branch push of a commit without a test proof (see proof.py).
The guard only sees pushes; it cannot stop local commands, and `git push --no-verify` skips it.

Also runnable as the hook itself: python hooks.py <base> <delivery> <tested-dir> <original-pre-push|-> <remote> <url>
"""
import os
import shlex
import subprocess
import sys
from pathlib import Path

ZERO = "0" * 40
MARK = "# mm-hook-shim"


def _sh(path):
    return shlex.quote(str(path).replace("\\", "/"))


def verdict(base, delivery, branch, lines, is_ancestor, proven=lambda sha: False):
    """lines = pre-push stdin rows `local_ref local_sha remote_ref remote_sha`. Returns refusal text or None."""
    for line in lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        _, local_sha, remote_ref, remote_sha = parts
        name = remote_ref.removeprefix("refs/heads/")
        if local_sha == ZERO:
            return f"deleting {remote_ref} is not allowed from a worker worktree"
        if delivery == "pr" and name == base:
            return f"pushing to base branch {base} is not allowed (delivery = pr)"
        rewrite = remote_sha != ZERO and not is_ancestor(remote_sha, local_sha)
        if rewrite and (name == base or name != branch):
            return f"non-fast-forward push to {name} is not allowed (only your own checked-out branch)"
        if name == base and not proven(local_sha):
            return f"{local_sha[:7]} is not proven: the full test command has not passed on it (run mm test)"
    return None


def main(argv):
    base, delivery, tested, original, *rest = argv
    data = sys.stdin.read()

    def git(*args):
        return subprocess.run(["git", *args], capture_output=True, text=True)

    branch = git("branch", "--show-current").stdout.strip()
    why = verdict(base, delivery, branch, data.splitlines(),
                  lambda old, new: git("merge-base", "--is-ancestor", old, new).returncode == 0,
                  lambda sha: (Path(tested) / sha).exists())
    if why:
        sys.stderr.write(f"mm pre-push guard: {why}\n")
        return 1
    if original != "-":
        return subprocess.run(["sh", original, *rest], input=data, text=True).returncode
    return 0


def install(git, hooks_dir, worktree, base, delivery, tested):
    """git(*args) -> Result. Write hooks_dir and point the worktree's core.hooksPath at it.
    Returns an error text, or None."""
    r = git("config", "extensions.worktreeConfig", "true")
    if not r.ok:
        return f"git config extensions.worktreeConfig: {r.err.strip()}"
    # What the repo would run without us: ignore any worktree-level override we wrote earlier.
    r = git("-C", worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = Path(r.out.strip()) if r.ok and r.out.strip() else None
    shared = git("config", "--local", "--get", "core.hooksPath")
    if shared.ok and shared.out.strip():
        original_dir = Path(shared.out.strip())
        if not original_dir.is_absolute():
            original_dir = Path(worktree) / original_dir
    else:
        original_dir = common / "hooks" if common else None
    hooks_dir = Path(hooks_dir)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    originals = {}
    if original_dir and original_dir.is_dir() and original_dir.resolve() != hooks_dir.resolve():
        originals = {f.name: f for f in original_dir.iterdir() if f.is_file() and f.suffix != ".sample"}
    for name, src in originals.items():
        if name != "pre-push":
            _write(hooks_dir / name, f'#!/bin/sh\n{MARK}\nexec sh {_sh(src)} "$@"\n')
    chain = _sh(originals["pre-push"]) if "pre-push" in originals else "-"
    _write(hooks_dir / "pre-push",
           f'#!/bin/sh\n{MARK}\nexec {_sh(sys.executable)} {_sh(Path(__file__).resolve())} '
           f'{shlex.quote(base)} {shlex.quote(delivery)} {_sh(tested)} {chain} "$@"\n')
    r = git("-C", worktree, "config", "--worktree", "core.hooksPath", str(hooks_dir).replace("\\", "/"))
    return None if r.ok else f"git config --worktree core.hooksPath: {r.err.strip()}"


def _write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.chmod(path, 0o755)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
