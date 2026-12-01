"""`mm watch`: finds stopped threads without any model, and messages the manager only when it has to act."""
import json
import unittest
from datetime import timedelta
from unittest import mock

from helpers import NOW, MMTest, lane, mission, state
from mmlib import clock, config as C, emulator, paths, t3, watch
from mmlib.run import Result

CLI = "t3-cli"


class WatchTest(MMTest):
    def setUp(self):
        super().setUp()
        self.threads = {"mgr-1": {"status": "idle"}, "th1": {"status": "running"}}
        self.sent = []
        patches = [mock.patch.object(t3, "find", return_value=CLI),
                   mock.patch.object(emulator, "spawn_detached", return_value=4242)]
        self.spawn = [p.start() for p in patches][1]
        for p in patches:
            self.addCleanup(p.stop)
        self.fake.on([CLI, "thread", "show"], self.show)
        self.fake.on([CLI, "thread", "send"], self.send)
        self.setup_run()

    def setup_run(self, status="running", reviewer=None, **config):
        wt = self.worktree("L1")
        config.setdefault("checkInSeconds", 300)
        self.write_state(state([mission("A-1", "L1", status)], [lane("L1", ["A-1"], "A-1", wt, "th1")], **config))
        if reviewer:
            self.p("status", "A-1.review.json").write_text(json.dumps(
                {"pr": 3, "awaiting": True, "reviewer": {"thread": "rev-1", "level": "standard"}, "round": 0,
                 "handled": [], "declined": {}}), encoding="utf-8")
            self.threads["rev-1"] = {"status": reviewer}

    def show(self, args, cwd):
        info = self.threads.get(args[-1])
        if info is None:
            return Result(1, "", "no longer available")
        return Result(0, json.dumps({"thread": {"latestRunId": "run:1", "pendingBackgroundTasks": [], **info}}))

    def send(self, args, cwd):
        self.sent.append((args[-2], self.fake.inputs[-1][1]))
        return Result(0, "{}")

    def tick(self):
        return watch.tick(paths.discover(str(self.repo)))

    def later(self, **delta):
        self.now = getattr(self, "now", NOW) + timedelta(**delta)
        clock.set_now(self.now)

    def twice(self):
        """A finding counts once it is still there on the next look."""
        self.tick()
        self.later(seconds=90)
        return self.tick()


