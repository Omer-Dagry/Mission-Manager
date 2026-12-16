import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import MERGED_REPORT, MMTest, base_config, lane, mission, state
from mmlib import manager
from mmlib import config as C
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

    def test_merged_unblocks_dependent_after_archive(self):
        self.two_lanes()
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
        self.assertFalse(self.p("reports", "A-1.md").exists())
        self.assertTrue(self.p("reports", "ingested", "A-1.1.merged.md").exists())
        # status agrees after archive
        code, out = self.mm("status")
        self.assertIn("L1 idle next=A-2 ready", out)

    def test_merged_cleans_dirs_of_a_kept_lane(self):
        self.two_lanes()
        self.report("A-1", MERGED_REPORT.format(pr=14, key="A-1", areas="backend/x"))
        with mock.patch.object(manager, "clean_dirs", return_value="; cleaned app/build") as clean:
            code, out = self.mm("ingest")
        self.assertIn("; cleaned app/build", out)
        self.assertEqual(clean.call_count, 1)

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
        self.assertEqual(self.state()["lanes"], [])

    def test_last_mission_does_not_clean_dirs(self):
        wt = self.worktree("L1")
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1", wt, "s1")]))
        self.report("A-1", MERGED_REPORT.format(pr=3, key="A-1", areas="x"))
        with mock.patch.object(manager, "clean_dirs") as clean:
            self.mm("ingest")
        clean.assert_not_called()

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


    def test_done_without_report_classifies_the_stop(self):
        self.two_lanes()
        code, out = self.mm("done", "B-1", "--error", "Claude usage limit reached. resets at 17:00")
        b1 = next(m for m in self.state()["missions"] if m["id"] == "B-1")
        self.assertEqual((b1["status"], b1["resumeHint"]), ("waiting_limit", "17:00"), out)
        self.assertIn("mm resume B-1 --kind limit", out)
        self.assertEqual(self.mm("done", "A-1")[0], 2)  # no report and no reason: nothing is assumed stopped
        self.mm("done", "A-1", "--error", "thread ended without a report")
        a1 = next(m for m in self.state()["missions"] if m["id"] == "A-1")
        self.assertEqual(a1["status"], "partial_retry")
        self.assertIn("without a report", a1["lastError"])

    def test_done_with_report_ingests_it(self):
        self.two_lanes()
        self.report("A-1", MERGED_REPORT.format(pr=14, key="A-1", areas="backend/x"))
        code, out = self.mm("done", "A-1", "--error", "ignored when a report exists")
        self.assertIn("A-1", self.state()["doneKeys"], out)
        self.assertIn("SLOTS", out)  # a full tick followed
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


