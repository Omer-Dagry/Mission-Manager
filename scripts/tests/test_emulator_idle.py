"""mm closes an emulator it booted once idle; never one in use or one it did not boot. No real adb/emulator."""
from datetime import timedelta
from unittest import mock

from helpers import NOW, MMTest, lane, mission, state, base_config, emulator_cfg
from mmlib import clock, emulator, procs, worker
from mmlib.fsio import dump_json
from mmlib.run import Result

CFG = base_config()
ADB = emulator.adb_exe(CFG)
OURS = "boot-a"


class Idle(MMTest):
    def setUp(self):
        super().setUp()
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1")]))
        self.live = OURS  # boot id of the online emulator; None = not listed
        self.adb_ok = True
        self.driven = False
        self.started = []
        self.patches = [
            mock.patch.object(worker, "own_scope", lambda: []),
            mock.patch.object(emulator, "device_driven", lambda table=None: self.driven),
            mock.patch.object(emulator, "spawn_detached", lambda args, log_path=None: self.started.append(args) or 1),
        ]
        for p in self.patches:
            p.start()
        self.fake.on([ADB, "-s", "emulator-5554", "emu", "kill"], self.killed)
        self.fake.on([ADB, "devices"], lambda a, cwd: Result(0 if self.adb_ok else 1, "List of devices attached\n"
                     + ("emulator-5554\tdevice\n" if self.live else "")))
        self.fake.on([ADB, "-s", "emulator-5554", "shell"], lambda a, cwd: Result(0, f"{self.live}\n"))
        self.ctx = self.make_ctx()
        self.p("locks").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        super().tearDown()

    def make_ctx(self):
        captured = {}

        def grab(ctx, args):
            captured["ctx"] = ctx
            return 0
        with mock.patch.object(worker, "cmd_emulator", grab):
            self.mm("emulator", "ensure")
        return captured["ctx"]

    def killed(self, args, cwd):
        self.live = None
        return Result(0, "OK")

    def own(self, idle_min):
        dump_json(worker.owned_path(self.ctx), {"serial": "emulator-5554", "bootId": OURS})
        worker.last_use_path(self.ctx).write_text(clock.iso(NOW - timedelta(minutes=idle_min)), encoding="utf-8")

    def step(self):
        return worker.reap_step(self.ctx, CFG)

    def kills(self):
        return [c for c in self.fake.calls if c[-2:] == ["emu", "kill"]]

    def assert_locks_free(self):
        for name in ("emulator.lock", "emulator-boot.lock"):
            self.assertFalse(self.p("locks", name).exists(), name)

    def test_idle_owned_emulator_is_closed_and_locks_released(self):
        self.own(idle_min=6)
        self.assertEqual(self.step(), "closed")
        self.assertEqual(len(self.kills()), 1)
        self.assertFalse(worker.owned_path(self.ctx).exists())
        self.assert_locks_free()

    def test_recently_used_is_kept(self):
        self.own(idle_min=2)
        self.assertEqual(self.step(), "idle")
        self.assertEqual(self.kills(), [])
        self.assert_locks_free()

    def test_gate_or_boot_lock_held_by_live_process_blocks_close(self):
        for name in ("emulator.lock", "emulator-boot.lock"):
            self.own(idle_min=60)
            held = self.p("locks", name)
            held.write_text(f"B-9 {clock.iso()} {worker.self_token()}", encoding="utf-8")
            self.assertEqual(self.step(), "busy", name)
            self.assertEqual(self.kills(), [])
            self.assertTrue(held.read_text(encoding="utf-8").startswith("B-9 "), name)  # never clobbered
            held.unlink()
            self.assert_locks_free()
            self.assertEqual(self.step(), "idle", name)  # idle window restarts after the busy pass

    def test_device_driven_outside_the_lock_blocks_close(self):
        self.own(idle_min=60)
        self.driven = True
        self.assertEqual(self.step(), "busy")
        self.assertEqual(self.kills(), [])
        self.assert_locks_free()

    def test_emulator_mm_did_not_boot_is_never_closed(self):
        self.assertEqual(self.step(), "gone")  # no marker
        self.own(idle_min=60)
        self.live = "boot-b"  # ours exited, someone else's runs
        self.assertEqual(self.step(), "gone")
        self.assertEqual(self.kills(), [])
        self.assertFalse(worker.owned_path(self.ctx).exists())

    def test_boot_records_ownership_and_starts_reaper_online_does_not_own(self):
        with mock.patch.object(emulator, "ensure", return_value=("emulator-5554", "online")):
            worker.ensure_emulator(self.ctx, CFG, "A-1")
        self.assertFalse(worker.owned_path(self.ctx).exists())
        self.assertEqual(self.started, [])
        with mock.patch.object(emulator, "ensure", return_value=("emulator-5554", "booted")):
            worker.ensure_emulator(self.ctx, CFG, "A-1")
        self.assertTrue(worker.owned_path(self.ctx).exists())
        self.assertEqual(self.started[-1][-2:], ["emulator", "reap"])

    def test_adb_hiccup_keeps_the_marker(self):
        self.own(idle_min=60)
        self.adb_ok = False
        self.assertEqual(self.step(), "busy")
        self.assertTrue(worker.owned_path(self.ctx).exists())
        self.assertEqual(self.kills(), [])

    def test_disabled_by_config(self):
        self.own(idle_min=60)
        worker.start_reaper(self.ctx, base_config(emulator=emulator_cfg(idleCloseMin=0)))
        self.assertEqual(self.started, [])
        self.assertEqual(worker.reap(self.ctx, base_config(emulator=emulator_cfg(idleCloseMin=0))), 0)
        self.assertEqual(self.kills(), [])


