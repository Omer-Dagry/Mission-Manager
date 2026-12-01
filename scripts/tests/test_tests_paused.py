"""Tests-paused delivery mode (.missions/tests-paused): skip tests, deliver to awaiting_tests, never merge."""
import json
import os
import unittest

from helpers import MERGED_REPORT, lane, mission
from mmlib import reports, worker
from mmlib import state as S
from mmlib.run import Result
from test_dispatch import SONNET, DispatchTest
from test_worker import HEAD, URL, WorkerTest, comment, thread

AWAITING_REPORT = """STATUS: awaiting_tests
PR: https://github.com/o/r/pull/{pr}
ROUNDS: 2
COMMITS:
abc1234 feat(x): one
FILES:
backend/a.cs
AREAS:
{areas}
TESTS: Tests not run: paused by the repo owner; the full test run is deferred.
SUMMARY: did {key}
NOTES: all findings fixed except tests not run (deferred by owner)
"""


def pause(t):
    t.p("tests-paused").write_text("paused by owner\n", encoding="utf-8")


class PausedWorker(WorkerTest):
    def setUp(self):
        super().setUp()
        pause(self)
        worker._post = lambda url, payload, timeout=30: (self.posts.append(payload), (200, "ok"))[1]

    def shell_calls(self):
        return [c for c in self.fake.calls if c[0] in ("bash", "cmd", "pwsh")]

    def test_mm_test_skips_and_never_fails_or_writes_baseline(self):
        code, out = self.mm("test", "A-1", "--baseline", "--", "dotnet", "test")
        self.assertEqual(code, 0, out)
        self.assertIn("SKIP tests paused by the repo owner: nothing run", out)
        self.assertIn("Do not run tests any other way; continue delivery", out)
        self.assertIn("--status awaiting_tests", out)
        self.assertIn("Never merge", out)
        self.assertEqual(self.shell_calls(), [])
        self.assertFalse(self.p("status", "A-1.baseline.json").exists())
        self.assertEqual(list(self.p("locks").glob("*.lock")), [])

    def test_rebase_skips_analyze_and_tests_then_pushes_and_retriggers(self):
        st = self.state()
        st["config"]["analyzeCommand"] = "flutter analyze"
        self.write_state(st)
        self.p("status", "A-1.baseline.json").write_text(json.dumps({"failing": ["t1"], "code": 1}), encoding="utf-8")
        self.review_json()
        self.fake.on(["git", "branch", "--show-current"], Result(0, "feat/A-1\n"))
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, "aaaaaaa\n"), Result(0, "bbbbbbb\n"))
        code, out = self.mm("rebase", "A-1", "--reason", "A-0 merged")
        self.assertEqual(code, 0, out)
        self.assertIn("SKIP analyze + tests: paused", out)
        self.assertEqual(self.shell_calls(), [])
        self.assertEqual(self.fake.called("git", "push")[0][:3], ["git", "push", "--force-with-lease"])
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(self.p("status", "A-1.baseline.json").exists())  # baseline untouched

    def pr_setup(self):
        self.fake.on(["git", "branch", "--show-current"], Result(0, "feat/A-1\n"))
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, HEAD + "\n"))
        self.fake.on(["gh", "pr", "view"], Result(1, "", "no pull requests found"))
        self.fake.on(["gh", "pr", "create"], Result(0, f"{URL}\n"))

    def pr_body(self):
        create = self.fake.called("gh", "pr", "create")[0]
        with open(create[create.index("--body-file") + 1], encoding="utf-8") as f:
            return f.read()

    def test_pr_tests_optional_and_note_in_body_and_comment(self):
        self.pr_setup()
        code, out = self.mm("pr", "A-1", "--title", "Add retry", "--body", "What changed.")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.pr_body().rstrip().endswith(S.PAUSED_NOTE))
        self.assertIn(S.PAUSED_NOTE, self.fake.called("gh", "pr", "comment")[0][-1])
        self.assertEqual(self.posts[0]["pr"], 14)  # review still triggered

    def test_pr_tests_text_kept_and_note_not_duplicated(self):
        self.pr_setup()
        code, out = self.mm("pr", "A-1", "--title", "x", "--body", f"B.\n\n{S.PAUSED_NOTE}", "--tests", "dotnet build OK")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.pr_body().count(S.PAUSED_NOTE), 1)
        text = self.fake.called("gh", "pr", "comment")[0][-1]
        self.assertIn("dotnet build OK", text)
        self.assertIn(S.PAUSED_NOTE, text)

    def test_merge_refused_even_with_approval(self):
        self.pr(comments=[comment("Approved 3fa9c21")])
        for extra in ([], ["--summary", "s", "--tests", "t"]):
            code, out = self.mm("review", "merge", "A-1", *extra)
            self.assertEqual(code, 1, out)
            self.assertIn("refusing to merge: tests paused by the repo owner", out)
        self.assertFalse(self.fake.called("gh", "pr", "merge"))
        self.assertFalse(self.p("reports", "A-1.md").exists())

    def test_push_delivery_refused(self):
        st = self.state()
        st["config"]["delivery"] = "push"
        self.write_state(st)
        code, out = self.mm("push", "A-1")
        self.assertEqual(code, 1, out)
        self.assertIn("refusing to merge", out)
        self.assertFalse(self.fake.called("git", "push"))

    def test_report_awaiting_tests(self):
        self.assertEqual(self.mm("report", "A-1", "--status", "awaiting_tests")[0], 2)  # --notes required
        code, out = self.mm("report", "A-1", "--status", "awaiting_tests", "--notes", "n")
        self.assertEqual(code, 2)
        self.assertIn("needs an open PR", out)
        self.review_json(url=URL, round=1)
        code, out = self.mm("report", "A-1", "--status", "awaiting_tests", "--summary", "s", "--notes", "fixed all but tests")
        self.assertEqual(code, 0, out)
        f = reports.parse(self.p("reports", "A-1.md").read_text(encoding="utf-8"))
        self.assertEqual((f["STATUS"], reports.pr_info(f)[0], f["TESTS"]), ("awaiting_tests", 14, S.PAUSED_NOTE))
        self.assertFalse(self.fake.called("acli"))  # Jira untouched
        os.unlink(self.p("tests-paused"))
        code, out = self.mm("report", "A-1", "--status", "awaiting_tests", "--notes", "n")
        self.assertEqual(code, 2)
        self.assertIn("not paused", out)

    def test_check_approved_and_pending_never_point_to_merge(self):
        self.pr(comments=[comment("Approved 3fa9c21")])
        out = self.mm("review", "check", "A-1")[1]
        self.assertIn("APPROVED", out)
        self.assertIn("never merge → mm report A-1 --status awaiting_tests", out)
        self.assertNotIn("mm review merge", out)

    def test_check_tests_only_threads(self):
        t1 = thread("T1", [comment("Tests have not been run; no verification evidence in the PR.")])
        t2 = thread("T2", [comment("rename this variable")])
        self.pr(threads=[t1, t2])
        out = self.mm("review", "check", "A-1")[1]
        self.assertIn("CHANGES 2 threads", out)
        self.assertIn("THREAD T1 a.cs:3 [tests-not-run?]", out)
        self.assertIn("THREAD T2 a.cs:3\n", out)
        self.assertIn("PAUSED tests paused by the repo owner", out)
        self.assertIn('--declined "deferred by owner"', out)
        self.assertNotIn("All open threads look tests-only", out)
        self.pr(threads=[t1])
        self.assertIn("All open threads look tests-only", self.mm("review", "check", "A-1")[1])

    def test_check_over_with_tests_only_is_not_forced_escalation(self):
        self.review_json(round=5, roundCountedFor="old")
        self.pr(threads=[thread("T1", [comment("The test suite was never run.")])])
        out = self.mm("review", "check", "A-1")[1]
        self.assertIn("OVER round 6 > maxRounds 2 → tests paused: every open thread only about tests not run → "
                      "counts as done", out)
        self.assertIn("[tests-not-run?]", out)

    def test_check_review_body_comment_only(self):
        self.pr(comments=[comment("Looks fine, but tests haven't been run, no verification evidence.")])
        out = self.mm("review", "check", "A-1")[1]
        self.assertIn("NONE 1 review comment(s) without approval", out)
        self.assertIn("comment [tests-not-run?]: Looks fine", out)
        self.assertIn("PAUSED", out)

    def test_check_no_review_yet_has_no_awaiting_hint(self):
        self.pr()
        out = self.mm("review", "check", "A-1")[1]
        self.assertIn("NONE no review since trigger", out)
        self.assertNotIn("PAUSED", out)


