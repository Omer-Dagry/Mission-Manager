"""One emulator machine-wide: emulator lock in mm test, mm emulator ensure, duplicate WARN. No real adb/emulator."""
from unittest import mock

from helpers import NOW, MMTest, base_config, emulator_cfg, lane, mission, state
from mmlib import clock, config, dispatch, emulator, procs, run, worker
from mmlib import state as S
from mmlib.emulator import emulator_processes as REAL_PROCS  # bound before helpers patch the module attribute
from mmlib.run import Result

CFG = base_config()
ADB = emulator.adb_exe(CFG)
GATE = "pwsh -NoProfile -File ./tests/run_all_tests.ps1 -SkipSlowSuite"
T0 = NOW.timestamp()


def table(*rows):
    """rows: (pid, ppid, name, started_epoch)."""
    return procs.ProcTable([r[:3] for r in rows], {r[0]: r[3] for r in rows}.get)


class EmulatorTest(MMTest):
    def setUp(self):
        super().setUp()
        # frontend mission (areas): the emulator lane runs; non-frontend ones skip it (FrontendWaiver below)
        self.write_state(state([mission("A-1", "L1", "running", branch="feat/A-1", areas=["src/frontend/lib"])],
                               [lane("L1", ["A-1"], "A-1")], maxTests=1, minFreeRamGb=0))
        self.ports = mock.patch.object(worker, "ports_free", lambda offset, bases: True)
        self.ports.start()

    def tearDown(self):
        self.ports.stop()
        super().tearDown()

    def gate(self, *argv, on_run=None):
        seen = {}

        def spy(args, cwd=None, timeout=3600, env=None, on_tick=None, tick=60):
            seen.update(cmd=args[-1], env=env, emu_lock=self.p("locks", "emulator.lock").exists(),
                        test_lock=self.p("locks", "tests.lock").exists())
            return Result(0, "ok")
        with mock.patch.object(run, "run_watched", spy):
            code, out = self.mm("test", "A-1", *argv)
        return code, out, seen

    def real_procs(self, tbl, cmdlines):
        """Use the real process-table path with a fake table and fake CIM/ps command-line answers."""
        text = "".join(f"{pid}\t{cmd}\n" for pid, cmd in cmdlines.items())
        for shell in ("pwsh", "powershell", "ps"):
            self.fake.on([shell], Result(0, text))
        return [mock.patch.object(emulator, "emulator_processes", side_effect=lambda t=None: REAL_PROCS(t)),
                mock.patch.object(procs, "proc_table", return_value=tbl)]


