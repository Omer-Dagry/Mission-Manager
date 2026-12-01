"""mm: Mission Manager helper CLI. Short tagged output; commands in ../reference.md."""
import sys

if sys.version_info < (3, 11):
    sys.stderr.write("ERR mm.py needs Python 3.11+\n")
    sys.exit(2)

import argparse
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mmlib import clock, delivery, dispatch, intake, jira, l10n, manager, paths, prune, tick, worker  # noqa: E402
from mmlib.fsio import write_atomic  # noqa: E402
from mmlib.out import MMError, emit, setup_utf8  # noqa: E402


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=argparse.SUPPRESS, help="main repo path (default: from git)")
    common.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                        help="print planned changes, change nothing")
    p = argparse.ArgumentParser(prog="mm", parents=[common])
    sp = p.add_subparsers(dest="cmd", required=True)

    c = sp.add_parser("init", parents=[common], help="write state.json from an approved intake plan")
    c.add_argument("--plan", required=True)
    c.set_defaults(fn=manager.cmd_init)

    c = sp.add_parser("add", parents=[common], help="append a plan's missions/lanes to a running state")
    c.add_argument("--plan", required=True)
    c.set_defaults(fn=manager.cmd_add)

    c = sp.add_parser("status", parents=[common], help="slots, lanes, heartbeats, sessions")
    c.add_argument("--reconcile", action="store_true", help="also mark lost sessions orphaned")
    c.set_defaults(fn=manager.cmd_status)

    c = sp.add_parser("watch", parents=[common], help="manager watcher: exit on new report or timeout")
    c.add_argument("--timeout", type=int, default=600)
    c.add_argument("--interval", type=int, default=10)
    c.add_argument("--ingest", action="store_true", help="on REPORT, also apply the reports")
    c.add_argument("--tick", action="store_true", help="on REPORT or TIMEOUT, run the whole wake-up (mm tick)")
    c.set_defaults(fn=manager.cmd_watch)

    c = sp.add_parser("tick", parents=[common], help="one wake-up: scrub, reconcile, ingest, dispatch all ready lanes")
    c.add_argument("--no-dispatch", action="store_true", help="stop after ingest")
    c.set_defaults(fn=tick.cmd_tick)

    c = sp.add_parser("intake", parents=[common], help="Jira tickets → draft plan (lanes from links, blockers, goals)")
    c.add_argument("--project", help="default JQL: unassigned/mine, To Do, no epics")
    c.add_argument("--jql")
    c.add_argument("--keys", action="append", help="explicit keys, comma list, repeatable")
    c.add_argument("--base", help="base branch (default: checked-out branch of the main checkout)")
    c.add_argument("--delivery", choices=["pr", "push"])
    c.add_argument("--max-sessions", type=int)
    c.add_argument("--test-command")
    c.add_argument("--out", help="plan path (default .missions/plan.draft.json)")
    c.add_argument("--no-review", action="store_true",
                   help="skip the headless sonnet session that verifies models + areas + same-lane groups")
    c.set_defaults(fn=intake.cmd_intake)

    c = sp.add_parser("prune", parents=[common], help="delete local + remote branches of merged mission PRs")
    c.add_argument("--limit", type=int, default=300, help="merged PRs to inspect")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--local-only", action="store_true")
    g.add_argument("--remote-only", action="store_true")
    c.set_defaults(fn=prune.cmd_prune)

    c = sp.add_parser("ingest", parents=[common], help="apply every pending final report")
    c.set_defaults(fn=manager.cmd_ingest)

    c = sp.add_parser("nudge", parents=[common], help="rebase-nudge lanes whose PR conflicts")
    c.add_argument("--merged", help="key that just merged (event reason)")
    c.set_defaults(fn=manager.cmd_nudge)

    c = sp.add_parser("scrub", parents=[common], help="archive finished missions/lanes and their files")
    c.set_defaults(fn=manager.cmd_scrub)

    c = sp.add_parser("drain", parents=[common], help="goodnight: on | off | status | finish")
    c.add_argument("action", choices=["on", "off", "status", "finish"])
    c.set_defaults(fn=manager.cmd_drain)

    c = sp.add_parser("next", parents=[common], help="dispatchable lanes + reuse decision")
    c.set_defaults(fn=dispatch.cmd_next)

    c = sp.add_parser("reuse", parents=[common], help="reuse rule for KEY in its lane")
    c.add_argument("key")
    c.add_argument("--lane")
    c.set_defaults(fn=dispatch.cmd_reuse)

    c = sp.add_parser("prompt", parents=[common], help="render a worker prompt to .missions/prompts/")
    c.add_argument("key")
    c.add_argument("--kind", default="new", choices=list(dispatch.KINDS))
    c.add_argument("--answer")
    c.set_defaults(fn=dispatch.cmd_prompt)

    c = sp.add_parser("dispatch", parents=[common], help="worktree + session + prompt + launch + record")
    c.add_argument("key")
    c.add_argument("--branch", help="override <type>/<KEY>-<kebab-title>")
    c.add_argument("--force", action="store_true", help="skip readiness/slot/overlap/draining checks")
    c.set_defaults(fn=dispatch.cmd_dispatch)

    c = sp.add_parser("resume", parents=[common], help="resume a worker: retry | decision | limit | stuck")
    c.add_argument("key")
    c.add_argument("--kind", required=True, choices=list(dispatch.RESUME_FROM))
    c.add_argument("--answer", help="user's decision (kind decision)")
    c.set_defaults(fn=dispatch.cmd_resume)

    c = sp.add_parser("record", parents=[common], help="record a dispatch (or --resumed) of KEY")
    c.add_argument("key")
    c.add_argument("--session", help="short id from claude --bg")
    c.add_argument("--uuid")
    c.add_argument("--model")
    c.add_argument("--branch")
    c.add_argument("--worktree")
    c.add_argument("--retired", choices=list(manager.RETIRE_REASONS),
                   help="why the lane's previous session was retired")
    c.add_argument("--resumed", action="store_true", help="worker resumed after decision/limit/failure")
    c.add_argument("--force", action="store_true", help="skip readiness/slot/draining checks")
    c.set_defaults(fn=manager.cmd_record)

    c = sp.add_parser("set", parents=[common], help="change mission fields: KEY field=value ...")
    c.add_argument("key")
    c.add_argument("pairs", nargs="+")
    c.add_argument("--unblock-dependents", action="store_true",
                   help="with status=abandoned: treat KEY as done for its dependents")
    c.set_defaults(fn=manager.cmd_set)

    c = sp.add_parser("move", parents=[common], help="move pending missions to another lane: KEY... --lane ID")
    c.add_argument("keys", nargs="+")
    c.add_argument("--lane", required=True)
    c.add_argument("--new", action="store_true", help="create the lane")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--first", action="store_true", help="front of queue (after any in-flight mission)")
    g.add_argument("--after", help="insert after this queued mission")
    c.set_defaults(fn=manager.cmd_move)

    c = sp.add_parser("config", parents=[common], help="change config: dotted.key=value ...")
    c.add_argument("pairs", nargs="*")
    c.add_argument("--unset", action="append")
    c.set_defaults(fn=manager.cmd_config)

    # ----- worker commands -----
    c = sp.add_parser("hb", parents=[common], help="worker heartbeat: KEY PHASE [PR]")
    c.add_argument("key")
    c.add_argument("phase", choices=list(worker.PHASES))
    c.add_argument("pr", nargs="?", type=int)
    c.set_defaults(fn=worker.cmd_hb)

    c = sp.add_parser("test", parents=[common], help="run tests under the test lock; short summary")
    c.add_argument("key")
    c.add_argument("--baseline", action="store_true", help="store the failing-test set")
    c.add_argument("--compare", action="store_true", help="compare failures with the stored baseline")
    c.add_argument("--emulator", dest="emulator", action="store_true", default=None,
                   help="force an emulator run: emulator lock + ensure + timeout (default: detected from the command)")
    c.add_argument("--no-emulator", dest="emulator", action="store_false",
                   help="force a no-emulator run (no emulator lock, no-emulator timeout)")
    c.add_argument("--timeout-min", type=int, default=None, help="run wall-clock limit in minutes (0 = none)")
    c.add_argument("--no-isolate", action="store_true",
                   help="do not append -PortOffset/-ProjectName to a run_all_tests command")
    c.set_defaults(fn=worker.cmd_test, command=[])  # `-- <command>` split off in main()

    c = sp.add_parser("emulator", parents=[common],
                      help="ensure the ONE emulator is booted (boots it only if no emulator process exists)")
    c.add_argument("action", choices=["ensure", "reap"],
                   help="reap: internal idle-close watcher for an mm-booted emulator (started by ensure)")
    c.add_argument("--key", help="mission key (lock holder name; default: manager)")
    c.set_defaults(fn=worker.cmd_emulator)

    rv = sp.add_parser("review", parents=[common], help="PR review loop (worker)")
    rsp = rv.add_subparsers(dest="rcmd", required=True)
    c = rsp.add_parser("trigger", parents=[common], help="POST to t3code hook, record sha/time (--wait: then wait)")
    c.add_argument("key")
    c.add_argument("pr", nargs="?", type=int, help="PR number (default: the recorded PR; must match it)")
    c.add_argument("--wait", action="store_true", help="then run the worker watcher (run in background)")
    c.add_argument("--timeout", type=int, default=600)
    c.add_argument("--interval", type=int, default=10)
    c.set_defaults(fn=worker.cmd_review_trigger)
    c = rsp.add_parser("wait", parents=[common], help="worker watcher (run in background)")
    c.add_argument("key")
    c.add_argument("--timeout", type=int, default=600)
    c.add_argument("--interval", type=int, default=10)
    c.set_defaults(fn=worker.cmd_review_wait)
    c = rsp.add_parser("check", parents=[common], help="read PR once, judge approval/changes")
    c.add_argument("key")
    c.set_defaults(fn=worker.cmd_review_check)
    c = rsp.add_parser("reply", parents=[common], help="reply to review threads (several at once, or --batch)")
    c.add_argument("key")
    c.add_argument("threads", nargs="*", help="thread ids sharing one reply text")
    c.add_argument("--fixed", metavar="TEXT", help="reply + resolve")
    c.add_argument("--declined", metavar="TEXT", help="reply, leave open")
    c.add_argument("--batch", metavar="FILE", help='JSON [{"thread": id, "fixed"|"declined": text}, ...]')
    c.set_defaults(fn=worker.cmd_review_reply)
    c = rsp.add_parser("comment", parents=[common], help="PR comment with selfTag")
    c.add_argument("key")
    c.add_argument("text")
    c.set_defaults(fn=worker.cmd_review_comment)
    c = rsp.add_parser("merge", parents=[common], help="merge only if APPROVED; --summary also writes the final report")
    c.add_argument("key")
    c.add_argument("--summary", help="one line for later missions; given -> final report written too")
    c.add_argument("--areas", action="append", help="comma list, repeatable")
    c.add_argument("--tests")
    c.add_argument("--notes")
    c.set_defaults(fn=worker.cmd_review_merge)

    c = sp.add_parser("l10n-resolve", parents=[common], help="auto-fix ARB/gen-l10n-only conflicts in a stopped rebase")
    c.add_argument("key")
    c.set_defaults(fn=l10n.cmd_l10n_resolve)

    c = sp.add_parser("push", parents=[common], help="delivery=push: push HEAD to base, remember the old base sha")
    c.add_argument("key")
    c.set_defaults(fn=worker.cmd_push)

    c = sp.add_parser("commit", parents=[common], help="conventional commit + Refs footer: [-- paths to stage]")
    c.add_argument("key")
    c.add_argument("-m", "--message", required=True, help="type(scope): description")
    c.add_argument("-b", "--body")
    c.add_argument("--trailer", action="append", default=[], help="extra footer line, e.g. the attribution trailer")
    c.set_defaults(fn=delivery.cmd_commit, command=[])

    c = sp.add_parser("pr", parents=[common], help="push branch, open PR (Jira links built in), trigger review, Jira review stage")
    c.add_argument("key")
    c.add_argument("--title", required=True)
    g = c.add_mutually_exclusive_group()
    g.add_argument("--body")
    g.add_argument("--body-file")
    c.add_argument("--tests", help="tests status text, posted as a PR comment (what ran, result); required unless "
                                   "tests are paused (.missions/tests-paused)")
    c.add_argument("--wait", action="store_true", help="then run the review watcher (run in background)")
    c.add_argument("--timeout", type=int, default=600)
    c.add_argument("--interval", type=int, default=10)
    c.set_defaults(fn=delivery.cmd_pr)

    c = sp.add_parser("rebase", parents=[common], help="fetch+rebase (l10n auto-resolve), analyze, tests vs baseline (both skipped while tests paused), re-push+re-trigger if PR open")
    c.add_argument("key")
    c.add_argument("--reason", help="PR comment text after a force-push")
    c.add_argument("--no-push", action="store_true")
    c.set_defaults(fn=delivery.cmd_rebase)

    c = sp.add_parser("jira", parents=[common], help="own ticket via acli: start | review | done")
    c.add_argument("key")
    c.add_argument("stage", choices=list(jira.STAGES))
    c.add_argument("--pr", help="PR url for the review comment (default: from mm review trigger)")
    c.set_defaults(fn=worker.cmd_jira)

    c = sp.add_parser("report", parents=[common], help="write the final report (COMMITS/FILES from git)")
    c.add_argument("key")
    c.add_argument("--status", required=True, choices=["merged", "failed", "needs_decision", "partial", "awaiting_tests"])
    c.add_argument("--summary")
    c.add_argument("--areas", action="append", help="comma list, repeatable")
    c.add_argument("--tests")
    c.add_argument("--notes")
    c.add_argument("--question")
    c.add_argument("--base-sha", help="push mode: origin/<base> sha taken before the push")
    c.set_defaults(fn=worker.cmd_report)

    c = sp.add_parser("migrate", parents=[common], help="upgrade .missions/ to schema v2 (idempotent)")
    c.set_defaults(fn=manager.cmd_migrate)
    return p


def main(argv=None):
    setup_utf8()
    argv = list(sys.argv[1:] if argv is None else argv)
    rest = []
    if "--" in argv:  # `mm test KEY [flags] -- <command ...>`
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1:]
    args = build_parser().parse_args(argv)
    if rest:
        if not hasattr(args, "command"):
            emit("ERR", "`--` only valid for mm test")
            return 2
        args.command = rest
    ctx = None
    try:
        ctx = paths.discover(getattr(args, "repo", None), dry=getattr(args, "dry_run", False))
        return args.fn(ctx, args) or 0
    except MMError as e:
        emit("ERR", str(e))
        return e.code
    except KeyboardInterrupt:
        emit("ERR", "interrupted")
        return 130
    except Exception as e:  # keep tracebacks out of the model's context
        where = ""
        if ctx is not None and ctx.missions.is_dir():
            path = ctx.p("logs", f"mm-crash-{clock.stamp()}.txt")
            try:
                write_atomic(path, traceback.format_exc())
                where = f" (traceback: .missions/logs/{path.name})"
            except OSError:
                pass
        emit("ERR", f"internal {type(e).__name__}: {e}{where}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
