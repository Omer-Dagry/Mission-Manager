"""mm talks to t3code through its CLI where it can, and prints the tool call for the agent where it cannot."""
import json
import unittest
from pathlib import Path
from unittest import mock

from helpers import MMTest, lane, mission, state
from mmlib import emulator, run, t3
from mmlib.run import Result

HEAD = "3fa9c21d00aa"
CLI = "t3-cli"


def ok(**data):
    return Result(0, json.dumps(data))


def shown(status):
    return ok(thread={"status": status}, messages=[], error=None)


class CliTest(MMTest):
    def setUp(self):
        super().setUp()
        self.use_cli()
        spawn = mock.patch.object(emulator, "spawn_detached", return_value=4242)  # mm watch: never a real process
        self.spawn = spawn.start()
        self.addCleanup(spawn.stop)
        self.write_state(state([mission("A-1", "L1", "running", branch="feat/A-1")],
                               [lane("L1", ["A-1"], "A-1", thread="worker-1")], maxTests=1, minFreeRamGb=0))
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, HEAD + "\n"))

    def use_cli(self):
        patch = mock.patch.object(t3, "find", return_value=CLI)
        patch.start()
        self.addCleanup(patch.stop)

    def sent(self):
        """[(thread id, message)] for every `t3 thread send`."""
        return [(args[-2], text) for args, text in self.fake.inputs if args[:3] == [CLI, "thread", "send"]]


class Send(CliTest):
    def test_the_worker_report_reaches_the_manager_without_the_agent(self):
        self.fake.on([CLI, "thread", "send"], ok(threadId="mgr-1"))
        code, out = self.mm("report", "A-1", "--status", "failed", "--notes", "n")
        self.assertEqual(code, 0, out)
        self.assertNotIn("SEND MANAGER", out)
        self.assertNotIn("t3_thread_send", out)
        self.assertEqual(self.sent(), [("mgr-1", "Worker A-1 wrote its report (failed). Run: mm done A-1")])

    def test_the_message_goes_on_stdin_never_on_the_command_line(self):
        t3.send("th-1", 'say "a & b" > out\nsecond line')
        self.assertEqual(self.fake.calls[-1], [CLI, "thread", "send", "--json", "th-1", "-"])
        self.assertEqual(self.fake.inputs[-1][1], 'say "a & b" > out\nsecond line')

    def test_a_failed_send_falls_back_to_the_tool_call(self):
        self.fake.on([CLI, "thread", "send"], Result(1, "", "server is not running"))
        code, out = self.mm("report", "A-1", "--status", "failed", "--notes", "n")
        self.assertEqual(code, 0, out)
        self.assertIn("SEND MANAGER {", out)
        self.assertIn("server is not running", out)

    def test_an_argument_a_batch_file_could_run_is_refused(self):
        with self.assertRaises(t3.Failed):
            t3.send("th&calc", "hi")
        self.assertEqual(self.fake.calls, [])

    def test_dry_run_sends_nothing(self):
        code, out = self.mm("sync", "worker-1=completed", "--dry-run")
        self.assertEqual(code, 0, out)
        self.mm("report", "A-1", "--status", "failed", "--notes", "n", "--dry-run")
        self.assertEqual(self.sent(), [])