class Drivers(MMTest):
    def driven(self, name, cmdline):
        table = procs.ProcTable([(5, 1, name), (1, 0, "explorer.exe")], {5: 0.0, 1: 0.0}.get)  # live parent
        with mock.patch.object(emulator, "_cmdlines", return_value={5: cmdline} if cmdline else {}):
            return emulator.device_driven(table)

    def test_device_users_detected(self):
        for name, line in (("dart.exe", "dart flutter_tools.snapshot test integration_test/app_test.dart -d emulator-5554"),
                           ("adb.exe", "adb.exe -s emulator-5554 shell input tap 1 1"),
                           ("adb.exe", r'"X:\Sdk\platform-tools\adb.exe" logcat'),
                           ("dart.exe", r"dart.exe X:\flutter\flutter_tools.snapshot run -t lib/main.dart"),
                           ("cmd.exe", r"cmd /c flutter.bat run")):
            self.assertTrue(self.driven(name, line), line)

    def test_background_tools_are_not_device_users(self):
        for name, line in (("adb.exe", "adb -L tcp:5037 fork-server server --reply-fd 620"),
                           ("dart.exe", "dart.exe language-server --protocol=lsp"),
                           ("dart.exe", "dart flutter_tools.snapshot test ../../tests/frontend"),
                           ("pwsh.exe", "pwsh -NoProfile -File ./tests/run_all_tests.ps1 -SkipUiTests")):
            self.assertFalse(self.driven(name, line), line)

    def test_logcat_left_by_a_dead_parent_is_ignored_but_not_a_live_one(self):
        line = "adb.exe -s emulator-5554 shell -x logcat -v time -T \'12-01 10:47:27.806\'"
        for rows, expected in (([(5, 99, "adb.exe")], False), ([(5, 99, "adb.exe"), (99, 1, "dart.exe")], True)):
            table = procs.ProcTable(rows, {5: 0.0, 99: 0.0}.get)
            with mock.patch.object(emulator, "_cmdlines", return_value={5: line}):
                self.assertEqual(emulator.device_driven(table), expected, rows)

    def test_other_orphaned_device_commands_still_count(self):
        table = procs.ProcTable([(5, 99, "adb.exe")], {5: 0.0}.get)
        with mock.patch.object(emulator, "_cmdlines", return_value={5: "adb.exe -s emulator-5554 shell input tap 1 1"}):
            self.assertTrue(emulator.device_driven(table))

    def test_unreadable_command_lines_count_as_busy(self):
        self.assertTrue(self.driven("adb.exe", ""))
