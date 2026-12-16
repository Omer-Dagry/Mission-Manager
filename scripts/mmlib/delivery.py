"""Worker delivery commands that bundle several steps: commit, pr, rebase."""
import argparse
import re

from . import jira, l10n, run
from . import state as S
from .fsio import write_atomic
from .out import MMError, UsageError, emit, short, sub
from .worker import (cmd_review_comment, cmd_test, do_request, load_review, mission_ctx, require_worktree,
                     save_review, shell_cmd, tagged, write_hb)

CONVENTIONAL = re.compile(r"^(feat|fix|refactor|test|build|ci|docs|perf|chore)(\([\w./,\-]+\))?!?: \S.*$")


def git_out(*args, timeout=120):
    r = run.run(["git", *args], timeout=timeout)
    return r, r.out.strip()


# ---------- commit ----------

def cmd_commit(ctx, args):
    """Conventional commit with `Refs: KEY` + trailers appended. Paths after `--` are staged first."""
    require_worktree(ctx, args.key)
    st, m, _ = mission_ctx(ctx, args.key)
    if not CONVENTIONAL.match(args.message):
        raise UsageError("message must be `type(scope): description`, type in feat|fix|refactor|test|build|ci|docs|perf|chore")
    if args.command:
        r = run.run(["git", "add", "--", *args.command])
        if not r.ok:
            raise MMError(f"git add failed: {short(r.err, 200)}")
    staged, out = git_out("diff", "--cached", "--name-only")
    if not staged.ok or not out:
        raise MMError("nothing staged: pass paths after `--` or git add first")
    footer = "\n".join([f"Refs: {m.get('jira') or args.key}", *args.trailer])
    cmd = ["git", "commit", "-m", args.message, *(["-m", args.body] if args.body else []), "-m", footer]
    write_hb(ctx, args.key, "committing")
    r = run.run(cmd, timeout=300)
    if not r.ok:
        raise MMError(f"git commit failed: {short(r.err or r.out, 240)}")
    _, sha = git_out("rev-parse", "--short", "HEAD")
    emit("OK", f"{sha} {args.message} ({len(out.splitlines())} files)")
    return 0


# ---------- pr ----------

def linkify(body, key, site):
    """Body starts with the clickable Jira line; every other bare ticket key becomes a Markdown link."""
    if not site:
        return body
    # only this project's keys: other `ABC-123` shapes (UTF-8, ISO-8601) stay plain text
    bare = re.compile(r"(?<![\[\w/\-])(%s-\d+)(?![\w\]\-])" % re.escape(key.rsplit("-", 1)[0]))
    body = bare.sub(lambda mt: f"[{mt.group(1)}]({site}/browse/{mt.group(1)})", body or "")
    if not body.lstrip().startswith("Jira:"):
        body = f"Jira: [{key}]({site}/browse/{key})\n\n{body}"
    return body


def cmd_pr(ctx, args):
    """push branch → gh pr create (ticket links built in) → tests-status comment → Jira review stage → review request."""
    require_worktree(ctx, args.key)
    st, m, _ = mission_ctx(ctx, args.key)
    cfg = st["config"]
    if cfg.get("delivery") != "pr":
        raise UsageError("delivery is push: use mm push")
    base, key = m.get("base") or cfg["baseBranch"], args.key
    _, branch = git_out("branch", "--show-current")
    if not branch:
        raise MMError("detached HEAD: switch to the mission branch first")
    if branch == base:
        raise MMError(f"on base branch {base}; mission work belongs on its own branch")
    site = jira.jira_cfg(st).get("siteUrl")
    title = args.title if key in args.title else f"{key}: {args.title}"
    body = args.body if args.body is not None else (open(args.body_file, encoding="utf-8").read() if args.body_file else "")
    tests = args.tests or ""
    if tests.strip() and S.PAUSED_NOTE not in tests and not re.search(r"(?im)^#{1,6}\s*how verified\b", body):
        # reviewers read test evidence from this exact section of the description
        body = (body.rstrip() + "\n\n" if body.strip() else "") + f"## How verified\n\n{tests.strip()}"
    if S.tests_paused(ctx):  # owner paused tests: say so in body + tests comment, never claim a run
        if S.PAUSED_NOTE not in tests:
            tests = (tests.rstrip() + "\n\n" if tests.strip() else "") + S.PAUSED_NOTE
        if S.PAUSED_NOTE not in body:
            body = (body.rstrip() + "\n\n" if body.strip() else "") + S.PAUSED_NOTE
    elif not tests.strip():
        raise UsageError("--tests required (per suite: command, PASS/FAIL, counts); optional only while tests are paused")
    body = linkify(body, m.get("jira") or key, site)
    if ctx.dry:
        emit("DRY", f"git push -u origin {branch}; gh pr create --base {base} --head {branch} --title {title!r}")
        sub(body.splitlines()[0] if body else "")
        return 0
    write_hb(ctx, key, "committing")
    r = run.run(["git", "push", "-u", "origin", branch], timeout=300)
    if not r.ok:
        raise MMError(f"git push failed: {short(r.err or r.out, 240)}")
    view = run.run(["gh", "pr", "view", branch, "--json", "number,url,state"], timeout=60)
    num = url = None
    if view.ok:
        import json
        data = json.loads(view.out or "{}")
        if data.get("state") == "OPEN":
            num, url = data["number"], data["url"]
            emit("OK", f"PR already open: {url}")
    if num is None:
        body_file = ctx.p("logs", f"{key}-pr-body.md")
        write_atomic(body_file, body)
        r = run.run(["gh", "pr", "create", "--base", base, "--head", branch, "--title", title,
                     "--body-file", str(body_file)], timeout=120)
        if not r.ok:
            raise MMError(f"gh pr create failed: {short(r.err or r.out, 240)}")
        url = next((l.strip() for l in reversed(r.out.splitlines()) if "/pull/" in l), "")
        mt = re.search(r"/pull/(\d+)", url)
        if not mt:
            raise MMError(f"cannot read PR number from gh output: {short(r.out, 160)}")
        num = int(mt.group(1))
        emit("OK", f"PR #{num} {url}")
    tag = cfg["review"]["selfTag"]
    c = run.run(["gh", "pr", "comment", str(num), "--body", tagged(tag, f"Tests status:\n\n{tests}")], timeout=60)
    if c.ok:
        emit("OK", f"tests status commented on PR #{num}")
    else:  # comment never blocks delivery
        emit("WARN", f"tests comment failed: {short(c.err or c.out, 200)} → note in report NOTES")
    rv = load_review(ctx, key)
    rv["url"] = url
    save_review(ctx, key, rv)
    try:  # Jira never blocks delivery
        line = jira.apply(ctx, st, m, "review", pr=url, comment=rv.get("jiraComment") != url)
        if line:
            rv = load_review(ctx, key)
            rv["jiraComment"] = url
            save_review(ctx, key, rv)
            emit("OK", line)
    except MMError as e:
        emit("WARN", f"{e} → note in report NOTES")
    return 0 if do_request(ctx, key, num, args.level) else 1


