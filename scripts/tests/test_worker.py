import json
import os
import sys
import unittest
from unittest import mock

from helpers import MMTest, isolation, lane, mission, state
from mmlib import clock, run, worker
from mmlib.run import Result

HEAD = "3fa9c21d00aa"
TRIGGER = "2026-10-19T11:00:00Z"
URL = "https://github.com/own/rep/pull/14"


def comment(body, at="2026-10-19T11:30:00Z", login="rev"):
    return {"author": {"login": login}, "body": body, "createdAt": at}


def thread(tid, comments, resolved=False):
    return {"id": tid, "isResolved": resolved, "path": "a.cs", "line": 3,
            "comments": {"nodes": [dict(c, databaseId=100 + i) for i, c in enumerate(comments)]}}


class WorkerTest(MMTest):
    def setUp(self):
        super().setUp()
        self.write_state(state([mission("A-1", "L1", "running", branch="feat/A-1")],
                               [lane("L1", ["A-1"], "A-1", thread="worker-1")], maxTests=1, minFreeRamGb=0,
                               review={"maxRounds": 2}))

    def review_json(self, **kw):
        data = {"pr": 14, "sha": HEAD, "triggeredAt": TRIGGER, "round": 0, "handled": [], "declined": {}}
        data.update(kw)
        self.p("status", "A-1.review.json").write_text(json.dumps(data), encoding="utf-8")

    def pr(self, comments=(), reviews=(), threads=(), checks=(), mergeable="MERGEABLE", state_="OPEN"):
        self.review_json(**json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))) \
            if self.p("status", "A-1.review.json").exists() else self.review_json()
        self.fake.on(["gh", "pr", "view", "14"], Result(0, json.dumps({
            "comments": list(comments), "reviews": list(reviews), "headRefOid": HEAD, "statusCheckRollup": list(checks),
            "mergeable": mergeable, "url": URL, "state": state_})))
        self.fake.on(["gh", "api", "graphql"], Result(0, json.dumps(
            {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": list(threads)}}}}})))


class Heartbeat(WorkerTest):
    def test_keeps_pr(self):
        self.mm("hb", "A-1", "in_review", "14")
        self.mm("hb", "A-1", "fixing")
        line = self.p("status", "A-1.txt").read_text(encoding="utf-8")
        self.assertTrue(line.startswith("fixing 2026-10-19T12:00:00Z 14"))


class Tests(WorkerTest):
    def test_baseline_is_never_narrowed_by_the_diff(self):
        self.write_state(state([mission("A-1", "L1", "running", branch="feat/A-1")],
                               [lane("L1", ["A-1"], "A-1", thread="worker-1")], maxTests=1, minFreeRamGb=0,
                               testCommand="x", suiteSelection={"script": "t.ps1"}))
        for shell in ("bash", "cmd"):
            self.fake.on([shell], Result(0, "ok"))
        with mock.patch("mmlib.worker.select_suites", return_value=None) as pick:
            self.mm("test", "A-1", "--baseline")
            pick.assert_not_called()
            self.mm("test", "A-1")
            pick.assert_called_once()

    def test_stop_early_and_keep_stack_come_from_config(self):
        cfg = {"testStoppedEarlyRegex": "^GAVE UP"}
        self.assertTrue(worker.stopped_early(cfg, "a\nGAVE UP: build\n"))
        self.assertFalse(worker.stopped_early({}, "GAVE UP"))
        self.assertTrue(worker.keeps_stack({"keepStackArg": "--keep"}, "run --Keep"))
        self.assertFalse(worker.keeps_stack({}, "run --keep"))

    def test_pass_no_log(self):
        self.fake.on(["bash"], Result(0, "Passed!  - Failed: 0, Passed: 412\n"))
        self.fake.on(["cmd"], Result(0, "Passed!  - Failed: 0, Passed: 412\n"))
        code, out = self.mm("test", "A-1", "--", "dotnet", "test")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS", out)
        self.assertEqual(list(self.p("logs").glob("*.log")), [])
        self.assertFalse(self.p("locks", "tests.lock").exists())
        cmd = next(c for c in self.fake.calls if c[0] in ("bash", "cmd") or c[0].endswith("bash.exe"))
        self.assertIn("dotnet test", cmd[-1])

    def fail_out(self, names):
        lines = ["Build ok"] + [f"  Failed {n} [12 ms]\n  Error Message: boom" for n in names]
        return "\n".join(lines + [f"Failed!  - Failed: {len(names)}, Passed: 10"])

    def test_fail_keeps_log_and_baseline_compare(self):
        for shell in ("bash", "cmd"):
            self.fake.on([shell], Result(1, self.fail_out(["T.One", "T.Two"])))
        code, out = self.mm("test", "A-1", "--baseline", "--", "x")
        self.assertEqual(code, 1)
        self.assertIn("failing: T.One, T.Two", out)
        self.assertEqual(len(list(self.p("logs").glob("A-1-test-*.log"))), 1)
        code, out = self.mm("test", "A-1", "--compare", "--", "x")
        self.assertIn("BASELINE SAME failures as baseline", out)
        for shell in ("bash", "cmd"):
            self.fake.on([shell], Result(1, self.fail_out(["T.One", "T.Three"])))
        code, out = self.mm("test", "A-1", "--compare", "--", "x")
        self.assertIn("NEW failures: T.Three; now passing: T.Two", out)

    def test_stale_lock_taken_over(self):
        self.p("locks", "tests.lock").write_text("B-9 2026-10-19T10:00:00Z", encoding="utf-8")
        for shell in ("bash", "cmd"):
            self.fake.on([shell], Result(0, "ok"))
        code, out = self.mm("test", "A-1", "--", "x")
        self.assertIn("LOCK took stale test lock from B-9 (120m old)", out)
        self.assertFalse(self.p("locks", "tests.lock").exists())

    def mklock(self, key="A-1", limit=1):
        from mmlib.paths import Ctx
        return worker.TestLock(Ctx(self.repo), key, limit)

    @staticmethod
    def dead_pid():
        import subprocess
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def test_lock_line_has_pid_and_old_readers_still_parse_it(self):
        lk = self.mklock()
        lk.__enter__()
        parts = self.p("locks", "tests.lock").read_text(encoding="utf-8").split()
        self.assertEqual(parts[:2], ["A-1", clock.iso()])
        self.assertEqual(parts[2], str(os.getpid()))
        self.assertTrue(worker.owns(lk.path, "A-1"))
        lk.__exit__(None, None, None)
        self.assertFalse(self.p("locks", "tests.lock").exists())

    def test_dead_pid_holder_reclaimed_immediately(self):
        self.p("locks").mkdir(parents=True, exist_ok=True)
        self.p("locks", "tests.lock").write_text(f"B-9 {clock.iso()} {self.dead_pid()} -", encoding="utf-8")
        lk = self.mklock()
        self.assertTrue(lk._try(self.p("locks", "tests.lock")))
        self.assertIn("not running", lk.note)

    def test_reused_pid_with_other_start_time_is_dead(self):
        self.p("locks").mkdir(parents=True, exist_ok=True)
        self.p("locks", "tests.lock").write_text(f"B-9 {clock.iso()} {os.getpid()} 1", encoding="utf-8")
        self.assertTrue(self.mklock()._try(self.p("locks", "tests.lock")))

    def test_live_pid_holder_kept_even_when_old(self):
        self.p("locks").mkdir(parents=True, exist_ok=True)
        self.p("locks", "tests.lock").write_text(f"B-9 2026-10-19T08:00:00Z {worker.self_token()}", encoding="utf-8")
        self.assertFalse(self.mklock()._try(self.p("locks", "tests.lock")))

    def test_old_format_other_key_waits_until_stale_min(self):
        self.p("locks").mkdir(parents=True, exist_ok=True)
        path = self.p("locks", "tests.lock")
        path.write_text("B-9 2026-10-19T11:50:00Z", encoding="utf-8")  # 10m: live old-code run
        self.assertFalse(self.mklock()._try(path))
        path.write_text("B-9 2026-10-19T11:35:00Z", encoding="utf-8")  # 25m without a touch
        self.assertTrue(self.mklock()._try(path))

    def test_old_format_same_key_reclaimed_after_short_grace(self):
        self.p("locks").mkdir(parents=True, exist_ok=True)
        path = self.p("locks", "tests.lock")
        path.write_text("A-1 2026-10-19T11:59:00Z", encoding="utf-8")
        self.assertFalse(self.mklock()._try(path))
        path.write_text("A-1 2026-10-19T11:55:00Z", encoding="utf-8")
        self.assertTrue(self.mklock()._try(path))

    def test_touch_refreshes_and_never_clobbers_a_takeover(self):
        from datetime import timedelta
        lk = self.mklock()
        lk.__enter__()
        clock.set_now(clock.now() + timedelta(minutes=5))
        lk.touch()
        path = self.p("locks", "tests.lock")
        self.assertEqual(path.read_text(encoding="utf-8").split()[1], clock.iso())
        path.write_text(f"B-9 {clock.iso()} {self.dead_pid()} -", encoding="utf-8")  # someone took it over
        lk.touch()
        lk.__exit__(None, None, None)
        self.assertTrue(path.read_text(encoding="utf-8").startswith("B-9 "))  # neither rewritten nor deleted

    def test_port_lease_dead_pid_reclaimed_live_kept(self):
        orig = worker.ports_free
        worker.ports_free = lambda offset, bases: True
        self.p("locks").mkdir(parents=True, exist_ok=True)
        try:
            self.p("locks", "ports-100.lock").write_text(f"L9 {clock.iso()} {self.dead_pid()} -", encoding="utf-8")
            self.p("locks", "ports-200.lock").write_text(f"L8 {clock.iso()} {worker.self_token()}", encoding="utf-8")
            a = self.lease("L1")
            a.__enter__()
            self.assertEqual(a.offset, 100)
            b = self.lease("L2")
            b.__enter__()
            self.assertEqual(b.offset, 300)  # 200 held by a live pid
            a.__exit__(None, None, None)
            b.__exit__(None, None, None)
        finally:
            worker.ports_free = orig

    def test_max_tests_uses_second_slot_when_first_busy(self):
        st = state([mission("A-1", "L1", "running", branch="feat/A-1")], [lane("L1", ["A-1"], "A-1")],
                   maxTests=2, minFreeRamGb=0)
        self.write_state(st)
        self.p("locks", "tests.lock").write_text("B-9 " + clock.iso(), encoding="utf-8")
        for shell in ("bash", "cmd"):
            self.fake.on([shell], Result(0, "ok"))
        code, out = self.mm("test", "A-1", "--", "x")
        self.assertEqual(code, 0)
        self.assertTrue(self.p("locks", "tests.lock").exists())  # other holder untouched
        self.assertFalse(self.p("locks", "tests-2.lock").exists())  # freed after run

    def test_lane_env_passed_and_no_lock_by_default(self):
        self.write_state(state([mission("A-1", "L1", "running", branch="feat/A-1")],
                               [lane("L1", ["A-1"], "A-1")]))
        seen = {}
        orig = run.run_watched
        os.environ.pop("APP_CI_ROOT", None)

        def spy(args, cwd=None, timeout=3600, env=None, on_tick=None, tick=60):
            seen.update(env=env, timeout=timeout, lock=self.p("locks", "tests.lock").exists())
            return Result(0, "ok")
        run.run_watched = spy
        orig_pf = worker.ports_free
        worker.ports_free = lambda offset, bases: True
        try:
            code, _ = self.mm("test", "A-1", "--", "x")
        finally:
            run.run_watched = orig
            worker.ports_free = orig_pf
        self.assertEqual(code, 0)
        self.assertEqual(seen["env"], {"MM_LANE": "L1", "MM_TEST_PORT_OFFSET": "100", "MM_TEST_PROJECT": "app-test-l1",
                                       "APP_CI_ROOT": r"X:\app-ci"})
        self.assertEqual(seen["timeout"], 25 * 60)  # "x" = no emulator → config testTimeoutMin
        self.assertFalse(seen["lock"])

    def test_ci_root_env_overrides_default(self):
        self.write_state(state([mission("A-1", "L1", "running", branch="feat/A-1")],
                               [lane("L1", ["A-1"], "A-1")]))
        seen = {}
        orig, old_env = run.run_watched, os.environ.get("APP_CI_ROOT")

        def spy(args, cwd=None, timeout=3600, env=None, on_tick=None, tick=60):
            seen["env"] = env
            return Result(0, "ok")
        run.run_watched = spy
        os.environ["APP_CI_ROOT"] = r"X:\other-ci"
        try:
            self.mm("test", "A-1", "--", "x")
        finally:
            run.run_watched = orig
            if old_env is None:
                os.environ.pop("APP_CI_ROOT", None)
            else:
                os.environ["APP_CI_ROOT"] = old_env
        self.assertEqual(seen["env"]["APP_CI_ROOT"], r"X:\other-ci")

    def test_normalize_command(self):
        n = worker.normalize_command
        self.assertEqual(n(r".\tests\run_all_tests.ps1 -SkipDocker"),
                         "pwsh -NoProfile -File ./tests/run_all_tests.ps1 -SkipDocker")
        self.assertEqual(n(r"& '.\tests\run_all_tests.ps1'"), "pwsh -NoProfile -File ./tests/run_all_tests.ps1")
        self.assertEqual(n("tests/run_all_tests.ps1"), "pwsh -NoProfile -File tests/run_all_tests.ps1")
        self.assertEqual(n(r"pwsh -NoProfile -File .\tests\run_all_tests.ps1 -X"),
                         "pwsh -NoProfile -File ./tests/run_all_tests.ps1 -X")
        for same in ("pwsh -NoProfile -File ./tests/run_all_tests.ps1 -X", "make test", "flutter test tests/frontend"):
            self.assertEqual(n(same), same)

    def test_isolate_command(self):
        iso = isolation()
        c, added = worker.isolate_command("pwsh -File ./tests/run_all_tests.ps1 -SkipSlowSuite", iso, 300, "app-test-l2")
        self.assertEqual(c, "pwsh -File ./tests/run_all_tests.ps1 -SkipSlowSuite -PortOffset 300 -ProjectName app-test-l2")
        self.assertEqual(len(added), 2)
        c, added = worker.isolate_command("pwsh -File ./tests/run_all_tests.ps1 -portoffset 50 -ProjectName x", iso, 300, "p")
        self.assertEqual(added, [])
        self.assertEqual(worker.isolate_command("flutter test", iso, 300, "p"), ("flutter test", []))
        self.assertEqual(worker.isolate_command("run_all_tests", None, 300, "p"), ("run_all_tests", []))

    def spy_run(self, seen, *argv):
        orig, orig_pf = run.run_watched, worker.ports_free

        def spy(args, cwd=None, timeout=3600, env=None, on_tick=None, tick=60):
            seen.update(cmd=args[-1], timeout=timeout)
            return Result(0, "ok")
        run.run_watched = spy
        worker.ports_free = lambda offset, bases: True
        try:
            return self.mm("test", "A-1", *argv)
        finally:
            run.run_watched, worker.ports_free = orig, orig_pf

    def test_default_ps1_command_normalized_and_isolated(self):
        st = self.state()
        st["config"].update(testCommand=r".\tests\run_all_tests.ps1 -SkipSlowSuite", minFreeRamGb=0)
        st["missions"][0]["emulator"] = True  # frontend: no emulator-lane skip injected (see test_emulator)
        self.write_state(st)
        seen = {}
        code, out = self.spy_run(seen)
        self.assertEqual(code, 0, out)
        self.assertEqual(seen["cmd"], "pwsh -NoProfile -File ./tests/run_all_tests.ps1 -SkipSlowSuite "
                                      "-PortOffset 100 -ProjectName app-test-l1")
        self.assertIn("NOTE command normalized", out)
        self.assertIn("NOTE isolation flags added", out)
        seen.clear()
        self.spy_run(seen, "--no-isolate", "--", "pwsh", "-File", "./tests/run_all_tests.ps1")
        self.assertEqual(seen["cmd"], "pwsh -File ./tests/run_all_tests.ps1")

    def test_ram_wait_before_run_not_in_timeout(self):
        st = self.state()
        st["config"].update(minFreeRamGb=3, ramWaitMaxMin=20)
        self.write_state(st)
        frees, sleeps = [1.0, 1.5, 4.0], []
        orig_free = worker.free_ram_gb
        worker.free_ram_gb = lambda: frees.pop(0)
        clock.set_sleep(sleeps.append)
        seen = {}
        try:
            code, out = self.spy_run(seen, "--", "x")
        finally:
            worker.free_ram_gb = orig_free
        self.assertEqual(code, 0, out)
        self.assertEqual(sleeps, [30, 30])
        self.assertIn("QUEUED waiting for RAM: 1.0 GB free < minFreeRamGb 3", out)
        self.assertIn("QUEUED waited 1m for RAM", out)
        self.assertEqual(seen["timeout"], 25 * 60)

    def test_ram_wait_capped_then_starts(self):
        st = self.state()
        st["config"].update(minFreeRamGb=3, ramWaitMaxMin=1)
        self.write_state(st)
        sleeps = []
        orig_free = worker.free_ram_gb
        worker.free_ram_gb = lambda: 1.0
        clock.set_sleep(sleeps.append)
        seen = {}
        try:
            code, out = self.spy_run(seen, "--", "x")
        finally:
            worker.free_ram_gb = orig_free
        self.assertEqual((code, len(sleeps)), (0, 2))
        self.assertIn("started anyway", out)
        self.assertEqual(seen["cmd"], "x")

    def test_ram_unknown_skips_wait(self):
        orig_free = worker.free_ram_gb
        worker.free_ram_gb = lambda: None
        try:
            self.assertIsNone(worker.wait_for_ram({"minFreeRamGb": 3}, lambda: None))
        finally:
            worker.free_ram_gb = orig_free
        self.assertTrue(worker.free_ram_gb() is None or worker.free_ram_gb() > 0)

    def test_lane_project_unique(self):
        self.assertEqual(len({worker.lane_project(isolation(), f"L{i}") for i in range(1, 50)}), 49)
        self.assertEqual(worker.lane_project(isolation(), "L12"), "app-test-l12")

    def lease(self, lane_id):
        from mmlib.paths import Ctx
        return worker.PortLease(Ctx(self.repo), lane_id, (3000, 5432, 8080), 100)

    def test_port_lease_hands_out_distinct_free_offsets_and_releases(self):
        orig = worker.ports_free
        worker.ports_free = lambda offset, bases: True
        try:
            a, b = self.lease("L1"), self.lease("L2")
            a.__enter__()
            b.__enter__()
            self.assertEqual((a.offset, b.offset), (100, 200))
            self.assertTrue(self.p("locks", "ports-100.lock").exists())
            a.__exit__(None, None, None)
            self.assertFalse(self.p("locks", "ports-100.lock").exists())
            c = self.lease("L3")
            c.__enter__()
            self.assertEqual(c.offset, 100)  # freed offset is reused
            b.__exit__(None, None, None)
            c.__exit__(None, None, None)
        finally:
            worker.ports_free = orig

    def test_port_lease_skips_busy_ports(self):
        orig = worker.ports_free
        worker.ports_free = lambda offset, bases: offset >= 300
        try:
            a = self.lease("L1")
            a.__enter__()
            self.assertEqual(a.offset, 300)
            self.assertFalse(self.p("locks", "ports-100.lock").exists())  # probe locks are dropped
            a.__exit__(None, None, None)
        finally:
            worker.ports_free = orig

    def test_port_lease_takes_over_stale_lock(self):
        orig = worker.ports_free
        worker.ports_free = lambda offset, bases: True
        stale = self.p("locks", "ports-100.lock")
        stale.write_text("L9 2026-10-19T10:00:00Z", encoding="utf-8")
        old = stale.stat().st_mtime - 3600
        os.utime(stale, (old, old))
        try:
            a = self.lease("L1")
            a.__enter__()
            self.assertEqual(a.offset, 100)
            a.__exit__(None, None, None)
        finally:
            worker.ports_free = orig

    def test_ports_free_detects_a_bound_port(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            self.assertFalse(worker.ports_free(0, bases=(port,)))
        self.assertTrue(worker.ports_free(0, bases=(port,)))


class WatchedRun(unittest.TestCase):
    def test_timeout_kills_tree_and_ticks(self):
        ticks = []
        r = run.run_watched([sys.executable, "-c", "import time; time.sleep(60)"], timeout=2, tick=1,
                            on_tick=lambda: ticks.append(1))
        self.assertEqual(r.code, 124)
        self.assertIn("process tree killed", r.err)
        self.assertGreaterEqual(len(ticks), 1)

    def test_env_and_output(self):
        r = run.run_watched([sys.executable, "-c", "import os; print(os.environ[\"MM_X\"])"], env={"MM_X": "7"})
        self.assertEqual((r.code, r.out.strip()), (0, "7"))


class Request(WorkerTest):
    def requested(self, out):
        line = next(l for l in out.splitlines() if l.startswith("LAUNCH REVIEW "))
        return json.loads(line[len("LAUNCH REVIEW "):])

    def test_prints_launch_request_and_records_head(self):
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, HEAD + "\n"))
        code, out = self.mm("review", "request", "A-1", "14")
        self.assertEqual(code, 0, out)
        req = self.requested(out)
        self.assertEqual(req["modelSelection"], {"instanceId": "prov", "model": "review-standard"})
        ws = req["workspaceStrategy"]
        self.assertEqual((ws["type"], ws["baseRef"], ws["startFromOrigin"]), ("worktree", "staging", True))
        self.assertTrue(ws["branch"].startswith("mm/review-a-1-1-"))
        self.assertIn("no subagents, no delegate_task", req["message"])
        prompt = self.p("prompts", "A-1.review-1.txt").read_text(encoding="utf-8")
        self.assertIn('{"threadId": "worker-1", "message": "Reviewer finished round 1 of PR #14.', prompt)
        self.assertIn(f"Head under review: {HEAD}", prompt)
        self.assertNotIn("{{", prompt)
        self.assertIn("Review for: every acceptance criterion", prompt)  # no repo rules file configured
        rv = json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))
        self.assertEqual((rv["sha"], rv["triggeredAt"], rv["requests"]), (HEAD, "2026-10-19T12:00:00Z", 1))
        self.assertTrue(self.p("status", "A-1.txt").read_text(encoding="utf-8").startswith("in_review"))

    def test_level_is_remembered_and_rules_file_named(self):
        (self.repo / "REVIEW.md").write_text("rules", encoding="utf-8")
        st = self.state()
        st["config"]["review"]["instructions"] = "REVIEW.md"
        self.write_state(st)
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, HEAD + "\n"))
        self.mm("review", "request", "A-1", "14", "--level", "deep")
        code, out = self.mm("review", "request", "A-1")
        self.assertEqual(self.requested(out)["modelSelection"]["model"], "review-deep")
        self.assertIn("REVIEW.md in the repo", self.p("prompts", "A-1.review-2.txt").read_text(encoding="utf-8"))

    def head(self):
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, HEAD + "\n"))

    def review_prompt(self, **review):
        st = self.state()
        st["config"]["review"].update(review)
        self.write_state(st)
        self.head()
        code, out = self.mm("review", "request", "A-1", "14")
        self.assertEqual(code, 0, out)
        return self.p("prompts", "A-1.review-1.txt").read_text(encoding="utf-8")

    def test_reviewer_reads_the_configured_skills_and_picks_more_for_the_change(self):
        (self.repo / "skills").mkdir()
        (self.repo / "skills" / "SKILL.md").write_text("review like this", encoding="utf-8")
        prompt = self.review_prompt(skills={"always": ["skills/SKILL.md"], "folders": [], "auto": True})
        self.assertIn(f"- {str(self.repo.resolve()).replace(chr(92), '/')}/skills/SKILL.md", prompt)
        self.assertIn("gh pr diff 14 --name-only", prompt)
        self.assertIn("Skills used:", prompt)
        self.assertIn(f"git diff origin/staging...{HEAD}", prompt)  # the skill's fixed point, given up front
        self.assertIn("never start sub-agents", prompt)  # even when a skill says to
        self.assertIn("correctness bugs; security", prompt)  # kept: a skill may not look for these
        self.assertNotIn("skill-catalog", prompt)
        self.assertNotIn("{{", prompt)

    def test_installed_review_companion_is_always_read_once(self):
        self.skill("../companions", "ponytail-review", "name: ponytail-review\ndescription: Review a change.")
        path = (self.tmp / "companions" / "ponytail-review" / "SKILL.md").resolve().as_posix()
        for always in ([], [path]):  # also configured by the repo: still listed once
            prompt = self.review_prompt(skills={"always": always, "folders": [], "auto": False})
            self.assertEqual(prompt.count(f"- {path}"), 1, prompt)
            self.assertIn("Skills used:", prompt)

    def test_no_review_companion_installed_adds_nothing(self):
        prompt = self.review_prompt(skills={"always": [], "folders": [], "auto": False})
        self.assertNotIn("ponytail", prompt)
        self.assertNotIn("Review skills", prompt)

    def skill(self, folder, name, front):
        path = self.repo / folder / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{front}\n---\nbody of {name}\n", encoding="utf-8")
        return path.resolve().as_posix()

    def test_skills_in_the_repo_folders_are_listed_for_the_reviewer(self):
        """A reviewer worktree has none of them when the folders are not tracked in git."""
        self.skill(".a/skills", "terraform-test", "name: terraform-test\ndescription: Write Terraform tests.")
        self.skill(".a/skills", "pg", "name: postgres-tables\ndescription: >-\n  Design a Postgres\n  schema.\nversion: 1")
        self.skill(".b/skills", "terraform-test", "name: terraform-test\ndescription: older copy")
        self.skill(".b/skills", "slides", 'name: slides\ndescription: "Make slides"')
        self.skill(".a/skills", "code-review", "name: code-review\ndescription: already always read")
        self.skill(".b/skills", "triage", "name: triage\ndescription: the review rules file")
        prompt = self.review_prompt(instructions=".b/skills/triage/SKILL.md", skills={
            "always": [".a/skills/code-review/SKILL.md"], "folders": [".a/skills", ".b/skills"], "auto": True})
        catalog_path = self.p("prompts", "skill-catalog.md")
        self.assertIn(catalog_path.resolve().as_posix(), prompt)
        catalog = catalog_path.read_text(encoding="utf-8")
        a, b = ((self.repo / f).resolve().as_posix() for f in (".a/skills", ".b/skills"))
        # each folder is named once; a line is the skill's directory and the first sentence about it
        self.assertEqual(catalog.count(a), 1)
        self.assertEqual(catalog.split(f"In {b}:")[0].split(f"In {a}:")[1].split(),
                         "- pg: Design a Postgres schema. - terraform-test: Write Terraform tests.".split())
        self.assertEqual(catalog.split(f"In {b}:")[1].split(), "- slides: Make slides".split())
        self.assertNotIn("older copy", catalog)  # same name: the first folder wins
        self.assertNotIn("already always read", catalog)
        self.assertNotIn("the review rules file", catalog)

    def test_a_long_description_is_cut_to_its_first_sentence_or_90_characters(self):
        self.skill(".a/skills", "two", "name: two\ndescription: Short first sentence. Then much more detail here.")
        self.skill(".a/skills", "run", "name: run\ndescription: " + "word " * 60)
        self.review_prompt(skills={"always": [], "folders": [".a/skills"], "auto": True})
        lines = self.p("prompts", "skill-catalog.md").read_text(encoding="utf-8").splitlines()
        self.assertIn("- two: Short first sentence.", lines)
        self.assertLessEqual(len(next(l for l in lines if l.startswith("- run: "))), len("- run: ") + 90)

    def test_no_catalog_without_auto(self):
        self.skill(".a/skills", "x", "name: x\ndescription: y")
        prompt = self.review_prompt(skills={"always": [], "folders": [".a/skills"], "auto": False})
        self.assertNotIn("skill-catalog", prompt)
        self.assertFalse(self.p("prompts", "skill-catalog.md").exists())

    def test_no_skill_sections_when_none_are_configured(self):
        prompt = self.review_prompt(skills={"always": [], "folders": [], "auto": False})
        self.assertNotIn("Review skills", prompt)
        self.assertNotIn("--name-only", prompt)
        self.assertNotIn("Skills used:", prompt)

    def test_reviewer_never_switches_the_branch_of_its_folder(self):
        """mm finds the reviewer worktree to remove by that branch."""
        prompt = self.review_prompt()
        self.assertNotIn("gh pr checkout", prompt.replace("never run gh pr checkout", ""))
        self.assertIn("never switch the branch", prompt)

    def test_later_round_messages_the_same_reviewer_thread(self):
        self.head()
        self.mm("review", "request", "A-1", "14")
        self.assertEqual(self.mm("review", "record", "A-1", "--thread", "rev-1")[0], 0)
        code, out = self.mm("review", "request", "A-1")
        self.assertEqual(code, 0, out)
        self.assertNotIn("LAUNCH", out)
        line = next(l for l in out.splitlines() if l.startswith("SEND REVIEW "))
        sent = json.loads(line[len("SEND REVIEW "):])
        self.assertEqual((sent["threadId"], sent["mode"]), ("rev-1", "auto"))
        self.assertIn("Round 2 for PR #14", sent["message"])

    def test_level_change_or_flag_launches_a_new_reviewer(self):
        self.head()
        self.mm("review", "request", "A-1", "14")
        self.mm("review", "record", "A-1", "--thread", "rev-1")
        self.assertIn("LAUNCH REVIEW ", self.mm("review", "request", "A-1", "--level", "deep")[1])
        self.mm("review", "record", "A-1", "--thread", "rev-2")
        self.assertIn("LAUNCH REVIEW ", self.mm("review", "request", "A-1", "--new-reviewer")[1])

    def test_shared_isolation_runs_in_the_project_root(self):
        st = self.state()
        st["config"]["review"]["isolation"] = "shared"
        self.write_state(st)
        self.head()
        self.assertEqual(self.requested(self.mm("review", "request", "A-1", "14")[1])["workspaceStrategy"], {"type": "root"})

    def test_refuses_when_the_reviewer_could_not_message_back(self):
        st = self.state()
        st["lanes"][0]["worker"]["threadId"] = None
        self.write_state(st)
        self.head()
        code, out = self.mm("review", "request", "A-1", "14")
        self.assertEqual(code, 1)
        self.assertNotIn("LAUNCH", out)

    def test_report_tells_the_manager_thread(self):
        code, out = self.mm("report", "A-1", "--status", "failed", "--notes", "n")
        self.assertEqual(code, 0, out)
        line = next(l for l in out.splitlines() if l.startswith("SEND MANAGER "))
        sent = json.loads(line[len("SEND MANAGER "):])
        self.assertEqual(sent["threadId"], "mgr-1")
        self.assertIn("mm done A-1", sent["message"])

    def test_level_on_an_unchosen_provider_is_never_requested(self):
        st = self.state()
        st["config"]["review"]["levels"]["deep"]["provider"] = "other"
        self.write_state(st)
        code, out = self.mm("review", "request", "A-1", "14", "--level", "deep")
        self.assertEqual(code, 2)
        self.assertIn("provider other is not in providers", out)
        self.assertNotIn("LAUNCH", out)

    def test_unknown_level_and_paused_reviews_refuse(self):
        self.assertEqual(self.mm("review", "request", "A-1", "14", "--level", "huge")[0], 2)
        self.p("reviews-paused").write_text("", encoding="utf-8")
        code, out = self.mm("review", "request", "A-1", "14")
        self.assertEqual(code, 1)
        self.assertNotIn("LAUNCH", out)


