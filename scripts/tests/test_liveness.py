import unittest
from datetime import timedelta
from unittest import mock

from helpers import NOW, MMTest, agents_json, lane, mission, state
from mmlib import clock, liveness, manager


def ago(minutes):
    return NOW - timedelta(minutes=minutes)


class LastActivity(unittest.TestCase):
    def setUp(self):
        clock.set_now(NOW)

    def tearDown(self):
        clock.set_now(None)

    def test_newest_signal_wins(self):
        self.assertEqual(liveness.last_activity(ago(30), ago(3)), (ago(3), "transcript"))
        self.assertEqual(liveness.last_activity(ago(1), ago(3)), (ago(1), "hb"))
        self.assertEqual(liveness.last_activity(None, ago(7)), (ago(7), "transcript"))

    def test_running_tool_is_now_until_cap(self):
        self.assertEqual(liveness.last_activity(ago(40), ago(25), ago(20), cap_min=60), (NOW, "tool"))
        self.assertEqual(liveness.last_activity(ago(90), ago(80), ago(80), cap_min=60), (ago(20), "tool"))

    def test_dispatch_only_without_other_signals(self):
        self.assertEqual(liveness.last_activity(None, None, None, ago(5)), (ago(5), "dispatch"))
        self.assertEqual(liveness.last_activity(ago(50), None, None, ago(5)), (ago(50), "hb"))
        self.assertEqual(liveness.last_activity(), (None, None))


class ToolShells(unittest.TestCase):
    def table(self, rows, starts):
        return liveness.ProcTable(rows, starts.get)

    def test_newest_shell_after_startup_grace(self):
        t = self.table([(10, 1, "claude.exe"), (11, 10, "cmd.exe"), (12, 10, "pwsh.exe"), (13, 10, "bash.exe"),
                        (14, 10, "git.exe"), (15, 13, "dotnet.exe")],
                       {10: 1000, 11: 1005, 12: 1600, 13: 2000, 14: 3000, 15: 2001})
        self.assertEqual(t.newest_tool_shell(10), 2000)  # MCP cmd.exe at +5 s ignored, git.exe not a shell

    def test_only_mcp_children_or_reused_pid(self):
        t = self.table([(10, 1, "claude.exe"), (11, 10, "cmd.exe"), (12, 10, "pwsh.exe")],
                       {10: 1000, 11: 1010, 12: 500})  # 12 older than its parent: reused parent pid
        self.assertIsNone(t.newest_tool_shell(10))
        self.assertIsNone(t.newest_tool_shell(99))


class Thresholds(unittest.TestCase):
    def test_defaults_legacy_and_independent_idle(self):
        self.assertEqual(manager.stale_thresholds({"staleBusyMin": 15, "stuckIdleMin": 20}), (15, 20))
        self.assertEqual(manager.stale_thresholds({"staleBusyMin": None, "review": {"timeoutMin": 10}}), (25, 20))
        self.assertEqual(manager.stale_thresholds({}), (45, 20))


class StatusLiveness(MMTest):
    def setup_busy(self, hb_min, **cfg):
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1", None, "s1")],
                               staleBusyMin=15, **cfg))
        self.fake.on(["claude", "agents"], agents_json(
            {"id": "s1", "sessionId": "uuid-s1", "pid": 10, "status": "busy", "state": "working"}))
        self.heartbeat("A-1", "implementing", hb_min)

    def status(self, transcript=None, shell_start=None):
        starts = {10: ago(300).timestamp()}
        rows = [(10, 1, "claude.exe")]
        if shell_start is not None:
            rows.append((11, 10, "pwsh.exe"))
            starts[11] = shell_start.timestamp()
        with mock.patch.object(liveness, "transcript_mtime", return_value=transcript), \
                mock.patch.object(liveness, "proc_table", return_value=liveness.ProcTable(rows, starts.get)):
            return self.mm("status")[1]

    def test_fresh_transcript_keeps_busy_worker_alive(self):
        self.setup_busy(40)
        out = self.status(transcript=ago(2))
        self.assertIn("hb=40m act=2m via transcript", out)
        self.assertNotIn("STALE", out)

    def test_running_tool_keeps_silent_worker_alive(self):
        self.setup_busy(40)
        out = self.status(transcript=ago(30), shell_start=ago(25))
        self.assertIn("act=0m via tool", out)
        self.assertNotIn("STALE", out)

    def test_silent_worker_is_stale(self):
        self.setup_busy(40)
        out = self.status(transcript=ago(20))
        self.assertIn("act=20m via transcript session=s1 busy STALE busy", out)

    def test_tool_capped(self):
        self.setup_busy(90, liveToolMaxMin=60)
        out = self.status(transcript=ago(80), shell_start=ago(80))
        self.assertIn("act=20m via tool session=s1 busy STALE busy", out)

    def test_watch_wakes_once_for_stale_busy(self):
        self.setup_busy(40)
        seen = set()
        with mock.patch.object(liveness, "transcript_mtime", return_value=ago(20)), \
                mock.patch.object(liveness, "proc_table", return_value=None):
            ctx = manager_ctx(self)
            self.assertEqual(manager._newly_stuck(ctx, seen), ["A-1"])
            self.assertEqual(manager._newly_stuck(ctx, seen), [])
        with mock.patch.object(liveness, "transcript_mtime", return_value=ago(1)):
            self.assertEqual(manager._newly_stuck(ctx, seen), [])
        self.assertEqual(seen, set())


def manager_ctx(test):
    from mmlib import paths
    return paths.discover(str(test.repo))


if __name__ == "__main__":
    unittest.main()