# ---------- rebase ----------

def cmd_rebase(ctx, args):
    """fetch → rebase onto origin/<base> (configured conflict resolver) → analyze → tests vs baseline →
    if a PR is open and the head moved: force-with-lease push, PR comment, new review request."""
    require_worktree(ctx, args.key)
    st, m, _ = mission_ctx(ctx, args.key)
    cfg, key = st["config"], args.key
    base = m.get("base") or cfg["baseBranch"]
    _, branch = git_out("branch", "--show-current")
    write_hb(ctx, key, "committing")
    r = run.run(["git", "fetch", "origin", base], timeout=300)
    if not r.ok:
        raise MMError(f"git fetch failed: {short(r.err, 200)}")
    _, before = git_out("rev-parse", "HEAD")
    r = run.run(["git", "rebase", f"origin/{base}"], timeout=600)
    if not r.ok:
        if not l10n.rebase_in_progress():
            raise MMError(f"git rebase failed: {short(r.err or r.out, 240)}")
        resolved = (cfg.get("conflictResolver") == "flutter-l10n"
                    and l10n.cmd_l10n_resolve(ctx, argparse.Namespace(key=key, quiet=True)) == 0)
        if not resolved:
            run.run(["git", "rebase", "--abort"])
            emit("ESCALATE", "conflict not mechanical (rebase aborted) → mm report --status needs_decision")
            return 1
    _, after = git_out("rev-parse", "HEAD")
    moved = before != after
    emit("OK", f"rebased onto origin/{base}" + (f" ({before[:7]} → {after[:7]})" if moved else " (already up to date)"))

    if S.tests_paused(ctx):  # owner paused tests: rebase only; no analyze, no tests (deferred), delivery continues
        emit("SKIP", "analyze + tests: paused by the repo owner (deferred; run nothing else either)")
    else:
        analyze = cfg.get("analyzeCommand")
        if analyze:
            ar = run.run(shell_cmd(analyze), timeout=1800)
            if not ar.ok:
                emit("FAIL", f"analyze: {short(ar.out or ar.err, 300)}")
                return 1
            emit("PASS", "analyze")
        targs = argparse.Namespace(key=key, baseline=False, compare=True, command=[])
        if cmd_test(ctx, targs) != 0 and not getattr(targs, "same_as_baseline", False):
            return 1
    rv = load_review(ctx, key)
    pr = rv.get("pr")
    if not (pr and moved) or args.no_push:
        emit("NEXT", f"mm pr {key} --title … --body …" if not pr else f"head unchanged: nothing to push for PR #{pr}")
        return 0
    r = run.run(["git", "push", "--force-with-lease", "origin", f"HEAD:refs/heads/{branch}"], timeout=300)
    if not r.ok:
        raise MMError(f"force-with-lease push failed: {short(r.err or r.out, 240)}")
    cmd_review_comment(ctx, argparse.Namespace(key=key, text=args.reason or f"rebased onto origin/{base}; earlier approval void."))
    return 0 if do_request(ctx, key, pr) else 1