class TestLocking(EmulatorTest):
    def test_emulator_run_takes_emulator_lock_and_sets_serial(self):
        code, out, seen = self.gate("--", GATE)
        self.assertEqual(code, 0, out)
        self.assertTrue(seen["emu_lock"] and seen["test_lock"])
        self.assertEqual(seen["env"]["ANDROID_SERIAL"], "emulator-5554")
        self.assertIn("EMULATOR emulator-5554 (online)", out)
        for name in ("emulator.lock", "emulator-boot.lock", "tests.lock"):
            self.assertFalse(self.p("locks", name).exists(), name)

    def test_non_emulator_run_never_touches_emulator(self):
        for argv in (("--", "dotnet", "test"), ("--", GATE + " -SkipUiTests"),
                     ("--", "pwsh -File ./tests/run_all_tests.ps1 -ServicesOnly"), ("--no-emulator", "--", GATE)):
            self.fake.calls.clear()
            code, out, seen = self.gate(*argv)
            self.assertEqual(code, 0, out)
            self.assertFalse(seen["emu_lock"], argv)
            self.assertNotIn("ANDROID_SERIAL", seen["env"])
            self.assertEqual(self.fake.called(ADB), [], argv)

    def test_busy_emulator_holds_no_slot_and_ensure_runs_with_both(self):
        lock = self.p("locks", "emulator.lock")
        lock.write_text(f"B-9 2026-10-19T11:59:00Z {worker.self_token()}", encoding="utf-8")  # live holder
        order = []

        def waiting(_s):  # queued on the emulator: must not hold a test slot meanwhile
            order.append(("wait", self.p("locks", "tests.lock").exists()))
            lock.unlink()  # B-9 finishes
        clock.set_sleep(waiting)  # MMTest.tearDown restores it

        def devices(args, cwd):
            order.append(("ensure", lock.exists(), self.p("locks", "tests.lock").exists()))
            return Result(0, "emulator-5554\tdevice\n")
        self.fake.on([ADB, "devices"], devices)
        code, out, seen = self.gate("--", GATE)
        self.assertEqual(code, 0, out)
        self.assertEqual(order, [("wait", False), ("ensure", True, True)])
        self.assertTrue(self.p("status", "A-1.txt").read_text(encoding="utf-8").startswith("testing "))

    def test_busy_slot_holds_no_emulator_lock(self):
        slot = self.p("locks", "tests.lock")
        slot.parent.mkdir(parents=True, exist_ok=True)
        slot.write_text(f"B-9 2026-10-19T11:59:00Z {worker.self_token()}", encoding="utf-8")  # live holder
        held = []

        def waiting(_s):
            held.append(self.p("locks", "emulator.lock").exists())
            slot.unlink()  # B-9 finishes
        clock.set_sleep(waiting)
        code, out, seen = self.gate("--", GATE)
        self.assertEqual(code, 0, out)
        self.assertEqual(held, [False])
        self.assertTrue(seen["emu_lock"] and seen["test_lock"])

    def test_ensure_failure_fails_run_without_gate_and_releases_lock(self):
        self.fake.on([ADB, "devices"], Result(0, "List of devices attached\n"))
        tbl = table((900, 1, "qemu-system-x86_64-headless.exe", T0 - 60))
        patches = self.real_procs(tbl, {900: "qemu-system-x86_64-headless.exe -avd Other_Phone -no-window"})
        with patches[0], patches[1]:
            code, out, seen = self.gate("--", GATE)
        self.assertEqual(code, 1, out)
        self.assertEqual(seen, {})  # gate never started
        self.assertIn("ERR refusing to boot Test_Phone", out)
        self.assertFalse(self.p("locks", "emulator.lock").exists())
        self.assertFalse(self.p("locks", "tests.lock").exists())


class FrontendWaiver(EmulatorTest):
    """Owner waiver: non-frontend missions never run the emulator lane; mm test injects -SkipUiTests."""
    WAIVER = CFG["emulator"]["waiver"]

    def set_mission(self, **kw):
        st = self.state()
        st["missions"][0].update(kw)
        self.write_state(st)

    def assert_skipped(self, code, out, seen):
        self.assertEqual(code, 0, out)
        self.assertIn(" -SkipUiTests", seen["cmd"])
        self.assertFalse(seen["emu_lock"])
        self.assertNotIn("ANDROID_SERIAL", seen["env"])
        self.assertEqual(self.fake.called(ADB), [])
        self.assertIn("NOTE emulator stage skipped for this mission: say so in the PR body", out)
        self.assertIn(self.WAIVER, out)
        self.assertNotIn("EMULATOR", out)

    def test_non_frontend_gate_skips_emulator_lane_without_lock(self):
        self.set_mission(areas=["src/backend/App.Api", "tests/backend"])
        self.assert_skipped(*self.gate("--", GATE))

    def test_non_frontend_already_skipping_or_other_command_unchanged(self):
        self.set_mission(areas=["documentation"])
        for cmd in (GATE + " -SkipUiTests", "dotnet test"):
            code, out, seen = self.gate("--", cmd)
            self.assertEqual(code, 0, out)
            self.assertEqual(seen["cmd"].lower().count("-skipuitests"), cmd.lower().count("-skipuitests"))
            self.assertNotIn("emulator stage skipped", out)

    def test_frontend_gate_unchanged(self):
        code, out, seen = self.gate("--", GATE)  # setUp mission: areas src/frontend/lib
        self.assertEqual(code, 0, out)
        self.assertNotIn("SkipUiTests", seen["cmd"])
        self.assertTrue(seen["emu_lock"])
        self.assertNotIn("emulator stage skipped", out)

    def test_emulator_flag_overrides_waiver(self):
        self.set_mission(areas=["src/backend"])
        code, out, seen = self.gate("--emulator", "--", GATE)
        self.assertEqual(code, 0, out)
        self.assertNotIn("SkipUiTests", seen["cmd"])
        self.assertTrue(seen["emu_lock"])
        self.assertIn("EMULATOR emulator-5554", out)

    def test_explicit_frontend_flag_wins_over_areas(self):
        self.set_mission(emulator=False)  # areas say frontend, flag says no
        self.assert_skipped(*self.gate("--", GATE))
        self.fake.calls.clear()
        self.set_mission(emulator=True, areas=["src/backend"])
        code, out, seen = self.gate("--", GATE)
        self.assertEqual(code, 0, out)
        self.assertTrue(seen["emu_lock"])
        self.assertNotIn("SkipUiTests", seen["cmd"])

    def test_is_frontend_derivation(self):
        fe = lambda m: S.needs_emulator(CFG, m)
        self.assertTrue(fe({"areas": ["tests/integration/frontend"]}))
        self.assertTrue(fe({"areas": ["src\\frontend\\lib\\src"]}))
        self.assertTrue(fe({"areas": ["lib/src/x"]}))
        self.assertFalse(fe({"areas": ["src/backend/App.Api"], "title": "Flutter shows wrong text"}))  # areas win
        self.assertTrue(fe({"areas": [], "title": "Flutter map: OSM credit"}))  # no areas: title fallback
        self.assertFalse(fe({"areas": [], "title": "Docs: runbook", "goal": "deployment"}))
        self.assertFalse(fe({"areas": ["src/frontend"], "emulator": False}))

    def test_worker_prompt_states_rule(self):
        self.assertIn(self.WAIVER, dispatch.emulator_rule(CFG, {"areas": ["src/backend"]}))
        self.assertNotIn(self.WAIVER, dispatch.emulator_rule(CFG, {"areas": ["src/frontend"]}))
        self.assertIn("{{emulatorRule}}", dispatch.read_text(dispatch.TEMPLATE))

    def test_no_emulator_config_never_needs_it(self):
        off = base_config(emulator=None)
        self.assertFalse(S.needs_emulator(off, {"areas": ["src/frontend"], "emulator": True}))
        self.assertFalse(worker.uses_emulator(off, GATE))
        self.assertEqual(dispatch.emulator_rule(off, {}), "")