class StatusDrain(MMTest):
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
        p = {"config": {"providers": ["prov"], "baseBranch": "staging", "delivery": "pr", "testCommand": "t"},
             "missions": [{"id": "K-1", "lane": "L1", "goal": "g"}, {"id": "K-2", "lane": "L1", "goal": "g", "blockedBy": ["K-1"]},
                          {"id": "K-3", "lane": "L2", "goal": "g", "tier": "small"}]}
        p.update(over)
        if not self.p("config.json").exists():
            self.write_config(base_config())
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
        self.assertEqual(st["config"]["testCommand"], "t")  # plan choice written to config.json
        self.assertNotIn("config", json.loads(self.p("state.json").read_text(encoding="utf-8")))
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
        cfg = {"providers": ["prov"], "baseBranch": "staging", "delivery": "pr", "testCommand": "t", "maxSessions": 0}
        code, out = self.mm("init", "--plan", self.plan(config=cfg))
        self.assertEqual(code, 2)
        self.assertIn("maxSessions must be a whole number >= 1", out)
        (self.repo / ".git" / "info").mkdir(parents=True)
        self.fake.on(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], Result(0, str(self.repo / ".git") + "\n"))
        code, out = self.mm("init", "--plan", self.plan(config={**cfg, "maxSessions": 5}))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["config"]["maxSessions"], 5)

    def test_init_refuses_without_the_providers_answer(self):
        self.write_config(base_config())  # a remembered choice in config.json does not count
        code, out = self.mm("init", "--plan", self.plan(config={"baseBranch": "staging"}))
        self.assertEqual(code, 2)
        self.assertIn("ask the user which of t3code's available providers", out)
        self.assertFalse(self.p("state.json").exists())

    def test_init_rejects_models_on_unchosen_providers(self):
        code, out = self.mm("init", "--plan", self.plan(config={"providers": ["other"]}))
        self.assertEqual(code, 2)
        for where in ("models.tiers.medium", "models.intake", "review.levels.standard"):
            self.assertIn(f"{where}: provider prov is not in providers (other)", out)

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


    def test_set_emulator_override_and_tier(self):
        self.write_state(state([mission("K-1", "L1", areas=["src/backend/Api"])], [lane("L1", ["K-1"])]))
        cfg = base_config()
        self.assertFalse(S.needs_emulator(cfg, self.state()["missions"][0]))
        for value, want, derived in (("true", True, True), ("False", False, False), ("auto", None, False)):
            code, out = self.mm("set", "K-1", f"emulator={value}")
            self.assertEqual(code, 0, out)
            m = self.state()["missions"][0]
            self.assertEqual((m["emulator"], S.needs_emulator(cfg, m)), (want, derived), value)
        self.assertEqual(self.mm("set", "K-1", "emulator=maybe")[0], 2)
        self.assertEqual(self.mm("set", "K-1", "tier=large")[0], 0)
        self.assertEqual(self.mm("set", "K-1", "tier=huge")[0], 2)
    def test_set_rejects_unknown_field_and_status(self):
        self.write_state(state([mission("K-1", "L1")], [lane("L1", ["K-1"])]))
        self.assertEqual(self.mm("set", "K-1", "status=merged")[0], 2)
        self.assertEqual(self.mm("set", "K-1", "lane=L9")[0], 2)


    def test_config_types(self):
        self.write_state(state([], []))
        self.assertEqual(self.mm("config", "review.maxRounds=9", "delivery=push")[0], 0)
        cfg = self.config()
        self.assertEqual((cfg["review"]["maxRounds"], cfg["delivery"]), (9, "push"))
        self.assertEqual(self.mm("config", "maxSessions=lots")[0], 2)
        self.assertEqual(self.mm("config", "delivery=fax")[0], 2)
        self.assertEqual(self.mm("config", "--unset", "testCommand")[0], 2)  # required key
        self.assertEqual(self.config()["testCommand"], "make test")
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