class ReviewLaunch(CliTest):
    def request(self, isolation="worktree"):
        st = self.state()
        st["config"]["review"]["isolation"] = isolation
        self.write_state(st)
        code, out = self.mm("review", "request", "A-1", "14")
        self.assertEqual(code, 0, out)
        return out

    def starts(self):
        return [args for args in self.fake.calls if args[:3] == [CLI, "thread", "start"]]

    def reviewer(self):
        return json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))["reviewer"]["thread"]

    def test_mm_launches_the_reviewer_in_a_new_worktree_and_records_it(self):
        self.fake.on([CLI, "thread", "start"], ok(threadId="rev-9"))
        out = self.request()
        self.assertNotIn("LAUNCH", out)
        self.assertNotIn("mm review record", out)
        self.assertEqual(self.reviewer(), "rev-9")
        args = self.starts()[0]
        flags = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i].startswith("--")}
        self.assertEqual((flags["--provider"], flags["--model"], flags["--worktree"]),
                         ("prov", "review-standard", "origin/staging"))
        self.assertTrue(flags["--branch"].startswith("mm/review-a-1-1-"))
        self.assertEqual(flags["--title"], "mm review #14 A-1")
        self.assertEqual(args[-2:], [Path(self.repo).resolve().as_posix(), "-"])
        self.assertIn("This is your assignment", self.fake.inputs[self.fake.calls.index(args)][1])
        self.assertTrue(self.fake.called("git", "fetch", "origin", "staging"))

    def test_model_options_are_passed(self):
        st = self.state()
        st["config"]["review"]["levels"]["standard"]["options"] = {"effort": "high", "fast": True}
        self.write_state(st)
        self.fake.on([CLI, "thread", "start"], ok(threadId="rev-9"))
        self.request()
        args = self.starts()[0]
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a == "--option"], ["effort=high", "fast=true"])

    def test_a_shared_reviewer_still_needs_the_agent(self):
        """The CLI cannot put a thread in the project folder."""
        out = self.request("shared")
        self.assertIn("LAUNCH REVIEW {", out)
        self.assertEqual(self.starts(), [])

    def test_a_failed_launch_falls_back_to_the_tool_call(self):
        self.fake.on([CLI, "thread", "start"], Result(1, "", "unknown project"))
        out = self.request()
        self.assertIn("LAUNCH REVIEW {", out)
        self.assertIn("mm review record A-1", out)

    def test_a_timed_out_launch_does_not_invite_a_second_reviewer(self):
        self.fake.on([CLI, "thread", "start"], Result(124, "", "t3-cli: timeout after 180s"))
        out = self.request()
        self.assertNotIn("LAUNCH", out)
        self.assertIn('t3_thread_list titleContains "mm review #14 A-1"', out)

    def test_a_second_reviewer_is_not_started_while_the_first_is_still_working(self):
        """The worker asks for one when a check finds no verdict: a reviewer that has not posted yet looks the same."""
        self.fake.on([CLI, "thread", "start"], ok(threadId="rev-9"))
        self.request()
        self.fake.on([CLI, "thread", "show"], shown("running"))
        code, out = self.mm("review", "request", "A-1", "--new-reviewer")
        self.assertEqual(code, 1, out)
        self.assertIn("still running", out)
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.reviewer(), "rev-9")
        self.fake.on([CLI, "thread", "show"], shown("completed"))
        self.fake.on([CLI, "thread", "start"], ok(threadId="rev-10"))
        self.assertEqual(self.mm("review", "request", "A-1", "--new-reviewer")[0], 0)
        self.assertEqual(self.reviewer(), "rev-10")

    def test_the_next_round_goes_to_the_same_reviewer(self):
        self.fake.on([CLI, "thread", "start"], ok(threadId="rev-9"))
        self.request()
        out = self.mm("review", "request", "A-1")[1]
        self.assertNotIn("SEND REVIEW", out)
        self.assertEqual([thread for thread, _ in self.sent()], ["rev-9"])


class Sync(CliTest):
    def setUp(self):
        super().setUp()
        self.p("status", "A-1.review.json").write_text(json.dumps(
            {"pr": 3, "awaiting": True, "reviewer": {"thread": "rev-1", "level": "standard"}, "round": 0,
             "handled": [], "declined": {}}), encoding="utf-8")

    def statuses(self, **by_thread):
        for name, status in by_thread.items():
            self.fake.on([CLI, "thread", "show", "--json", "--messages", "0", name.replace("_", "-")], shown(status))

    def test_looks_up_the_statuses_and_continues_a_stopped_reviewer_itself(self):
        self.statuses(worker_1="completed", rev_1="interrupted")
        code, out = self.mm("sync")
        self.assertEqual(code, 0, out)
        self.assertIn("STOPPED A-1 reviewer interrupted", out)
        self.assertNotIn("TODO", out)
        self.assertNotIn("SEND", out)
        self.assertEqual([thread for thread, _ in self.sent()], ["rev-1"])

    def test_healthy_run_reports_ok(self):
        self.statuses(worker_1="running", rev_1="completed")
        out = self.mm("sync")[1]
        self.assertIn("OK A-1 worker running", out)
        self.assertEqual(self.sent(), [])

    def test_a_status_it_cannot_read_is_left_to_the_agent(self):
        self.fake.on([CLI, "thread", "show"], Result(1, "", "no longer available"))
        out = self.mm("sync")[1]
        self.assertIn("CHECK A-1 worker=worker-1 reviewer=rev-1", out)
        self.assertIn("mm sync worker-1=<status> rev-1=<status>", out)


class Find(unittest.TestCase):
    def setUp(self):
        self.addCleanup(run.set_tools, None)

    def test_the_configured_path_wins(self):
        run.set_tools({"t3": "X:/t3/bin/t3.cmd"})
        self.assertEqual(t3.find(), "X:/t3/bin/t3.cmd")

    def test_none_when_there_is_no_cli(self):
        run.set_tools(None)
        with mock.patch("shutil.which", return_value=None), \
                mock.patch.object(Path, "home", return_value=Path("no-such-home")):
            self.assertIsNone(t3.find())


if __name__ == "__main__":
    unittest.main()