class Ensure(EmulatorTest):
    def setUp(self):
        super().setUp()
        reaper = mock.patch.object(worker, "start_reaper")  # covered by test_emulator_idle
        reaper.start()
        self.addCleanup(reaper.stop)

    def test_idempotent_when_device_online(self):
        for _ in range(2):
            code, out = self.mm("emulator", "ensure")
            self.assertEqual(code, 0, out)
            self.assertIn("OK emulator emulator-5554 (online)", out)
        emulator.spawn_detached.assert_not_called()
        self.assertFalse(self.p("locks", "emulator-boot.lock").exists())

    def test_refuses_boot_while_any_qemu_exists(self):
        self.fake.on([ADB, "devices"], Result(0, "List of devices attached\n"))
        tbl = table((900, 50, "qemu-system-x86_64-headless.exe", T0 - 60), (50, 1, "emulator.exe", T0 - 61))
        patches = self.real_procs(tbl, {900: "x.exe -avd Other_Phone -no-window", 50: "emulator.exe -avd Other_Phone"})
        with patches[0], patches[1]:
            code, out = self.mm("emulator", "ensure")
        self.assertEqual(code, 1)
        self.assertIn("refusing to boot Test_Phone", out)
        self.assertIn("pid 900 qemu-system-x86_64-headless.exe AVD Other_Phone started 2026-10-19T11:59:00Z", out)
        self.assertIn("never start a second emulator", out)
        emulator.spawn_detached.assert_not_called()

    def test_waits_for_own_avd_already_starting(self):
        self.fake.on([ADB, "devices"], Result(0, ""), Result(0, ""), Result(0, "emulator-5554\tdevice\n"))
        tbl = table((900, 1, "qemu-system-x86_64.exe", T0 - 30))
        patches = self.real_procs(tbl, {900: "qemu.exe -avd Test_Phone -no-snapshot-save"})
        with patches[0], patches[1]:
            code, out = self.mm("emulator", "ensure")
        self.assertEqual(code, 0, out)
        self.assertIn("WAIT emulator already starting", out)
        self.assertIn("OK emulator emulator-5554 (waited)", out)
        emulator.spawn_detached.assert_not_called()

    def test_boots_configured_avd_when_nothing_runs(self):
        self.fake.on([ADB, "devices"], Result(0, ""), Result(0, ""), Result(0, "emulator-5554\tdevice\n"))
        self.fake.on([ADB, "-s"], Result(0, "0\n"), Result(0, "1\n"))
        emulator.spawn_detached.side_effect = None
        emulator.spawn_detached.return_value = 4242
        code, out = self.mm("emulator", "ensure")
        self.assertEqual(code, 0, out)
        args = emulator.spawn_detached.call_args[0][0]
        self.assertEqual(args[1:], ["-avd", "Test_Phone", "-no-snapshot-save", "-no-audio"])
        self.assertTrue(args[0].lower().endswith(("emulator.exe", "emulator")))
        self.assertIn("BOOT started Test_Phone (pid 4242)", out)
        self.assertIn("OK emulator emulator-5554 (booted)", out)
        self.assertEqual(emulator.boot_args(base_config(emulator=emulator_cfg(headless=True)))[-1], "-no-window")

    def boot(self, **emu):
        st = self.state()
        st["config"]["emulator"] = emulator_cfg(**emu)
        self.write_state(st)
        self.fake.on([ADB, "devices"], Result(0, ""), Result(0, ""), Result(0, "emulator-5554\tdevice\n"))
        emulator.spawn_detached.side_effect = None
        emulator.spawn_detached.return_value = 7
        code, out = self.mm("emulator", "ensure")
        self.assertEqual(code, 0, out)
        return emulator.spawn_detached.call_args[0]

    def test_memory_saving_flags_and_discarded_output(self):
        args, log = self.boot(memoryMb=2048, noSnapshot=True, gpu="swiftshader_indirect", headless=True,
                              logOutput=False)
        self.assertEqual(args[1:], ["-avd", "Test_Phone", "-no-snapshot", "-no-audio", "-memory", "2048",
                                    "-gpu", "swiftshader_indirect", "-no-window"])
        self.assertIsNone(log)  # spawn_detached(None) = null device for stdout and stderr

    def test_log_kept_when_log_output_is_on(self):
        args, log = self.boot(logOutput=True)
        self.assertIn("-no-snapshot-save", args)
        self.assertNotIn("-memory", args)
        self.assertNotIn("-gpu", args)
        self.assertTrue(log.name.startswith("emulator-"))

    def test_launch_flag_types_are_checked(self):
        bad = emulator_cfg(memoryMb="2048", noSnapshot="yes", gpu="", logOutput=1)
        errs = " | ".join(config.validate(base_config(emulator=bad)))
        for key in ("memoryMb", "noSnapshot", "gpu", "logOutput"):
            self.assertIn(f"emulator.{key} must be", errs)

    def test_boot_timeout_is_an_error_and_kills_nothing(self):
        self.fake.on([ADB, "devices"], Result(0, ""))
        emulator.spawn_detached.side_effect = None
        emulator.spawn_detached.return_value = 1
        st = self.state()
        st["config"]["emulator"]["bootMaxMin"] = 1
        self.write_state(st)
        code, out = self.mm("emulator", "ensure")
        self.assertEqual(code, 1)
        self.assertIn("not booted after 1m", out)
        self.assertEqual([c for c in self.fake.calls if "kill" in " ".join(c)], [])

    def test_unreadable_process_table_refuses(self):
        self.fake.on([ADB, "devices"], Result(0, ""))
        emulator.emulator_processes.return_value = None
        code, out = self.mm("emulator", "ensure")
        self.assertEqual(code, 1)
        self.assertIn("process table unreadable", out)


class DuplicateWarn(EmulatorTest):
    def status(self, emus):
        emulator.emulator_processes.return_value = emus
        return self.mm("status")[1]

    def test_warns_with_avds_pids_and_start(self):
        out = self.status([emulator.EmuProc(48208, 13792, "qemu-system-x86_64.exe", "Test_Phone", T0 - 180),
                           emulator.EmuProc(47860, 302, "qemu-system-x86_64-headless.exe", "Other_Phone", T0 - 120),
                           emulator.EmuProc(302, 301, "emulator.exe", "Other_Phone", T0 - 120)])
        self.assertIn("WARN 2 emulators running, policy is ONE", out)
        self.assertIn("pid 48208 qemu-system-x86_64.exe AVD Test_Phone started 2026-10-19T11:57:00Z", out)
        self.assertIn("pid 47860 qemu-system-x86_64-headless.exe AVD Other_Phone started 2026-10-19T11:58:00Z", out)

    def test_single_emulator_no_warn(self):
        out = self.status([emulator.EmuProc(48208, 1, "qemu-system-x86_64.exe", "Test_Phone", T0)])
        self.assertNotIn("emulators running", out)