class ConfigCommands(MMTest):
    def init(self):
        self.fake.on(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], Result(0, str(self.repo / ".git") + "\n"))
        (self.repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.mm("config-init")[0], 0)
        return self.config()

    def test_init_puts_lane_folders_under_one_home_per_project(self):
        with mock.patch.dict(os.environ, {"MM_HOME": "X:/mission-manager"}):
            self.assertEqual(self.init()["worktreeRoot"], "X:/mission-manager/repo/worktrees")

    def test_the_default_home_is_a_mission_manager_folder_on_the_system_drive(self):
        with mock.patch.dict(os.environ, {"SystemDrive": "Q:"}), mock.patch.object(os, "name", "nt"), \
                mock.patch.dict(os.environ, {"MM_HOME": ""}):
            self.assertEqual(C.home().as_posix(), "Q:/mission-manager")

    def test_check_warns_about_folders_a_temp_cleaner_may_empty(self):
        self.write_config(base_config(worktreeRoot=str(Path(tempfile.gettempdir()) / "lanes")))
        out = self.mm("config-check")[1]
        self.assertIn("WARN worktreeRoot is inside the system temp folder", out)
        self.write_config(base_config(worktreeRoot="X:/mission-manager/repo/worktrees"))
        self.assertNotIn("WARN", self.mm("config-check")[1])

    def test_init_template_then_check_lists_what_is_missing(self):
        self.fake.on(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], Result(0, str(self.repo / ".git") + "\n"))
        (self.repo / ".git" / "info").mkdir(parents=True)
        self.assertEqual(self.mm("config-init")[0], 0)
        self.assertEqual(self.mm("config-init")[0], 2)  # never overwrites
        code, out = self.mm("config-check")
        self.assertEqual(code, 1)
        for want in ("baseBranch is empty", "testCommand is empty", "models.tiers.small: needs provider + model"):
            self.assertIn(want, out)

    def test_every_key_must_be_present(self):
        cfg = base_config()
        del cfg["emulator"]
        self.write_config(cfg)
        code, out = self.mm("config-check")
        self.assertEqual(code, 1)
        self.assertIn("emulator missing", out)

    def test_valid_and_missing_instruction_file(self):
        self.write_config(base_config())
        self.assertEqual(self.mm("config-check")[0], 0)
        self.write_config(base_config(workerInstructions=["NOPE.md"], conflictResolver="magic"))
        out = self.mm("config-check")[1]
        self.assertIn("no such file in repo: NOPE.md", out)
        self.assertIn("conflictResolver must be null", out)

    def test_review_skills_must_be_complete_and_exist(self):
        ok = {"always": [], "folders": [], "auto": True}
        for bad, want in (({"always": [], "auto": True}, "review.skills must be"), ([], "review.skills must be"),
                          ({**ok, "always": "x"}, "review.skills must be"), ({**ok, "folders": [1]}, "review.skills must be"),
                          ({**ok, "always": ["no/SKILL.md"]}, "review.skills.always: no such file: no/SKILL.md"),
                          ({**ok, "folders": ["no-dir"]}, "review.skills.folders: no such folder: no-dir")):
            self.write_config(base_config(review={"skills": bad}))
            self.assertIn(want, self.mm("config-check")[1], bad)
        skill = self.tmp / "SKILL.md"  # outside the repo: a skill installed for the user, given by full path
        skill.write_text("x", encoding="utf-8")
        self.write_config(base_config(review={"skills": {"always": [str(skill)], "folders": [str(self.tmp)],
                                                        "auto": False}}))
        self.assertEqual(self.mm("config-check")[0], 0)


class Providers(MMTest):
    def test_change_needs_every_entry_remapped_in_one_call(self):
        self.write_state(state([], []))
        self.assertEqual(self.mm("config", 'providers=["other"]')[0], 2)
        self.assertEqual(self.config()["providers"], ["prov"])
        self.assertEqual(self.mm("config", 'providers=["prov","other"]', "review.levels.deep.provider=other")[0], 0)
        self.assertEqual(self.config()["review"]["levels"]["deep"]["provider"], "other")

    def test_check_in_minutes_validated(self):
        for bad in (0, -1, 5, "30", True):
            self.write_config(base_config(checkInSeconds=bad))
            self.assertIn("checkInSeconds must be null", self.mm("config-check")[1], bad)
        self.write_config(base_config(checkInSeconds=None))
        self.assertEqual(self.mm("config-check")[0], 0)

    def test_empty_choice_is_invalid(self):
        self.write_config(base_config(providers=[]))
        code, out = self.mm("config-check")
        self.assertEqual(code, 1)
        self.assertIn("providers is empty", out)


class Record(MMTest):
    def setUp(self):
        super().setUp()
        self.write_state(state([mission("K-1", "L1", "running"), mission("K-2", "L1")],
                               [lane("L1", ["K-1", "K-2"], "K-1",
                                     worker={"taskId": None, "threadId": None, "tier": "medium", "mission": "K-1"})]))

    def test_stores_ids(self):
        code, out = self.mm("record", "K-1", "--thread", "th1")
        self.assertEqual(code, 0, out)
        worker = self.state()["lanes"][0]["worker"]
        self.assertEqual(worker["threadId"], "th1")
        self.assertIn("thread=th1", self.mm("status")[1])

    def test_launch_failure_keeps_slot_for_retry(self):
        code, out = self.mm("record", "K-1", "--failed", "provider disabled")
        self.assertEqual(code, 0, out)
        m = self.state()["missions"][0]
        self.assertEqual(m["status"], "partial_retry")
        self.assertIn("provider disabled", m["lastError"])

    def test_refuses_without_pending_worker(self):
        self.assertEqual(self.mm("record", "K-2", "--thread", "t")[0], 2)
        self.assertEqual(self.mm("record", "K-1")[0], 2)