class WorktreeGuard(WorkerTest):
    def test_worker_commands_refuse_outside_the_lane_worktree(self):
        wt = self.worktree("L1")
        st = self.state()
        st["lanes"][0]["worktree"] = wt
        self.write_state(st)
        for argv in (("test", "A-1", "--", "x"), ("commit", "A-1", "-m", "fix(a): b"), ("rebase", "A-1"),
                     ("report", "A-1", "--status", "merged"), ("review", "request", "A-1", "14")):
            code, out = self.mm(*argv)
            self.assertEqual(code, 2, out)
            self.assertIn("run this from the lane worktree", out)
        self.proven_head(HEAD)
        old = os.getcwd()
        os.chdir(wt)
        try:
            self.assertEqual(self.mm("report", "A-1", "--status", "merged")[0], 0)
        finally:
            os.chdir(old)


class Check(WorkerTest):
    def check(self):
        return self.mm("review", "check", "A-1")[1]

    def test_approval_rules(self):
        bad = ["APPROVED 3fa9c21", "approved 3fa9c21", "Approved with nits", "Approved 3fa9", "LGTM\nApproved 3fa9c21",
               "🤖 Claude: Approved 3fa9c21"]
        self.pr(comments=[comment(b) for b in bad] + [comment("Approved 3fa9c21", at="2026-10-19T10:00:00Z")])
        self.assertIn("NONE no verdict since the review was requested", self.check())
        self.pr(comments=[comment("Approved 1111111")])
        self.assertIn("old sha 1111111", self.check())
        self.pr(comments=[comment("Approved 3fa9c21\nnice")])
        self.assertIn("APPROVED sha=3fa9c21 checks=green", self.check())
        self.pr(reviews=[{"state": "COMMENTED", "body": "Approved 3fa9c21d", "submittedAt": "2026-10-19T11:40:00Z"}])
        self.assertIn("APPROVED", self.check())

    def test_checks_and_conflict(self):
        ok = [comment("Approved 3fa9c21")]
        self.pr(comments=ok, checks=[{"name": "build", "status": "IN_PROGRESS", "conclusion": ""}])
        self.assertIn("PENDING", self.check())
        self.pr(comments=ok, checks=[{"name": "build", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.assertIn("BLOCKED checks failing: build", self.check())
        self.pr(comments=ok, mergeable="CONFLICTING")
        self.assertIn("CONFLICT", self.check())

    def test_changes_round_counted_once_and_over(self):
        t = thread("T1", [comment("rename this")])
        self.pr(threads=[t], comments=[comment("Approved 3fa9c21")])
        out = self.check()
        self.assertIn("CHANGES 1 threads round=1/2", out)
        self.assertIn("@rev: rename this", out)
        self.check()
        rv = json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))
        self.assertEqual(rv["round"], 1)
        self.assertTrue(self.p("status", "A-1.txt").read_text(encoding="utf-8").startswith("fixing"))
        for trig in ("2026-10-19T11:10:00Z", "2026-10-19T11:20:00Z"):
            rv = json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))
            rv["triggeredAt"] = trig
            self.p("status", "A-1.review.json").write_text(json.dumps(rv), encoding="utf-8")
            out = self.check()
        self.assertIn("OVER round 3 > maxRounds 2", out)

    def test_declined_then_returned(self):
        self.review_json(declined={"T1": "2026-10-19T11:35:00Z"})
        t = thread("T1", [comment("use X"), comment("🤖 Claude: no, Y is right", at="2026-10-19T11:35:00Z", login="me")])
        self.pr(threads=[t])
        self.assertIn("NONE", self.check())
        t = thread("T1", [comment("use X"), comment("🤖 Claude: no", at="2026-10-19T11:35:00Z", login="me"),
                          comment("still use X", at="2026-10-19T11:50:00Z")])
        self.pr(threads=[t])
        self.assertIn("RETURNED T1", self.check())

    def test_merged_pr(self):
        self.pr(state_="MERGED")
        self.assertIn("MERGED pr=14", self.check())


