"""Delivery gate: nothing reaches the base branch unless the full test command passed on that exact commit."""
import json
import unittest

from helpers import lane, mission
from mmlib import hooks, worker
from mmlib.run import Result
from test_worker import HEAD, URL, WorkerTest, comment

SHA = HEAD
OTHER = "bbbb000000bb"
BASE_SHA = "ba5e00000000"
ZERO = "0" * 40
SHELLS = ("bash", "cmd")


def failed_output(*names):
    return "\n".join([f"  Failed {n} [1 ms]" for n in names] + [f"Failed!  - Failed: {len(names)}"])


class ProofTest(WorkerTest):
    def setUp(self):
        super().setUp()
        self.at(SHA)

    def at(self, *shas):
        """HEAD as git reports it; several values are returned in order, the last repeats."""
        self.fake.on(["git", "rev-parse", "HEAD"], *[Result(0, s + "\n") for s in shas])

    def suite(self, code, out="ok"):
        for shell in SHELLS:
            self.fake.on([shell], Result(code, out))

    def proven(self, sha=SHA):
        return self.p("tested", sha).exists()

    def prove(self, sha=SHA):
        self.p("tested").mkdir(parents=True, exist_ok=True)
        self.p("tested", sha).write_text("{}", encoding="utf-8")


class Recording(ProofTest):
    def test_full_run_on_clean_tree_proves_the_commit(self):
        self.suite(0)
        code, out = self.mm("test", "A-1")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.proven(), out)
        self.assertIn(f"PROVEN {SHA[:7]}", out)

    def test_spelling_out_the_configured_command_is_still_a_full_run(self):
        self.suite(0)
        self.mm("test", "A-1", "--", "make", "test")
        self.assertTrue(self.proven())

    def test_focused_command_proves_nothing(self):
        self.suite(0)
        code, out = self.mm("test", "A-1", "--", "make", "one-test")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.proven())

    def test_uncommitted_files_prove_nothing(self):
        self.suite(0)
        self.fake.on(["git", "status", "--porcelain"], Result(0, "?? new_file.py\n"))
        code, out = self.mm("test", "A-1")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.proven())
        self.assertIn("NOT PROVEN", out)
        self.assertIn("new_file.py", out)

    def test_commit_changing_during_the_run_proves_nothing(self):
        self.suite(0)
        self.at(SHA, OTHER)
        out = self.mm("test", "A-1")[1]
        self.assertFalse(self.proven(SHA), out)
        self.assertFalse(self.proven(OTHER), out)
        self.assertIn("NOT PROVEN", out)

    def test_tracked_file_changed_by_the_run_proves_nothing(self):
        self.suite(0)
        self.fake.on(["git", "status", "--porcelain"], Result(0, ""))
        self.fake.on(["git", "status", "--porcelain", "--untracked-files=no"], Result(0, " M a.py\n"))
        self.mm("test", "A-1")
        self.assertFalse(self.proven())

    def test_later_failure_on_the_same_commit_withdraws_the_proof(self):
        self.prove()
        self.suite(1, failed_output("T.One"))
        self.mm("test", "A-1")
        self.assertFalse(self.proven())

    def test_run_that_broke_without_naming_tests_never_matches_the_baseline(self):
        self.suite(127, "bash: make: command not found")
        self.at(BASE_SHA)
        self.mm("test", "A-1", "--baseline")
        self.at(SHA)
        code, out = self.mm("test", "A-1", "--compare")
        self.assertEqual(code, 1, out)
        self.assertNotIn("SAME failures", out)
        self.assertFalse(self.proven())

    def known_failures(self, baseline_in_base=True, now=("T.One",), now_code=1):
        self.suite(1, failed_output("T.One"))
        self.at(BASE_SHA)
        self.mm("test", "A-1", "--baseline")
        self.fake.on(["git", "merge-base", "--is-ancestor", BASE_SHA], Result(0 if baseline_in_base else 1, ""))
        self.suite(now_code, failed_output(*now))
        self.at(SHA)
        return self.mm("test", "A-1", "--compare")[1]

    def test_failures_already_on_the_base_branch_are_tolerated(self):
        out = self.known_failures()
        self.assertTrue(self.proven(), out)
        self.assertIn(["git", "merge-base", "--is-ancestor", BASE_SHA, "origin/staging"], self.fake.calls)

    def test_a_tolerated_run_reads_as_a_pass(self):
        """`PROVEN` followed by `FAIL` and exit 1 made a worker's harness mark the command as failed."""
        out = self.known_failures()
        code, out = self.mm("test", "A-1", "--compare")
        self.assertEqual(code, 0, out)
        self.assertFalse([l for l in out.splitlines() if l.startswith("FAIL")], out)
        self.assertRegex(out, r"(?m)^PASS only failures the base branch already has")

    def test_baseline_taken_on_the_workers_own_commit_tolerates_nothing(self):
        out = self.known_failures(baseline_in_base=False)
        self.assertFalse(self.proven(), out)
        self.assertIn("NOT PROVEN", out)

    def test_new_failure_proves_nothing(self):
        self.known_failures(now=("T.One", "T.Two"))
        self.assertFalse(self.proven())

    def test_other_exit_code_proves_nothing(self):
        self.known_failures(now_code=139)
        self.assertFalse(self.proven())