class Migrate(MMTest):
    def v2(self, status="pending"):
        old = {"baseBranch": "dev", "delivery": "pr", "testCommand": "run", "maxSessions": 4, "draining": True,
               "worktreeRoot": "X:/wts", "envFiles": ["a/.env"], "review": {"maxRounds": 12, "hookUrl": "secret"},
               "jira": {"siteUrl": "https://x.atlassian.net", "doneOnMerge": "worker"}}
        m = mission("K-9", "L3", status, frontend=True, session={"short": "s9"})
        del m["tier"]
        m["model"] = "claude-opus-5-5"
        ln = {"id": "L3", "queue": ["K-9"], "current": None, "worktree": None, "eventsDir": "x",
              "session": {"short": "s1"}, "sessionsUsed": [{"short": "s0"}], "missionsDone": [], "hold": None}
        st = {"schemaVersion": 2, "source": {}, "config": old, "doneKeys": ["K-1"], "missions": [m], "lanes": [ln]}
        self.p("state.json").write_text(json.dumps(st), encoding="utf-8")

    def test_v2_to_v3_moves_config_out(self):
        self.v2()
        code, out = self.mm("migrate")
        self.assertEqual(code, 0, out)
        raw = json.loads(self.p("state.json").read_text(encoding="utf-8"))
        self.assertEqual((raw["schemaVersion"], raw["draining"], raw["doneKeys"]), (3, True, ["K-1"]))
        self.assertNotIn("config", raw)
        self.assertEqual((raw["missions"][0]["tier"], raw["missions"][0]["emulator"]), ("large", True))
        self.assertNotIn("model", raw["missions"][0])
        self.assertNotIn("session", raw["lanes"][0])
        self.assertEqual(raw["lanes"][0]["workersUsed"], [{"short": "s0"}])
        cfg = self.config()
        self.assertEqual((cfg["baseBranch"], cfg["maxSessions"], cfg["review"]["maxRounds"]), ("dev", 4, 12))
        self.assertNotIn("hookUrl", json.dumps(cfg))
        self.assertEqual(cfg["jira"]["siteUrl"], "https://x.atlassian.net")
        self.assertTrue(list(self.p("archived").glob("state-v2-*.json")))
        before = self.p("state.json").read_text(encoding="utf-8")
        self.mm("migrate")
        self.assertEqual(self.p("state.json").read_text(encoding="utf-8"), before)

    def test_refuses_while_missions_in_flight(self):
        self.v2("running")
        before = self.p("state.json").read_text(encoding="utf-8")
        code, out = self.mm("migrate")
        self.assertEqual(code, 2)
        self.assertIn("Drain them with the previous skill version", out)
        self.assertEqual(self.p("state.json").read_text(encoding="utf-8"), before)

    def test_old_state_refused_until_migrated(self):
        self.v2()
        code, out = self.mm("status")
        self.assertIn("run mm migrate", out)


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
                   [lane("L1", ["A-1", "A-2"], "A-1", thread="s1"), lane("L2", ["B-1"])])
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
        self.assertEqual((ln["queue"], ln["current"], ln["worker"]["threadId"]), (["A-1", "A-2", "A-3"], "A-1", "s1"))
        self.assertEqual(next(m for m in st["missions"] if m["id"] == "A-1"), old)
        self.assertEqual(st["config"]["baseBranch"], "staging")

    def test_new_lane_gets_folders_and_config_is_ignored(self):
        code, out = self.mm("add", "--plan", self.plan([{"id": "C-1", "lane": "L5", "goal": "g"}],
                                                      config={"baseBranch": "main", "delivery": "pr"}))
        self.assertEqual(code, 0, out)
        self.assertIn("WARN plan config ignored; run keeps its own (baseBranch differ)", out)
        self.assertIn("L5(new)", out)
        st = self.state()
        self.assertEqual(st["config"]["baseBranch"], "staging")
        self.assertEqual(next(l for l in st["lanes"] if l["id"] == "L5")["queue"], ["C-1"])
        self.assertEqual(next(m for m in st["missions"] if m["id"] == "C-1")["tier"], "medium")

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
        self.assertNotIn("L5", [l["id"] for l in self.state()["lanes"]])


if __name__ == "__main__":
    unittest.main()