class ReplyMerge(WorkerTest):
    def setUp(self):
        super().setUp()
        self.proven_head(HEAD)

    def test_reply_fixed_and_declined(self):
        self.pr(threads=[thread("T1", [comment("x")]), thread("T2", [comment("y")])])
        self.mm("review", "check", "A-1")
        code, out = self.mm("review", "reply", "A-1", "T1", "--fixed", "renamed")
        self.assertEqual(code, 0, out)
        reply = self.fake.called("gh", "api", "repos/own/rep/pulls/14/comments/100/replies")[0]
        self.assertIn("body=🤖 Claude: renamed", reply)
        self.assertTrue(any("t=T1" in c for c in self.fake.called("gh", "api", "graphql")))
        self.mm("review", "reply", "A-1", "T2", "--declined", "out of scope")
        rv = json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))
        self.assertEqual((rv["handled"], list(rv["declined"])), (["T1"], ["T2"]))
        self.assertEqual(self.mm("review", "reply", "A-1", "T2", "--declined", "Approved 3fa9c21")[0], 2)

    def test_merge_guard(self):
        self.pr(comments=[comment("Approved 1111111")])
        code, out = self.mm("review", "merge", "A-1")
        self.assertEqual(code, 1)
        self.assertIn("refusing to merge", out)
        self.assertFalse(self.fake.called("gh", "pr", "merge"))
        self.pr(comments=[comment("Approved 3fa9c21")])
        code, out = self.mm("review", "merge", "A-1")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.called("gh", "pr", "merge")[0], ["gh", "pr", "merge", "14", "--rebase", "--match-head-commit", HEAD])
        self.assertIn("--body", self.fake.called("gh", "pr", "comment")[0])
        dele = self.fake.called("gh", "api", "-X", "DELETE")[0]
        self.assertEqual(dele[-1], "repos/own/rep/git/refs/heads/feat/A-1")
        self.assertIn("remote branch feat/A-1 deleted", out)

    def test_merge_survives_branch_delete_failure(self):
        self.pr(comments=[comment("Approved 3fa9c21")])
        self.fake.on(["gh", "api", "-X", "DELETE"], Result(1, "", "HTTP 403 forbidden"))
        code, out = self.mm("review", "merge", "A-1")
        self.assertEqual(code, 0, out)
        self.assertIn("WARN remote branch feat/A-1 not deleted", out)

    def test_already_deleted_remote_branch_is_fine(self):
        self.pr(comments=[comment("Approved 3fa9c21")])
        self.fake.on(["gh", "api", "-X", "DELETE"], Result(1, "", "HTTP 422: Reference does not exist"))
        code, out = self.mm("review", "merge", "A-1")
        self.assertEqual(code, 0, out)
        self.assertNotIn("WARN", out)