class UnittestOutput(unittest.TestCase):
    """unittest ends with a count line, which is not a test, and reports crashed tests as ERROR."""

    def test_count_line_is_not_a_test_name(self):
        out = "FAIL: test_a (test_m.C.test_a)\nAssertionError: 1\nFAILED (failures=2, errors=1)"
        self.assertEqual(worker.failing_names(out), ["test_a (test_m.C.test_a)"])

    def test_errors_are_failing_tests(self):
        out = "ERROR: test_b (test_m.C.test_b)\nFAILED (errors=1)"
        self.assertEqual(worker.failing_names(out), ["test_b (test_m.C.test_b)"])

    def test_same_method_name_in_another_class_is_another_test(self):
        out = "FAIL: test_a (test_m.C.test_a)\nFAIL: test_a (test_m.D.test_a)"
        self.assertEqual(len(worker.failing_names(out)), 2)

    def test_tool_error_lines_are_not_test_names(self):
        self.assertEqual(worker.failing_names("ERROR: could not connect to the daemon"), [])


class Gate(ProofTest):
    def push_delivery(self):
        st = self.state()
        st["config"]["delivery"] = "push"
        self.write_state(st)
        self.fake.on(["git", "rev-parse", "origin/staging"], Result(0, BASE_SHA + "\n"))

    def test_push_refused_without_proof_for_head(self):
        self.push_delivery()
        self.prove(OTHER)
        code, out = self.mm("push", "A-1")
        self.assertEqual(code, 1, out)
        self.assertIn(f"refusing to deliver {SHA[:7]}", out)
        self.assertFalse(self.fake.called("git", "push"))

    def test_push_allowed_with_proof(self):
        self.push_delivery()
        self.prove()
        code, out = self.mm("push", "A-1")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.called("git", "push"))

    def test_merge_refused_without_proof_for_the_pr_head(self):
        self.pr(comments=[comment(f"Approved {HEAD}")])
        code, out = self.mm("review", "merge", "A-1")
        self.assertEqual(code, 1, out)
        self.assertIn(f"refusing to deliver {HEAD[:7]}", out)
        self.assertFalse(self.fake.called("gh", "pr", "merge"))

    def test_merge_pins_the_proven_head(self):
        self.pr(comments=[comment(f"Approved {HEAD}")])
        self.prove()
        code, out = self.mm("review", "merge", "A-1")
        self.assertEqual(code, 0, out)
        merge = self.fake.called("gh", "pr", "merge")[0]
        self.assertEqual(merge[merge.index("--match-head-commit") + 1], HEAD)

    def test_merged_report_refused_without_proof(self):
        code, out = self.mm("report", "A-1", "--status", "merged", "--summary", "s", "--tests", "all green")
        self.assertEqual(code, 1, out)
        self.assertIn("refusing to deliver", out)
        self.assertFalse(self.p("reports", "A-1.md").exists())

    def test_merged_report_checks_the_delivered_commit(self):
        self.review_json(delivered=OTHER, url=URL)
        self.prove(OTHER)
        code, out = self.mm("report", "A-1", "--status", "merged", "--summary", "s", "--tests", "t")
        self.assertEqual(code, 0, out)

    def test_failed_report_needs_no_proof(self):
        code, out = self.mm("report", "A-1", "--status", "failed", "--notes", "tests cannot run")
        self.assertEqual(code, 0, out)


class HookGate(unittest.TestCase):
    def check(self, delivery, ref, proven):
        row = f"refs/heads/feat/x {SHA} refs/heads/{ref} {ZERO}"
        return hooks.verdict("staging", delivery, "feat/x", [row], lambda a, b: True, lambda sha: sha in proven)

    def test_push_to_base_needs_proof(self):
        self.assertIn("not proven", self.check("push", "staging", set()))
        self.assertIsNone(self.check("push", "staging", {SHA}))

    def test_own_branch_needs_no_proof(self):
        self.assertIsNone(self.check("push", "feat/x", set()))
        self.assertIsNone(self.check("pr", "feat/x", set()))


if __name__ == "__main__":
    unittest.main()
