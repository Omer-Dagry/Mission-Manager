"""mm prune: delete local + remote branches of merged mission PRs.

Safety: only branches shaped like mission branches (<type>/<KEY>-…), never base/default, never a branch checked
out in any worktree or owned by a live mission, and only when the branch tip equals the merged PR's head sha
(a branch that moved on since the merge is left alone).
"""
import json
import re

from . import run
from . import state as S
from .manager import git
from .out import MMError, emit, short, sub

MISSION_BRANCH = re.compile(r"^(feat|fix|refactor|test|build|ci|docs|perf|chore)/[A-Za-z][A-Za-z0-9]*-\d+")


def merged_prs(limit):
    r = run.run(["gh", "pr", "list", "--state", "merged", "--limit", str(limit), "--json",
                 "number,headRefName,headRefOid,baseRefName"], timeout=120)
    if not r.ok:
        raise MMError(f"gh pr list failed: {short(r.err or r.out, 200)}")
    return json.loads(r.out or "[]")


def local_heads(ctx):
    r = git(ctx, "for-each-ref", "refs/heads", "--format=%(refname:short) %(objectname)")
    return dict(l.split(" ", 1) for l in r.out.splitlines() if " " in l) if r.ok else {}


def remote_heads(ctx):
    r = git(ctx, "ls-remote", "--heads", "origin")
    out = {}
    for line in (r.out.splitlines() if r.ok else []):
        sha, _, ref = line.partition("\t")
        out[ref.removeprefix("refs/heads/")] = sha
    return out


def checked_out(ctx):
    r = git(ctx, "worktree", "list", "--porcelain")
    prefix = "branch refs/heads/"
    return {l[len(prefix):] for l in r.out.splitlines() if l.startswith(prefix)} if r.ok else set()


def cmd_prune(ctx, args):
    ctx.require_manager("prune")
    protected = checked_out(ctx)
    if ctx.state_path.exists():
        st = S.load(ctx)
        protected |= {m["branch"] for m in st.get("missions", []) if m.get("branch")}
        protected.add(st["config"].get("baseBranch", ""))
    prs = merged_prs(args.limit)
    local, remote = local_heads(ctx), remote_heads(ctx)
    gone_local = gone_remote = 0
    for pr in prs:
        name, sha = pr["headRefName"], pr["headRefOid"]
        if not MISSION_BRANCH.match(name) or name in protected or name == pr.get("baseRefName"):
            continue
        if not args.remote_only and local.get(name) == sha:
            r = ctx.act(f"git branch -D {name}", git, ctx, "branch", "-D", name)
            if r is not None and not r.ok:
                emit("WARN", f"local {name}: {short(r.err, 160)}")
            else:
                gone_local += 1
                sub(f"local  {name} (PR #{pr['number']})")
        if not args.local_only and remote.get(name) == sha:
            r = ctx.act(f"git push origin --delete {name}", git, ctx, "push", "origin", "--delete", name)
            if r is not None and not r.ok:
                emit("WARN", f"remote {name}: {short(r.err, 160)}")
            else:
                gone_remote += 1
                sub(f"remote {name} (PR #{pr['number']})")
    emit("OK", f"pruned {gone_local} local, {gone_remote} remote branches of merged PRs"
               + (" (dry run: nothing deleted)" if ctx.dry else ""))
    return 0