class PausedManager(DispatchTest):
    def lanes(self, dirty=False):
        """L1: A-1 running (PR 14) → A-2 independent → A-3 blockedBy A-1. L2: B-1 pending, areas overlap A-1."""
        wt = self.worktree("L1")
        self.wt = wt
        if dirty:
            self.fake.on(["git", "-C", wt, "status"], Result(0, " M a.cs\n"))
        ln = lane("L1", ["A-1", "A-2", "A-3"], "A-1", wt, "aaaa0001")
        ln["session"].update(uuid="aaaa0001-uuid", missions=["A-1"])
        self.write_state(self.st(
            [mission("A-1", "L1", "running", areas=["backend/x"], attempts=1, branch="feat/A-1-x"),
             mission("A-2", "L1", areas=["docs"]), mission("A-3", "L1", blockedBy=["A-1"]),
             mission("B-1", "L2", areas=["backend/x/y"])],
            [ln, lane("L2", ["B-1"])], maxSessions=2))
        self.claude.add("aaaa0001", live=True, tokens=40000)
        self.fake.on(["git", "worktree", "add"], lambda a, c: (os.makedirs(a[4], exist_ok=True), Result(0))[1])
        pause(self)

    def park(self, dirty=False):
        self.lanes(dirty)
        self.report("A-1", AWAITING_REPORT.format(pr=14, key="A-1", areas="backend/x"))
        return self.mm("ingest")

    def m(self, key):
        return next(x for x in self.state()["missions"] if x["id"] == key)

    def test_ingest_parks_and_lane_moves_on(self):
        code, out = self.park()
        self.assertEqual(code, 0, out)
        self.assertIn("A-1 awaiting_tests pr=14 → parked", out)
        self.assertIn("worktree detached at origin/staging", out)
        self.assertIn("L1 next=A-2 ready", out)
        self.assertIn("still blocked by A-1 until it merges: A-3", out)
        st = self.state()
        a1 = self.m("A-1")
        self.assertEqual((a1["status"], a1["pr"]["number"], a1["pr"]["branch"]), ("awaiting_tests", 14, "feat/A-1-x"))
        self.assertEqual(a1["session"]["short"], "aaaa0001")
        self.assertNotIn("A-1", st["doneKeys"])
        l1 = st["lanes"][0]
        self.assertEqual((l1["current"], l1["session"]["short"], l1["queue"]), (None, None, ["A-1", "A-2", "A-3"]))
        self.assertTrue(self.fake.called("claude", "stop", "aaaa0001"))
        self.assertFalse(self.fake.called("claude", "rm"))
        self.assertTrue(self.fake.called("git", "-C", self.wt, "switch", "--detach", "origin/staging"))
        self.assertFalse(self.fake.called("git", "branch", "-D"))
        self.assertFalse(self.fake.called("gh", "api", "-X", "DELETE"))
        self.assertFalse(self.fake.called("acli"))
        self.assertTrue(self.p("reports", "ingested", "A-1.1.awaiting_tests.md").exists())
        self.assertEqual(S.slots_used(st), 0)
        out = self.mm("next")[1]
        self.assertIn("DISPATCH L1 A-2", out)
        self.assertIn("DISPATCH L2 B-1", out)  # no area hold from the parked mission
        self.assertNotIn("HELD", out)

    def test_tick_dispatches_next_mission_under_pause(self):
        self.park()
        code, out = self.mm("tick")
        self.assertEqual(code, 0, out)
        self.assertIn("OK A-2 → L1", out)
        self.assertIn("OK B-1 → L2", out)
        prompt = self.p("prompts", "A-2.new.txt").read_text(encoding="utf-8")
        self.assertIn("TESTS PAUSED by the repo owner", prompt)
        self.assertIn("MM report A-2 --status awaiting_tests", prompt)
        self.assertNotIn("{{", prompt)
        self.assertEqual(self.m("A-1")["status"], "awaiting_tests")

    def test_dependent_stays_blocked(self):
        self.park()
        st = self.state()
        st["missions"] = [x for x in st["missions"] if x["id"] != "A-2"]
        st["lanes"][0]["queue"].remove("A-2")
        st["doneKeys"] = ["A-2"]
        self.write_state(st)
        out = self.mm("status")[1]
        self.assertIn("L1 idle next=A-3 blocked by A-1", out)
        self.assertIn("AWAITING 1 tests deferred: A-1#14(L1) (tests paused)", out)
        self.assertIn("tests=PAUSED", out)

    def test_dirty_worktree_kept_and_next_dispatch_refuses(self):
        code, out = self.park(dirty=True)
        self.assertIn("TODO ask user: L1 worktree dirty after A-1 parked", out)
        self.assertFalse(self.fake.called("git", "-C", self.wt, "switch"))
        code, out = self.mm("dispatch", "A-2")
        self.assertEqual(code, 1, out)
        self.assertIn("worktree dirty", out)
        self.assertEqual(self.claude.launches, [])

    def test_scrub_drain_prune_keep_it(self):
        self.park()
        self.mm("scrub")
        st = self.state()
        self.assertEqual(self.m("A-1")["status"], "awaiting_tests")
        self.assertEqual([l["id"] for l in st["lanes"]], ["L1", "L2"])
        self.assertTrue(self.p("reports", "ingested", "A-1.1.awaiting_tests.md").exists())
        self.assertIn("DRAINED", self.mm("drain", "status")[1])
        self.fake.on(["gh", "pr", "list"], Result(0, json.dumps(
            [{"number": 14, "headRefName": "feat/A-1-x", "headRefOid": "sha1", "baseRefName": "staging"}])))
        self.fake.on(["git", "for-each-ref"], Result(0, "feat/A-1-x sha1\n"))
        self.fake.on(["git", "ls-remote"], Result(0, "sha1\trefs/heads/feat/A-1-x\n"))
        self.mm("prune")
        self.assertFalse(self.fake.called("git", "branch", "-D"))
        self.assertFalse(self.fake.called("git", "push", "origin", "--delete"))

    def test_resume_rules(self):
        self.park()
        code, out = self.mm("resume", "A-1", "--kind", "decision", "--answer", "tests back")
        self.assertEqual(code, 2)
        self.assertIn("tests still paused", out)
        os.unlink(self.p("tests-paused"))
        self.assertEqual(self.mm("resume", "A-1", "--kind", "retry")[0], 2)  # only --kind decision
        self.claude.add("bbbb0002", live=False, tokens=1000)
        st = self.state()
        a2 = next(x for x in st["missions"] if x["id"] == "A-2")
        a2.update(status="running", branch="docs/A-2")
        st["lanes"][0].update(current="A-2", session={"short": "bbbb0002", "uuid": "bbbb0002-uuid", "model": SONNET})
        self.write_state(st)
        code, out = self.mm("resume", "A-1", "--kind", "decision", "--answer", "tests back")
        self.assertEqual(code, 2)
        self.assertIn("L1 busy with A-2 (running): resume A-1 once that lane is idle", out)
        # A-2 merges: the lane is idle, its session makes way for A-1's parked one
        self.report("A-2", MERGED_REPORT.format(pr=15, key="A-2", areas="docs"))
        self.assertEqual(self.mm("ingest")[0], 0)
        self.assertEqual(self.state()["lanes"][0]["queue"], ["A-1", "A-3"])
        code, out = self.mm("resume", "A-1", "--kind", "decision", "--answer", "tests back: run, merge")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.called("git", "-C", self.wt, "switch", "feat/A-1-x"))
        args, cwd = self.claude.launches[-1]
        self.assertEqual(args[:4], ["claude", "--bg", "--resume", "aaaa0001-uuid"])
        self.assertIn("Decision on A-1: tests back: run, merge", args[4])
        self.assertIn("Tests are no longer paused", args[4])
        self.assertNotIn("TESTS PAUSED by the repo owner (full", args[4])
        st = self.state()
        l1 = st["lanes"][0]
        self.assertEqual((self.m("A-1")["status"], l1["current"], l1["session"]["short"]), ("running", "A-1", "aaaa0001"))
        self.assertEqual(l1["sessionsUsed"][-1]["retiredReason"], "awaiting-resume")
        self.assertEqual(S.slots_used(st), 1)
        # merges later: dependent unblocks
        self.report("A-1", MERGED_REPORT.format(pr=14, key="A-1", areas="backend/x"))
        code, out = self.mm("ingest")
        self.assertEqual(code, 0, out)
        self.assertIn("L1 next=A-3 ready", out)

    def test_resume_needs_a_free_slot(self):
        self.park()
        os.unlink(self.p("tests-paused"))
        st = self.state()
        st["config"]["maxSessions"] = 1
        st["missions"][3]["status"] = "running"
        st["lanes"][1]["current"] = "B-1"
        self.write_state(st)
        code, out = self.mm("resume", "A-1", "--kind", "decision", "--answer", "x")
        self.assertEqual(code, 2)
        self.assertIn("slots full", out)


