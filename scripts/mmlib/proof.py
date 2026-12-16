"""Test proof: a commit reaches the base branch only if the full config.testCommand passed on exactly that commit.

`mm test` writes .missions/tested/<sha> (one file per commit, so parallel lanes never race). mm push,
mm review merge, a `merged` report and the pre-push hook require it.

A run proves its commit when all of this holds: it ran the full configured command; the tree was clean before it
(untracked files included); HEAD and tracked files did not change during it; and it passed, or failed only the way
the base branch already fails (see tolerated()).
"""
import json

from . import clock, run
from .fsio import load_json, write_atomic
from .out import MMError


def path(ctx, sha):
    return ctx.p("tested", sha)


def passed(ctx, sha):
    return bool(sha) and path(ctx, sha).exists()


def require(ctx, sha, key):
    if not passed(ctx, sha):
        raise MMError(f"refusing to deliver {sha[:7] or '(unknown commit)'}: the full test command has not passed on "
                      f"exactly this commit → commit everything, then mm test {key} --compare (no focused command). "
                      f"Tests that cannot run or keep failing → mm report {key} --status failed|needs_decision")


def head():
    r = run.run(["git", "rev-parse", "HEAD"], timeout=60)
    return r.out.strip() if r.ok else ""


def dirty(untracked=True):
    """Changed paths as `git status --porcelain` lines; unknown (git failed) counts as dirty."""
    args = ["git", "status", "--porcelain"] + ([] if untracked else ["--untracked-files=no"])
    r = run.run(args, timeout=120)
    return [l for l in r.out.splitlines() if l.strip()] if r.ok else ["git status failed"]


def snapshot():
    """State of the checkout before a run."""
    return {"sha": head(), "dirty": dirty()}


def changed_during_run(before):
    """Why the run cannot be tied to the commit it started on, or None."""
    if not before["sha"]:
        return "cannot read HEAD"
    if before["dirty"]:
        return f"uncommitted files when the run started: {', '.join(before['dirty'][:5])}"
    if head() != before["sha"]:
        return "HEAD moved during the run"
    modified = dirty(untracked=False)
    if modified:
        return f"the run left tracked files modified: {', '.join(modified[:5])}"
    return None


def baseline_info(before):
    """Extra fields stored in a mission baseline, used to decide later whether it may excuse failures."""
    return {"sha": before["sha"], "clean": not changed_during_run(before)}


def tolerated(ctx, key, base_branch, code, names, stopped_early=False):
    """(True, None) when a failing run fails only the way the unchanged base branch does, else (False, why)."""
    base_path = ctx.p("status", f"{key}.baseline.json")
    if not base_path.exists():
        return False, "the run failed and there is no baseline"
    base = load_json(base_path)
    if not names:
        return False, "the run failed without naming a failing test (the run itself broke)"
    if stopped_early:  # config.testStoppedEarlyRegex matched the output
        return False, "the run stopped early, so later stages never ran: nothing excuses that"
    new = sorted(set(names) - set(base.get("failing", [])))
    if new:
        return False, f"new failures: {', '.join(new[:5])}"
    if base.get("code") != code:
        return False, f"exit code {code} differs from the baseline's {base.get('code')}"
    sha = base.get("sha")
    if not (sha and base.get("clean")
            and run.run(["git", "merge-base", "--is-ancestor", sha, f"origin/{base_branch}"], timeout=60).ok):
        return False, (f"the baseline was not taken on a clean commit of origin/{base_branch}, so it excuses nothing")
    return True, None


def record(ctx, sha, key, command, how):
    write_atomic(path(ctx, sha), json.dumps({"mission": key, "command": command, "how": how, "at": clock.iso()}) + "\n")


def forget(ctx, sha):
    if sha:
        path(ctx, sha).unlink(missing_ok=True)
