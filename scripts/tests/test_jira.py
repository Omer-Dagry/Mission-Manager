import json
import unittest

from helpers import MMTest, lane, mission, state
from mmlib.run import Result

URL = "https://github.com/own/rep/pull/14"
OK = Result(0, json.dumps({"results": [{"status": "SUCCESS", "id": "A-1"}], "totalCount": 1, "successCount": 1}))
FAIL = Result(0, json.dumps({"results": [{"status": "FAILURE", "message": "no transition", "id": "A-1"}],
                             "totalCount": 1, "successCount": 0}))


def ticket(status="Backlog", assignee=None, labels=()):
    return Result(0, json.dumps({"key": "A-1", "fields": {
        "status": {"name": status}, "assignee": assignee, "labels": list(labels)}}))


class JiraTest(MMTest):
    def setUp(self):
        super().setUp()
        st = state([mission("A-1", "L1", "running", branch="feat/A-1")], [lane("L1", ["A-1"], "A-1")],
                   jira={"siteUrl": "https://x.atlassian.net", "doneOnMerge": "worker"})
        st["source"] = {"type": "jira"}
        self.write_state(st)
        for verb in ("assign", "edit", "transition"):
            self.fake.on(["acli", "jira", "workitem", verb], OK)
        self.fake.on(["acli", "jira", "workitem", "comment", "create"], OK)

    def writes(self, verb):
        return self.fake.called("acli", "jira", "workitem", verb)


class Start(JiraTest):
    def test_assigns_labels_and_moves(self):
        self.fake.on(["acli", "jira", "workitem", "view"], ticket(labels=["compliance"]))
        code, out = self.mm("jira", "A-1", "start")
        self.assertEqual(code, 0, out)
        self.assertIn("assigned @me, label mission-manager, Backlog → In Progress", out)
        self.assertIn("@me", self.writes("assign")[0])
        edit = self.writes("edit")[0]
        self.assertEqual(edit[edit.index("--labels") + 1], "compliance,mission-manager")
        tr = self.writes("transition")[0]
        self.assertEqual(tr[tr.index("--status") + 1], "In Progress")
        self.assertIn("--yes", tr)
        self.assertIn("--json", tr)

    def test_idempotent(self):
        self.fake.on(["acli", "jira", "workitem", "view"],
                     ticket("In Progress", {"emailAddress": "me"}, ["mission-manager"]))
        code, out = self.mm("jira", "A-1", "start")
        self.assertEqual(code, 0, out)
        self.assertIn("already In Progress", out)
        self.assertFalse(self.writes("assign") or self.writes("edit") or self.writes("transition"))

    def test_bulk_failure_with_exit_zero_is_err(self):
        self.fake.on(["acli", "jira", "workitem", "view"], ticket(assignee={"x": 1}, labels=["mission-manager"]))
        self.fake.on(["acli", "jira", "workitem", "transition"], FAIL)
        code, out = self.mm("jira", "A-1", "start")
        self.assertEqual(code, 1, out)
        self.assertIn("ERR transition A-1 → In Progress failed: no transition", out)

    def test_not_jira_backed_skips(self):
        st = self.state()
        st["source"], st["config"]["jira"] = {"type": "doc"}, {}
        self.write_state(st)
        code, out = self.mm("jira", "A-1", "start")
        self.assertEqual(code, 0, out)
        self.assertIn("SKIP", out)
        self.assertFalse(self.fake.called("acli"))

    def test_dry_run_writes_nothing(self):
        self.fake.on(["acli", "jira", "workitem", "view"], ticket())
        code, out = self.mm("--dry-run", "jira", "A-1", "start")
        self.assertEqual(code, 0, out)
        self.assertIn("DRY acli transition A-1 → In Progress", out)
        self.assertFalse(self.writes("transition"))


class Review(JiraTest):
    def setUp(self):
        super().setUp()
        self.p("status", "A-1.review.json").write_text(json.dumps({"pr": 14, "url": URL}), encoding="utf-8")
        self.fake.on(["acli", "jira", "workitem", "view"], ticket("In Progress"))

    def test_comments_pr_url_and_moves_to_review(self):
        code, out = self.mm("jira", "A-1", "review")
        self.assertEqual(code, 0, out)
        c = self.writes("comment")[0]
        self.assertEqual(c[c.index("--body") + 1], f"PR: {URL}")
        tr = self.writes("transition")[0]
        self.assertEqual(tr[tr.index("--status") + 1], "In Review")

    def test_retry_does_not_comment_twice(self):
        self.mm("jira", "A-1", "review")
        code, out = self.mm("jira", "A-1", "review")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.writes("comment")), 1)
        self.assertIn("PR comment already posted", out)

    def test_custom_status_null_skips_transition(self):
        st = self.state()
        st["config"]["jira"]["statuses"] = {"review": None}
        self.write_state(st)
        code, out = self.mm("jira", "A-1", "review")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.writes("transition"))


class DoneOnReport(JiraTest):
    def setUp(self):
        super().setUp()
        self.proven_head("3fa9c21d00aa")

    def test_merged_report_moves_ticket(self):
        self.fake.on(["acli", "jira", "workitem", "view"], ticket("In Review"))
        code, out = self.mm("report", "A-1", "--status", "merged", "--summary", "s")
        self.assertEqual(code, 0, out)
        tr = self.writes("transition")[0]
        self.assertEqual(tr[tr.index("--status") + 1], "Done")

    def test_failure_goes_to_notes_not_err(self):
        self.fake.on(["acli", "jira", "workitem", "view"], ticket("In Review"))
        self.fake.on(["acli", "jira", "workitem", "transition"], FAIL)
        code, out = self.mm("report", "A-1", "--status", "merged", "--notes", "n")
        self.assertEqual(code, 0, out)
        self.assertIn("WARN", out)
        text = self.p("reports", "A-1.md").read_text(encoding="utf-8")
        self.assertIn("NOTES: n; jira done transition failed", text)

    def test_automation_mode_leaves_ticket(self):
        st = self.state()
        st["config"]["jira"]["doneOnMerge"] = "automation"
        self.write_state(st)
        code, out = self.mm("report", "A-1", "--status", "merged")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.fake.called("acli"))

    def test_failed_report_leaves_ticket(self):
        code, out = self.mm("report", "A-1", "--status", "failed", "--notes", "x")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.fake.called("acli"))


if __name__ == "__main__":
    unittest.main()