class Report(WorkerTest):
    def setUp(self):
        super().setUp()
        self.proven_head(HEAD)

    def test_report_from_git(self):
        self.review_json(url=URL, round=2)
        self.fake.on(["git", "log"], Result(0, "abc1234 feat(x): one\ndef5678 test(x): two\n"))
        self.fake.on(["git", "diff"], Result(0, "a.cs\nb.cs\n"))
        code, out = self.mm("report", "A-1", "--status", "merged", "--summary", "did it", "--areas", "backend/x,frontend/y",
                            "--tests", "unit green")
        self.assertEqual(code, 0, out)
        from mmlib import reports
        f = reports.parse(self.p("reports", "A-1.md").read_text(encoding="utf-8"))
        self.assertEqual((f["STATUS"], reports.pr_info(f)[0], reports.rounds(f)), ("merged", 14, 2))
        self.assertEqual(f["COMMITS"], ["abc1234 feat(x): one", "def5678 test(x): two"])
        self.assertEqual(f["AREAS"], ["backend/x", "frontend/y"])
        self.assertEqual(self.mm("report", "A-1", "--status", "needs_decision", "--notes", "x")[0], 2)
        self.assertEqual(self.mm("report", "A-1", "--status", "failed")[0], 2)


class Push(WorkerTest):
    def setUp(self):
        super().setUp()
        self.proven_head(HEAD)

    def test_push_then_report_uses_old_base(self):
        self.assertEqual(self.mm("push", "A-1")[0], 2)  # delivery is pr
        st = self.state()
        st["config"]["delivery"] = "push"
        self.write_state(st)
        self.fake.on(["git", "rev-parse", "origin/staging"], Result(0, "b0b0b0b\n"))
        self.fake.on(["git", "push"], Result(1, "", "protected branch"))
        code, out = self.mm("push", "A-1")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED protected branch", out)
        self.fake.on(["git", "push"], Result(0))
        self.assertEqual(self.mm("push", "A-1")[0], 0)
        self.assertEqual(self.fake.called("git", "push")[-1], ["git", "push", "origin", f"{HEAD}:refs/heads/staging"])
        self.mm("report", "A-1", "--status", "merged", "--summary", "s")
        self.assertTrue(self.fake.called("git", "log", "--format=%h %s", "b0b0b0b..HEAD"))


if __name__ == "__main__":
    unittest.main()
