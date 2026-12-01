import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import MERGED_REPORT, MMTest, agents_json, lane, mission, state
from mmlib import reports, schedule
from mmlib import state as S
from mmlib.run import Result


class ReportParse(unittest.TestCase):
    def test_multiline_and_fences(self):
        f = reports.parse("```\nSTATUS: Merged\nPR: https://github.com/o/r/pull/38\nROUNDS: 2\nCOMMITS:\n- a1 feat: x\n- b2 fix: y\n"
                          "AREAS: backend/Logic, frontend/core\nSUMMARY: one line\nNOTES:\nline 1\nPR: inside notes\n```\n")
        self.assertEqual(f["STATUS"], "merged")
        self.assertEqual(f["COMMITS"], ["a1 feat: x", "b2 fix: y"])
        self.assertEqual(f["AREAS"], ["backend/Logic", "frontend/core"])
        self.assertEqual(reports.pr_info(f), (38, "https://github.com/o/r/pull/38"))
        self.assertEqual(reports.rounds(f), 2)
        self.assertIn("PR: inside notes", f["NOTES"])

    def test_bad_status(self):
        with self.assertRaises(reports.ReportError):
            reports.parse("STATUS: done\n")
        with self.assertRaises(reports.ReportError):
            reports.parse("SUMMARY: no status\n")

    def test_area_overlap_prefix(self):
        self.assertEqual(schedule.areas_overlap(["backend/App.Api/"], ["backend/app.api/Logic"]), ["backend/app.api"])
        self.assertEqual(schedule.areas_overlap(["backend/Api"], ["backend/ApiX"]), [])