class Tick(WatchTest):
    def test_a_healthy_run_costs_no_message(self):
        self.assertEqual(self.twice(), 300)
        self.assertEqual(self.sent, [])

    def test_a_stopped_worker_is_confirmed_then_reported_once(self):
        self.threads["th1"] = {"status": "interrupted"}
        self.assertEqual(self.tick(), watch.CONFIRM_SEC)
        self.assertEqual(self.sent, [])  # could be a handoff in progress
        self.later(seconds=90)
        self.assertEqual(self.tick(), 300)
        self.assertEqual([to for to, _ in self.sent], ["mgr-1"])
        self.assertIn("mm resume A-1 --kind stuck", self.sent[0][1])
        self.later(minutes=5)
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def test_reminds_hourly_and_gives_up_after_three_messages(self):
        self.threads["th1"] = {"status": "interrupted"}
        self.twice()
        for _ in range(5):
            self.later(minutes=61)
            self.tick()
        self.assertEqual(len(self.sent), 3)

    def test_a_thread_that_ran_again_and_stopped_is_news(self):
        self.threads["th1"] = {"status": "interrupted"}
        self.twice()
        self.threads["th1"] = {"status": "interrupted", "latestRunId": "run:2"}
        self.twice()
        self.assertEqual(len(self.sent), 2)

    def test_repeated_stops_end_in_a_question_for_the_user(self):
        for run in range(1, 5):
            self.threads["th1"] = {"status": "interrupted", "latestRunId": f"run:{run}"}
            self.twice()
        self.assertIn("stopped 4 times in a row", self.sent[-1][1])

    def stop_work_cycles(self, healthy_minutes):
        for run in range(1, 6):
            self.threads["th1"] = {"status": "interrupted", "latestRunId": f"run:{run}"}
            self.twice()
            self.threads["th1"] = {"status": "running", "latestRunId": f"run:{run}b"}
            for _ in range(healthy_minutes + 1):
                self.later(minutes=1)
                self.tick()
        return " ".join(text for _, text in self.sent)

    def test_stops_with_long_healthy_spells_between_are_not_in_a_row(self):
        self.assertNotIn("in a row", self.stop_work_cycles(healthy_minutes=watch.HEALTHY_MIN))
        self.assertEqual(len(self.sent), 5)

    def test_a_thread_that_only_runs_briefly_between_stops_still_ends_in_a_question(self):
        """With short intervals the watcher sees every brief run: that alone is not progress."""
        self.assertIn("stopped 4 times in a row", self.stop_work_cycles(healthy_minutes=2))

    def test_a_healthy_look_changes_no_state(self):
        before = self.p("state.json").stat().st_mtime_ns
        self.twice()
        self.assertEqual(self.p("state.json").stat().st_mtime_ns, before)

    def test_one_list_call_covers_every_thread_of_the_project(self):
        self.setup_run(reviewer="running")
        listed = [{"threadId": t, "status": "running", "latestRunId": "run:1", "pendingBackgroundTasks": []}
                  for t in ("th1", "rev-1")]
        self.fake.on([CLI, "thread", "list"], Result(0, json.dumps(listed)))
        self.tick()
        self.assertEqual(len(self.fake.called(CLI, "thread", "list")), 1)
        self.assertEqual([c[-1] for c in self.fake.called(CLI, "thread", "show")], ["mgr-1"])  # not in that project

    def test_looks_every_30_seconds_by_default(self):
        self.setup_run(checkInSeconds=C.template()["checkInSeconds"])
        self.assertEqual(self.tick(), 30)

    def test_a_listed_thread_with_background_work_has_not_stopped(self):
        self.fake.on([CLI, "thread", "list"], Result(0, json.dumps(
            [{"threadId": "th1", "status": "completed", "pendingBackgroundTasks": [{"id": "tests"}]}])))
        self.twice()
        self.assertEqual(self.sent, [])

    def test_a_busy_manager_is_not_interrupted(self):
        self.threads.update({"th1": {"status": "failed"}, "mgr-1": {"status": "running"}})
        self.twice()
        self.assertEqual(self.sent, [])
        self.assertNotIn("stalls", self.state()["missions"][0])
        self.threads["mgr-1"] = {"status": "completed"}
        self.later(minutes=5)
        self.tick()
        self.assertEqual([to for to, _ in self.sent], ["mgr-1"])

    def test_a_stopped_reviewer_is_continued_without_the_manager(self):
        self.setup_run(reviewer="interrupted")
        self.threads["th1"] = {"status": "completed"}
        self.twice()
        self.assertEqual([to for to, _ in self.sent], ["rev-1"])
        self.assertIn("Your context is intact", self.sent[0][1])

    def test_a_worker_its_reviewer_never_woke_is_woken_without_the_manager(self):
        self.setup_run(reviewer="completed")
        self.threads["th1"] = {"status": "completed"}
        self.twice()
        self.assertEqual([to for to, _ in self.sent], ["th1"])

    def test_a_thread_with_background_work_has_not_stopped(self):
        self.threads["th1"] = {"status": "completed", "pendingBackgroundTasks": [{"id": "tests"}]}
        self.twice()
        self.assertEqual(self.sent, [])

    def test_unreadable_statuses_are_not_stops(self):
        del self.threads["th1"]
        self.assertEqual(self.twice(), 300)
        self.assertEqual(self.sent, [])

    def test_a_failed_message_is_tried_again(self):
        self.threads["th1"] = {"status": "interrupted"}
        self.fake.on([CLI, "thread", "send"], Result(1, "", "server down"), self.send)
        self.twice()
        self.assertEqual(self.sent, [])
        self.later(minutes=5)
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def test_a_report_nobody_acted_on_reaches_the_manager(self):
        self.report("A-1", "STATUS: failed\nNOTES: x\n")
        self.twice()
        self.assertIn("mm done A-1", self.sent[0][1])

    def test_a_reset_usage_limit_reaches_the_manager(self):
        self.setup_run(status="waiting_limit")
        st = self.state()
        st["missions"][0]["resumeAt"] = "2026-10-19T11:00:00Z"
        self.write_state(st)
        self.twice()
        self.assertIn("mm resume A-1 --kind limit", self.sent[0][1])

    def test_ends_when_nothing_is_left_to_watch(self):
        self.setup_run(status="needs_decision")
        self.assertIsNone(self.tick())