class PausedPrompts(DispatchTest):
    def test_template_block_and_resume_rules_only_while_paused(self):
        wt = self.worktree("L1")
        self.write_state(self.st([mission("A-1", "L1", "waiting_user", question="?", attempts=1, branch="feat/A-1")],
                                 [lane("L1", ["A-1"], "A-1", wt, "aaaa0001")]))
        self.mm("prompt", "A-1")
        self.assertNotIn("TESTS PAUSED", self.p("prompts", "A-1.new.txt").read_text(encoding="utf-8"))
        self.mm("prompt", "A-1", "--kind", "decision", "--answer", "go")
        self.assertNotIn("TESTS PAUSED", self.p("prompts", "A-1.decision.txt").read_text(encoding="utf-8"))
        pause(self)
        self.mm("prompt", "A-1")
        text = self.p("prompts", "A-1.new.txt").read_text(encoding="utf-8")
        self.assertIn("TESTS PAUSED by the repo owner", text)
        self.assertLess(text.index("TESTS PAUSED"), text.index("0. `MM jira A-1 start`"))
        for kind in ("decision", "stuck", "retry", "limit"):
            self.mm("prompt", "A-1", "--kind", kind, "--answer", "go")
            text = self.p("prompts", f"A-1.{kind}.txt").read_text(encoding="utf-8")
            self.assertIn("TESTS PAUSED by the repo owner", text, kind)
            self.assertIn('--declined "deferred by owner"', text, kind)
            self.assertIn("MM report A-1 --status awaiting_tests", text, kind)


if __name__ == "__main__":
    unittest.main()