class Ingest(MMTest):
    def two_lanes(self):
        wt1, wt2 = self.worktree("L1"), self.worktree("L2")
        st = state(
            [mission("A-1", "L1", "running", areas=["backend/x"], attempts=1, branch="feat/A-1"),
             mission("A-2", "L1", blockedBy=["A-1"], areas=["backend/x"]),
             mission("B-1", "L2", "running", areas=["frontend/y"], attempts=1)],
            [lane("L1", ["A-1", "A-2"], "A-1", wt1, "s1"), lane("L2", ["B-1"], "B-1", wt2, "s2")])
        self.write_state(st)
        self.heartbeat("B-1", "in_review", 3, pr=15)
        return wt1, wt2

    def test_merged_unblocks_dependent_after_archive_and_nudges(self):
        self.two_lanes()
        self.fake.on(["gh", "pr", "view", "15"], Result(0, '{"mergeable":"UNKNOWN"}'), Result(0, '{"mergeable":"CONFLICTING"}'))
        self.report("A-1", MERGED_REPORT.format(pr=14, key="A-1", areas="backend/x"))
        code, out = self.mm("ingest")
        self.assertEqual(code, 0, out)
        st = self.state()
        self.assertIn("A-1", st["doneKeys"])
        self.assertIsNone(next((m for m in st["missions"] if m["id"] == "A-1"), None))
        l1 = next(l for l in st["lanes"] if l["id"] == "L1")
        self.assertEqual(l1["queue"], ["A-2"])
        self.assertEqual(l1["missionsDone"][0]["key"], "A-1")
        self.assertIn("L1 next=A-2 ready", out)
        arch = json.loads(next(self.p("archived").glob("archive-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(arch["missions"][0]["pr"]["number"], 14)
        self.assertTrue(self.fake.called("claude", "stop", "s1"))
        self.assertEqual(len(list(self.p("events", "L2").glob("rebase-*.json"))), 1)
        ev = json.loads(next(self.p("events", "L2").glob("rebase-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(ev, {"type": "rebase", "reason": "A-1 merged"})
        self.assertFalse(self.p("reports", "A-1.md").exists())
        self.assertTrue(self.p("reports", "ingested", "A-1.1.merged.md").exists())
        # status agrees after archive
        code, out = self.mm("status")
        self.assertIn("L1 idle next=A-2 ready", out)

    def test_merged_overlap_holds_lane(self):
        self.two_lanes()
        self.report("A-1", MERGED_REPORT.format(pr=14, key="A-1", areas="frontend/y/widgets"))
        code, out = self.mm("ingest")
        self.assertIn("HELD by L2", out)
        code, out = self.mm("status")
        self.assertIn("L1 idle next=A-2 held by L2 (B-1)", out)

    def test_last_mission_closes_lane(self):
        wt = self.worktree("L1")
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1", wt, "s1")]))
        self.report("A-1", MERGED_REPORT.format(pr=3, key="A-1", areas="x"))
        code, out = self.mm("ingest")
        self.assertIn("L1 done → worktree removed, lane archived", out)
        self.assertTrue(self.fake.called("git", "worktree", "remove", wt))
        self.assertTrue(self.fake.called("claude", "rm", "s1"))
        self.assertEqual(self.state()["lanes"], [])
        self.assertTrue(self.p("archived", "events", "L1").is_dir() or not self.p("events", "L1").exists())

    def test_merged_deletes_local_branch_detaching_kept_worktree(self):
        wt1, _ = self.two_lanes()
        self.fake.on(["git", "-C", wt1, "branch", "--show-current"], Result(0, "feat/A-1\n"))
        self.report("A-1", MERGED_REPORT.format(pr=14, key="A-1", areas="backend/x"))
        code, out = self.mm("ingest")
        self.assertEqual(code, 0, out)
        calls = self.fake.calls
        det = calls.index(["git", "-C", wt1, "switch", "--detach", "origin/staging"])
        self.assertLess(det, calls.index(["git", "branch", "-D", "feat/A-1"]))
        self.assertIn("local branch feat/A-1 deleted", out)

    def test_dirty_worktree_keeps_local_branch(self):
        wt = self.worktree("L1")
        self.fake.on(["git", "-C", wt, "status"], Result(0, " M x\n"))
        self.write_state(state([mission("A-1", "L1", "running", branch="feat/A-1"), mission("A-2", "L1")],
                               [lane("L1", ["A-1", "A-2"], "A-1", wt, "s1")]))
        self.report("A-1", MERGED_REPORT.format(pr=3, key="A-1", areas="x"))
        code, out = self.mm("ingest")
        self.assertIn("local branch feat/A-1 kept (worktree dirty)", out)
        self.assertFalse(self.fake.called("git", "branch", "-D"))

    def test_dirty_worktree_is_kept(self):
        wt = self.worktree("L1")
        self.fake.on(["git", "-C", wt, "status"], Result(0, " M backend/x.cs\n"))
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1", wt, "s1")]))
        self.report("A-1", MERGED_REPORT.format(pr=3, key="A-1", areas="x"))
        code, out = self.mm("ingest")
        self.assertIn("TODO ask user: L1 worktree dirty", out)
        self.assertFalse(self.fake.called("git", "worktree", "remove"))
        self.assertEqual(self.state()["lanes"][0]["worktree"], wt)

    def test_failed_blocks_dependents(self):
        self.two_lanes()
        self.report("A-1", "STATUS: failed\nPR: none\nNOTES: tests broke in Foo\n")
        code, out = self.mm("ingest")
        st = self.state()
        self.assertEqual(next(m for m in st["missions"] if m["id"] == "A-1")["status"], "failed")
        self.assertEqual(next(m for m in st["missions"] if m["id"] == "A-2")["status"], "blocked")
        self.assertIn("RETRY once", out)
        self.assertIn("blocked: A-2", out)

    def test_malformed_changes_nothing(self):
        self.two_lanes()
        before = self.p("state.json").read_text(encoding="utf-8")
        self.report("A-1", "STATUS: finished\n")
        code, out = self.mm("ingest")
        self.assertEqual(code, 1)
        self.assertIn("ERR A-1", out)
        self.assertEqual(self.p("state.json").read_text(encoding="utf-8"), before)
        self.assertTrue(self.p("reports", "A-1.md").exists())

    def test_needs_decision_and_partial(self):
        self.two_lanes()
        self.report("A-1", "STATUS: needs_decision\nQUESTION: Column or table? A) column (pick) B) table\n")
        self.report("B-1", "STATUS: partial\nNOTES: usage limit hit, resets at 2026-10-19T17:00:00Z\n")
        code, out = self.mm("ingest")
        st = self.state()
        a1 = next(m for m in st["missions"] if m["id"] == "A-1")
        b1 = next(m for m in st["missions"] if m["id"] == "B-1")
        self.assertEqual((a1["status"], a1["decisions"]), ("waiting_user", 1))
        self.assertIn("ASK: Column or table?", out)
        self.assertEqual((b1["status"], b1["resumeAt"]), ("waiting_limit", "2026-10-19T17:00:00Z"))
        self.assertTrue(self.p("reports", "ingested", "A-1.1.needs_decision.md").exists())

    def test_partial_usage_limit_text_is_waiting_limit(self):
        self.two_lanes()
        self.report("B-1", "STATUS: partial\nNOTES: You've hit your limit, resets 3pm; left: PR\n")
        code, out = self.mm("ingest")
        b1 = next(m for m in self.state()["missions"] if m["id"] == "B-1")
        self.assertEqual(b1["status"], "waiting_limit")
        self.assertIn("--kind limit", out)

    def test_partial_memory_kill_is_partial_retry_no_reset_question(self):
        self.two_lanes()
        self.report("B-1", "STATUS: partial\nNOTES: Rerun killed by system low-memory reaper; shared .run.lock busy; "
                           "RequestLimitReachedException + request limit reached 409 done. Left: rerun tests\n")
        self.fake.on(["claude", "logs", "s2"], Result(0, "running tests\nKilled: low memory\n"))
        code, out = self.mm("ingest")
        st = self.state()
        b1 = next(m for m in st["missions"] if m["id"] == "B-1")
        self.assertEqual(b1["status"], "partial_retry")
        self.assertIn("low-memory reaper", b1["lastError"])
        self.assertNotIn("resumeAt", b1)
        self.assertNotIn("ask user", out)
        self.assertIn("TODO mm resume B-1 --kind retry", out)
        from mmlib import state as S
        self.assertEqual(S.slots_used(st), 2)  # keeps its slot
        code, out = self.mm("status")
        self.assertIn("PARTIAL (not a usage limit)", out)
        self.assertIn("mm resume B-1 --kind retry", out)

    def test_partial_limit_found_in_session_log(self):
        self.two_lanes()
        self.report("B-1", "STATUS: partial\nNOTES: stopped; left: PR\n")
        self.fake.on(["claude", "logs", "s2"], Result(0, "Claude usage limit reached. resets at 17:00\n"))
        self.mm("ingest")
        b1 = next(m for m in self.state()["missions"] if m["id"] == "B-1")
        self.assertEqual((b1["status"], b1["resumeHint"]), ("waiting_limit", "17:00"))

    def test_two_archives_same_day_merge(self):
        wt = self.worktree("L1")
        self.write_state(state([mission("A-1", "L1", "running"), mission("A-2", "L1")],
                               [lane("L1", ["A-1", "A-2"], "A-1", wt, "s1")]))
        self.report("A-1", MERGED_REPORT.format(pr=1, key="A-1", areas="x"))
        self.mm("ingest")
        st = self.state()
        st["missions"][0]["status"] = "running"
        st["lanes"][0]["current"] = "A-2"
        self.write_state(st)
        self.report("A-2", MERGED_REPORT.format(pr=2, key="A-2", areas="x"))
        self.mm("ingest")
        files = list(self.p("archived").glob("archive-*.json"))
        self.assertEqual(len(files), 1)
        ids = [m["id"] for m in json.loads(files[0].read_text(encoding="utf-8"))["missions"]]
        self.assertEqual(ids, ["A-1", "A-2"])


class StatusWatchDrain(MMTest):
    def test_stale_busy_and_reconcile_orphan(self):
        self.write_state(state(
            [mission("A-1", "L1", "running"), mission("B-1", "L2", "running")],
            [lane("L1", ["A-1"], "A-1", None, "s1"), lane("L2", ["B-1"], "B-1", None, "s2")]))
        self.fake.on(["claude", "agents"], agents_json({"id": "s1", "sessionId": "uuid-s1", "status": "busy", "state": "working"}))
        self.heartbeat("A-1", "testing", 90)
        self.heartbeat("B-1", "implementing", 5)
        code, out = self.mm("status")
        self.assertIn("likely permission prompt", out)
        self.assertIn("ORPHANED (session gone) → mm status --reconcile", out)
        self.assertEqual(self.state()["missions"][1]["status"], "running")
        self.mm("status", "--reconcile")
        self.assertEqual(self.state()["missions"][1]["status"], "orphaned")

    def test_stuck_with_limit(self):
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1", None, "s1")]))
        self.fake.on(["claude", "agents"], agents_json({"id": "s1", "sessionId": "uuid-s1", "status": "idle"}))
        self.fake.on(["claude", "logs", "s1"], Result(0, "\x1b[31mYou've hit your usage limit · resets at 5pm\x1b[0m\n"))
        self.heartbeat("A-1", "testing", 120)
        code, out = self.mm("status")
        self.assertIn("STUCK", out)
        self.assertIn("LIMIT reset=5pm", out)

    def test_watch_exits_on_existing_report_and_times_out(self):
        self.write_state(state([], []))
        code, out = self.mm("watch", "--timeout", "30", "--interval", "10")
        self.assertIn("TIMEOUT", out)
        self.report("A-1", "STATUS: merged\n")
        code, out = self.mm("watch")
        self.assertEqual(out.strip(), "REPORT A-1")

    def test_drain_parks_waiting_limit_and_finishes(self):
        wt1, wt2 = self.worktree("L1"), self.worktree("L2")
        self.fake.on(["git", "-C", wt2, "status"], Result(0, "?? tmp.txt\n"))
        self.write_state(state(
            [mission("A-1", "L1", "waiting_limit", resumeAt="2026-10-20T06:00:00Z"),
             mission("B-1", "L2", "failed", lastError="boom"), mission("B-2", "L2", "blocked", blockedBy=["B-1"]),
             mission("C-1", "L3"), mission("C-2", "L3", blockedBy=["C-1"])],
            [lane("L1", ["A-1"], "A-1", wt1, "s1"), lane("L2", ["B-1", "B-2"], "B-1", wt2, "s2"),
             lane("L3", ["C-1", "C-2"])]))
        self.mm("drain", "on")
        self.assertTrue(self.state()["config"]["draining"])
        code, out = self.mm("drain", "status")
        self.assertIn("DRAINED", out)
        code, out = self.mm("drain", "finish")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.state()["config"]["draining"])
        self.assertIn("- A-1: usage limit, resumes 2026-10-20T06:00:00Z", out)
        self.assertIn("- B-1: failed: boom", out)
        self.assertIn("- B-2: blocked by B-1", out)
        self.assertIn("- L2: worktree not removed: ?? tmp.txt", out)
        self.assertIn("- L3: C-1, C-2", out)
        self.assertFalse(self.fake.called("git", "worktree", "remove", wt1))  # parked lane untouched
        self.assertFalse(self.fake.called("git", "worktree", "remove", wt2))  # dirty

    def test_drain_waits_for_partial_retry(self):
        self.write_state(state([mission("A-1", "L1", "partial_retry", lastError="reaper")], [lane("L1", ["A-1"], "A-1")]))
        code, out = self.mm("drain", "finish")
        self.assertEqual(code, 1)
        self.assertIn("ACTIVE 1: A-1 partial_retry", out)

    def test_drain_finish_refuses_while_active(self):
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1")]))
        self.heartbeat("A-1", "fixing", 2, pr=4)
        code, out = self.mm("drain", "finish")
        self.assertEqual(code, 1)
        self.assertIn("ACTIVE 1: A-1 fixing", out)


class InitSetConfigGuard(MMTest):
    def plan(self, **over):
        p = {"config": {"baseBranch": "staging", "delivery": "pr", "testCommand": "t"},
             "missions": [{"id": "K-1", "lane": "L1", "goal": "g"}, {"id": "K-2", "lane": "L1", "goal": "g", "blockedBy": ["K-1"]},
                          {"id": "K-3", "lane": "L2", "goal": "g", "model": "claude-haiku-5-5"}]}
        p.update(over)
        path = self.tmp / "plan.json"
        path.write_text(json.dumps(p), encoding="utf-8")
        return str(path)

    def test_init_ok(self):
        (self.repo / ".git" / "info").mkdir(parents=True)
        self.fake.on(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], Result(0, str(self.repo / ".git") + "\n"))
        self.fake.on(["git", "ls-remote"], Result(0, "abc\trefs/heads/staging\n"))
        code, out = self.mm("init", "--plan", self.plan())
        self.assertEqual(code, 0, out)
        st = self.state()
        self.assertEqual([l["queue"] for l in st["lanes"]], [["K-1", "K-2"], ["K-3"]])
        self.assertEqual(st["config"]["review"]["selfTag"], "🤖 Claude:")
        self.assertTrue(self.p("events", "L2", "done").is_dir())
        self.assertIn(".missions/", (self.repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

    def test_init_rejects_cross_lane_blocker_and_missing_base(self):
        self.fake.on(["git", "ls-remote"], Result(0, ""))
        bad = self.plan(missions=[{"id": "K-1", "lane": "L1", "goal": "g"},
                                  {"id": "K-2", "lane": "L2", "goal": "", "blockedBy": ["K-1"]}])
        code, out = self.mm("init", "--plan", bad)
        self.assertEqual(code, 2)
        self.assertIn("K-2: blocker K-1 must sit earlier in the same lane", out)
        self.assertIn("K-2: goal empty", out)
        code, out = self.mm("init", "--plan", self.plan())
        self.assertIn("not on origin", out)
        self.assertFalse(self.p("state.json").exists())

    def test_init_max_sessions(self):
        self.fake.on(["git", "ls-remote"], Result(0, "abc\trefs/heads/staging\n"))
        cfg = {"baseBranch": "staging", "delivery": "pr", "testCommand": "t", "maxSessions": 0}
        code, out = self.mm("init", "--plan", self.plan(config=cfg))
        self.assertEqual(code, 2)
        self.assertIn("config.maxSessions must be a whole number >= 1", out)
        (self.repo / ".git" / "info").mkdir(parents=True)
        self.fake.on(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], Result(0, str(self.repo / ".git") + "\n"))
        code, out = self.mm("init", "--plan", self.plan(config={**cfg, "maxSessions": 5}))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["config"]["maxSessions"], 5)

    def test_set_abandon_unblocks(self):
        self.write_state(state([mission("K-1", "L1", "failed"), mission("K-2", "L1", "blocked", blockedBy=["K-1"])],
                               [lane("L1", ["K-1", "K-2"], "K-1")]))
        code, out = self.mm("set", "K-1", "status=abandoned", "--unblock-dependents")
        self.assertEqual(code, 0, out)
        st = self.state()
        self.assertEqual([m["id"] for m in st["missions"]], ["K-2"])
        self.assertEqual(st["missions"][0]["status"], "pending")
        self.assertEqual(st["lanes"][0]["queue"], ["K-2"])
        self.assertIn("unblocked: K-2", out)

    def test_set_frontend_override(self):
        self.write_state(state([mission("K-1", "L1", areas=["src/backend/Api"])], [lane("L1", ["K-1"])]))
        self.assertFalse(S.is_frontend(self.state()["missions"][0]))
        for value, want, derived in (("true", True, True), ("False", False, False), ("auto", None, False)):
            code, out = self.mm("set", "K-1", f"frontend={value}")
            self.assertEqual(code, 0, out)
            m = self.state()["missions"][0]
            self.assertEqual((m["frontend"], S.is_frontend(m)), (want, derived), value)
        self.assertEqual(self.mm("set", "K-1", "frontend=maybe")[0], 2)

    def test_set_rejects_unknown_field_and_status(self):
        self.write_state(state([mission("K-1", "L1")], [lane("L1", ["K-1"])]))
        self.assertEqual(self.mm("set", "K-1", "status=merged")[0], 2)
        self.assertEqual(self.mm("set", "K-1", "lane=L9")[0], 2)

    def test_config_types(self):
        self.write_state(state([], []))
        self.assertEqual(self.mm("config", "review.timeoutMin=45", "delivery=push")[0], 0)
        st = self.state()
        self.assertEqual((st["config"]["review"]["timeoutMin"], st["config"]["delivery"]), (45, "push"))
        self.assertEqual(self.mm("config", "maxSessions=lots")[0], 2)
        self.assertEqual(self.mm("config", "delivery=fax")[0], 2)

    def test_config_max_sessions(self):
        self.write_state(state([mission("A-1", "L1", "running"), mission("B-1", "L2", "running")],
                               [lane("L1", ["A-1"], "A-1"), lane("L2", ["B-1"], "B-1")]))
        self.assertEqual(self.mm("config", "maxSessions=5")[0], 0)
        self.assertEqual(self.state()["config"]["maxSessions"], 5)
        for bad in ("0", "-1", "2.5", "true"):
            self.assertEqual(self.mm("config", f"maxSessions={bad}")[0], 2, bad)
        self.assertEqual(self.state()["config"]["maxSessions"], 5)
        code, out = self.mm("config", "maxSessions=1")
        self.assertEqual(code, 0)
        self.assertIn("WARN 2 lanes in flight > maxSessions=1", out)

    def test_role_guard_in_worktree(self):
        os.environ.pop("MM_REPO")
        self.fake.on(["git", "rev-parse"], Result(0, f"{self.repo / '.git'}\n{self.tmp / 'wt' / 'L1'}\n"))
        self.write_state(state([], []))
        code, out = self.mm("ingest")
        self.assertEqual(code, 2)
        self.assertIn("manager-only", out)

    def test_dry_run_changes_nothing(self):
        wt = self.worktree("L1")
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1", wt, "s1")]))
        self.report("A-1", MERGED_REPORT.format(pr=3, key="A-1", areas="x"))
        before = self.p("state.json").read_text(encoding="utf-8")
        code, out = self.mm("--dry-run", "ingest")
        self.assertIn("DRY", out)
        self.assertEqual(self.p("state.json").read_text(encoding="utf-8"), before)
        self.assertTrue(self.p("reports", "A-1.md").exists())
        self.assertFalse(self.fake.called("claude", "stop"))


class Record(MMTest):
    def test_dispatch_new_then_reuse_then_retire(self):
        self.write_state(state([mission("K-1", "L1"), mission("K-2", "L1", blockedBy=["K-1"]),
                                mission("K-3", "L1", model="claude-opus-5-5")], [lane("L1", ["K-1", "K-2", "K-3"])]))
        code, out = self.mm("record", "K-2", "--session", "s1", "--uuid", "u1", "--model", "claude-sonnet-5-5")
        self.assertEqual(code, 2)
        self.assertIn("not ready for K-2", out)
        code, out = self.mm("record", "K-1", "--session", "s1", "--uuid", "u1", "--model", "claude-sonnet-5-5",
                            "--branch", "feat/K-1", "--worktree", "X:\\wt\\L1")
        self.assertEqual(code, 0, out)
        st = self.state()
        self.assertEqual((st["missions"][0]["status"], st["missions"][0]["attempts"]), ("running", 1))
        self.assertEqual((st["lanes"][0]["current"], st["lanes"][0]["worktree"]), ("K-1", "X:/wt/L1"))
        self.report("K-1", MERGED_REPORT.format(pr=1, key="K-1", areas="x"))
        self.mm("ingest")
        code, out = self.mm("record", "K-2")  # reuse: same session
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["lanes"][0]["session"]["missions"], ["K-1", "K-2"])
        self.report("K-2", MERGED_REPORT.format(pr=2, key="K-2", areas="x"))
        self.mm("ingest")
        self.assertEqual(self.mm("record", "K-3", "--session", "s2", "--uuid", "u2", "--model", "claude-opus-5-5")[0], 2)
        code, out = self.mm("record", "K-3", "--session", "s2", "--uuid", "u2", "--model", "claude-opus-5-5",
                            "--retired", "model")
        self.assertEqual(code, 0, out)
        ln = self.state()["lanes"][0]
        self.assertEqual(ln["sessionsUsed"][0]["retiredReason"], "model")
        self.assertEqual(ln["session"]["short"], "s2")

    def test_refuses_when_draining_or_full(self):
        self.write_state(state([mission("K-1", "L1")], [lane("L1", ["K-1"])], draining=True))
        code, out = self.mm("record", "K-1", "--session", "s1", "--model", "claude-sonnet-5-5")
        self.assertIn("draining", out)

    def test_resumed(self):
        self.write_state(state([mission("K-1", "L1", "waiting_user", question="q"), mission("K-2", "L1")],
                               [lane("L1", ["K-1", "K-2"], "K-1", None, "s1")]))
        code, out = self.mm("record", "K-1", "--resumed")
        self.assertIn("waiting_user → running", out)
        m = self.state()["missions"][0]
        self.assertEqual(m["status"], "running")
        self.assertNotIn("question", m)
        self.assertEqual(self.mm("record", "K-2", "--resumed")[0], 2)


class Migrate(MMTest):
    def test_legacy_tree(self):
        legacy = state([mission("K-9", "L3", blockedBy=["K-1"])], [])
        legacy.pop("schemaVersion")
        legacy.pop("doneKeys")
        legacy["config"]["review"]["selfTag"] = "ðŸ¤– Claude:"
        self.p("state.json").write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        self.p("archive-2026-10-18.json").write_text(json.dumps(
            {"archivedAt": "2026-10-18", "missions": [{"id": "K-1", "status": "merged"}]}), encoding="utf-8")
        self.p("archive").mkdir()
        self.p("archive", "K-1.md").write_text("STATUS: merged\n", encoding="utf-8")
        self.p("reports", "decisions").mkdir(parents=True)
        self.p("reports", "decisions", "K-9.2.md").write_text("x", encoding="utf-8")
        code, out = self.mm("migrate")
        self.assertEqual(code, 0, out)
        st = self.state()
        self.assertEqual(st["schemaVersion"], 2)
        self.assertEqual(st["doneKeys"], ["K-1"])
        self.assertEqual(st["config"]["review"]["selfTag"], "🤖 Claude:")
        self.assertEqual([l["id"] for l in st["lanes"]], ["L3"])
        self.assertTrue(self.p("archived", "archive-2026-10-18.json").exists())
        self.assertFalse(self.p("archive-2026-10-18.json").exists())
        self.assertTrue(self.p("archived", "reports", "K-1.md").exists())
        self.assertTrue(self.p("reports", "ingested", "K-9.2.needs_decision.md").exists())
        before = self.p("state.json").read_text(encoding="utf-8")
        self.mm("migrate")
        self.assertEqual(self.p("state.json").read_text(encoding="utf-8"), before)


class Utf8Console(MMTest):
    def test_real_process_prints_emoji_and_non_latin(self):
        self.write_state(state([mission("A-1", "L1", "waiting_user", question="επιλογή 🤖 option?")],
                               [lane("L1", ["A-1"], "A-1")]))
        env = {**os.environ, "MM_REPO": str(self.repo), "PATH": ""}
        env.pop("PYTHONIOENCODING", None)
        env.pop("PYTHONUTF8", None)
        script = Path(__file__).resolve().parent.parent / "mm.py"
        proc = subprocess.run([sys.executable, str(script), "status"], capture_output=True, env=env)
        out = proc.stdout.decode("utf-8")
        self.assertIn("επιλογή 🤖 option?", out)
        self.assertIn("claude agents unavailable", out)


if __name__ == "__main__":
    unittest.main()


class Move(MMTest):
    def setUp(self):
        super().setUp()
        self.write_state(state(
            [mission("A-1", "L1", "running"), mission("A-2", "L1"), mission("A-3", "L1", blockedBy=["A-2"]),
             mission("B-1", "L2"), mission("C-1", "L3")],
            [lane("L1", ["A-1", "A-2", "A-3"], "A-1"), lane("L2", ["B-1"]), lane("L3", ["C-1"])]))

    def queues(self):
        return {l["id"]: l["queue"] for l in self.state()["lanes"]}

    def test_move_to_end_and_close_empty_lane(self):
        code, out = self.mm("move", "B-1", "--lane", "L3")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.queues(), {"L1": ["A-1", "A-2", "A-3"], "L3": ["C-1", "B-1"]})
        self.assertIn("L2 done", out)
        m = next(m for m in self.state()["missions"] if m["id"] == "B-1")
        self.assertEqual(m["lane"], "L3")

    def test_first_never_ahead_of_in_flight(self):
        self.assertEqual(self.mm("move", "B-1", "--lane", "L1", "--first")[0], 0)
        self.assertEqual(self.queues()["L1"], ["A-1", "B-1", "A-2", "A-3"])

    def test_chain_moves_together_to_new_lane(self):
        code, out = self.mm("move", "A-3", "--lane", "L9", "--new")
        self.assertEqual(code, 2)
        self.assertIn("A-3: blocker A-2 not earlier in L9", out)
        code, out = self.mm("move", "A-2", "A-3", "--lane", "L9", "--new")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.queues()["L9"], ["A-2", "A-3"])
        self.assertTrue(self.p("events", "L9", "done").is_dir())

    def test_refusals(self):
        self.assertEqual(self.mm("move", "A-1", "--lane", "L2")[0], 2)             # running
        self.assertEqual(self.mm("move", "B-1", "--lane", "L7")[0], 2)             # unknown lane, no --new
        self.assertEqual(self.mm("move", "B-1", "--lane", "L3", "--new")[0], 2)    # exists
        self.assertEqual(self.mm("move", "A-2", "--lane", "L2")[0], 2)             # leaves A-3 orphaned
        self.assertEqual(self.mm("move", "A-3", "--lane", "L1", "--after", "A-1")[0], 2)  # ahead of blocker
        self.assertEqual(self.queues()["L1"], ["A-1", "A-2", "A-3"])

    def test_after(self):
        self.assertEqual(self.mm("move", "C-1", "--lane", "L1", "--after", "A-2")[0], 0)
        self.assertEqual(self.queues()["L1"], ["A-1", "A-2", "C-1", "A-3"])


class Add(MMTest):
    def setUp(self):
        super().setUp()
        st = state([mission("A-1", "L1", "running"), mission("A-2", "L1"), mission("B-1", "L2")],
                   [lane("L1", ["A-1", "A-2"], "A-1", short="s1"), lane("L2", ["B-1"])])
        st["doneKeys"] = ["Z-0"]
        self.write_state(st)

    def plan(self, missions, **over):
        p = {"missions": missions, **over}
        path = self.tmp / "plan2.json"
        path.write_text(json.dumps(p), encoding="utf-8")
        return str(path)

    def test_duplicate_ids_rejected(self):
        self.p("archived", "archive-2026-10-18.json").write_text(
            json.dumps({"missions": [{"id": "OLD-1"}], "lanes": []}), encoding="utf-8")
        before = self.p("state.json").read_text(encoding="utf-8")
        for key, why in (("A-2", "already in state"), ("Z-0", "already in doneKeys"), ("OLD-1", "already archived")):
            code, out = self.mm("add", "--plan", self.plan([{"id": key, "lane": "L5", "goal": "g"}]))
            self.assertEqual(code, 2, out)
            self.assertIn(f"{key}: {why}", out)
        self.assertEqual(self.p("state.json").read_text(encoding="utf-8"), before)

    def test_append_leaves_in_flight_untouched(self):
        old = next(m for m in self.state()["missions"] if m["id"] == "A-1")
        code, out = self.mm("add", "--plan", self.plan([{"id": "A-3", "lane": "L1", "goal": "g", "blockedBy": ["A-2"]}]))
        self.assertEqual(code, 0, out)
        self.assertIn("OK added 1 missions to lanes L1", out)
        st = self.state()
        ln = next(l for l in st["lanes"] if l["id"] == "L1")
        self.assertEqual((ln["queue"], ln["current"], ln["session"]["short"]), (["A-1", "A-2", "A-3"], "A-1", "s1"))
        self.assertEqual(next(m for m in st["missions"] if m["id"] == "A-1"), old)
        self.assertEqual(st["config"]["baseBranch"], "staging")

    def test_new_lane_gets_folders_and_config_is_ignored(self):
        code, out = self.mm("add", "--plan", self.plan([{"id": "C-1", "lane": "L5", "goal": "g"}],
                                                      config={"baseBranch": "main", "delivery": "pr"}))
        self.assertEqual(code, 0, out)
        self.assertIn("WARN plan config ignored; run keeps its own (baseBranch differ)", out)
        self.assertIn("L5(new)", out)
        self.assertTrue(self.p("events", "L5", "done").is_dir())
        st = self.state()
        self.assertEqual(st["config"]["baseBranch"], "staging")
        self.assertEqual(next(l for l in st["lanes"] if l["id"] == "L5")["queue"], ["C-1"])
        self.assertEqual(next(m for m in st["missions"] if m["id"] == "C-1")["model"], "claude-sonnet-5-5")

    def test_blockers_done_keys_and_cross_lane(self):
        code, out = self.mm("add", "--plan", self.plan(
            [{"id": "C-1", "lane": "L5", "goal": "g", "blockedBy": ["Z-0", "Y-0"]},
             {"id": "D-1", "lane": "L6", "goal": "g", "blockedBy": ["C-1", "B-1"]}], doneKeys=["Y-0"]))
        self.assertEqual(code, 0, out)
        st = self.state()
        self.assertEqual(st["doneKeys"], ["Z-0", "Y-0"])
        self.assertEqual(schedule.lane_next(st, next(l for l in st["lanes"] if l["id"] == "L5"))[:2], ("ready", "C-1"))
        self.assertEqual(schedule.lane_next(st, next(l for l in st["lanes"] if l["id"] == "L6")),
                         ("blocked", "D-1", "C-1,B-1"))

    def test_rejects_unknown_later_and_deadlocked_blockers(self):
        code, out = self.mm("add", "--plan", self.plan(
            [{"id": "C-1", "lane": "L5", "goal": "g", "blockedBy": ["C-2"]}, {"id": "C-2", "lane": "L5", "goal": "g"},
             {"id": "D-1", "lane": "L6", "goal": "g", "blockedBy": ["X-9"]}]))
        self.assertEqual(code, 2)
        self.assertIn("C-1: blocker C-2 must sit earlier in the same lane", out)
        self.assertIn("D-1: blocker X-9 unknown", out)
        code, out = self.mm("add", "--plan", self.plan(
            [{"id": "C-1", "lane": "L5", "goal": "g", "blockedBy": ["D-2"]}, {"id": "C-2", "lane": "L5", "goal": "g"},
             {"id": "D-1", "lane": "L6", "goal": "g", "blockedBy": ["C-2"]}, {"id": "D-2", "lane": "L6", "goal": "g"}]))
        self.assertEqual(code, 2)
        self.assertIn("blockers deadlock", out)

    def test_dry_run_writes_nothing(self):
        before = self.p("state.json").read_text(encoding="utf-8")
        code, out = self.mm("--dry-run", "add", "--plan", self.plan([{"id": "C-1", "lane": "L5", "goal": "g"}]))
        self.assertEqual(code, 0, out)
        self.assertIn("DRY", out)
        self.assertEqual(self.p("state.json").read_text(encoding="utf-8"), before)
        self.assertFalse(self.p("events", "L5").exists())