class Lifetime(WatchTest):
    def record(self):
        return json.loads(self.p("watch.json").read_text(encoding="utf-8"))

    def ensure(self):
        code, out = self.mm("watch", "start")
        self.assertEqual(code, 0, out)
        return out

    def test_starts_one_hidden_detached_watcher(self):
        self.assertIn("OK watcher started", self.ensure())
        args, kwargs = self.spawn.call_args
        self.assertEqual(args[0][-3:], ["run", "--token", self.record()["token"]])
        self.assertTrue(kwargs["hidden_console"])
        self.ensure()
        self.assertEqual(self.spawn.call_count, 1)

    def test_a_dead_watcher_is_replaced(self):
        self.ensure()
        self.later(minutes=11)
        self.ensure()
        self.assertEqual(self.spawn.call_count, 2)

    def test_a_watcher_whose_process_is_gone_is_replaced_at_once(self):
        self.ensure()
        rec = self.record()
        self.p("watch.json").write_text(json.dumps({**rec, "pid": 999999}), encoding="utf-8")
        with mock.patch.object(watch, "pid_exists", return_value=False):
            self.ensure()
        self.assertEqual(self.spawn.call_count, 2)

    def test_none_when_turned_off_or_when_nothing_runs(self):
        self.setup_run(checkInSeconds=None)
        self.ensure()
        self.setup_run(status="needs_decision")
        self.ensure()
        self.spawn.assert_not_called()

    def test_without_the_cli_the_scheduled_check_in_is_asked_for(self):
        with mock.patch.object(t3, "find", return_value=None):
            out = self.ensure()
        self.assertIn("schedule_task, interval 900000 ms", out)  # every run wakes a model: never the 30s
        self.spawn.assert_not_called()

    def test_sync_restarts_it(self):
        self.mm("sync")
        self.assertEqual(self.spawn.call_count, 1)

    def test_the_loop_ends_itself_and_clears_its_record(self):
        self.ensure()
        token = self.record()["token"]
        self.setup_run(status="needs_decision")
        code, out = self.mm("watch", "run", "--token", token)
        self.assertEqual(code, 0, out)
        self.assertFalse(self.p("watch.json").exists())

    def test_the_loop_ends_when_stopped(self):
        self.ensure()
        token = self.record()["token"]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            self.assertLess(len(sleeps), 3, "kept running after stop")
            self.mm("watch", "stop")

        clock.set_sleep(sleep)
        self.assertEqual(self.mm("watch", "run", "--token", token)[0], 0)
        self.assertEqual(len(sleeps), 1)

    def wipe(self):
        """Everything under .missions deleted at once, the watcher's own record included."""
        for name in ("state.json", "config.json", "manager-thread", "watch.json", "watch-memory.json"):
            self.p(name).unlink(missing_ok=True)

    def test_losing_the_run_files_is_an_alarm_not_a_stop(self):
        self.ensure()
        token = self.record()["token"]
        clock.set_sleep(lambda seconds: self.wipe())
        self.assertEqual(self.mm("watch", "run", "--token", token)[0], 0)
        self.assertEqual([to for to, _ in self.sent], ["mgr-1"])  # the thread id was read before the files went
        self.assertIn("state.json no longer exists", self.sent[0][1])
        self.assertIn("do not dispatch", self.sent[0][1])

    def test_a_wipe_before_the_first_look_is_also_told(self):
        self.ensure()
        token = self.record()["token"]
        self.p("state.json").unlink()
        self.assertEqual(self.mm("watch", "run", "--token", token)[0], 0)
        self.assertEqual([to for to, _ in self.sent], ["mgr-1"])

    def test_a_deliberate_stop_tells_nobody(self):
        self.test_the_loop_ends_when_stopped()
        self.assertEqual(self.sent, [])

    def test_a_replaced_watcher_exits_at_once(self):
        self.ensure()
        self.assertEqual(self.mm("watch", "run", "--token", "old")[0], 0)
        self.assertEqual(self.sent, [])
        self.assertTrue(self.p("watch.json").exists())


if __name__ == "__main__":
    unittest.main()
