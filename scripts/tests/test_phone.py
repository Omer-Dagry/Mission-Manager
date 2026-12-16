import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mmlib import emulator, run, worker  # noqa: E402
from mmlib.paths import Ctx  # noqa: E402


class Phone(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.lib = Path(self.root, "pick.ps1")
        self.lib.write_text("$env:ANDROID_SERIAL")
        self.cfg = {"emulator": {"device": {"serial": "R1", "supportFile": "pick.ps1"}, "androidSdk": None}}
        self.devices, self.window = "R1\tdevice\n", "mDreamingLockscreen=false"
        run.set_runner(lambda a, c=None, i=None: run.Result(0, self.devices if a[-1] == "devices" else self.window, ""))

    def tearDown(self):
        run.set_runner(None)
        self.tmp.cleanup()

    def test_used_when_supported_connected_and_unlocked(self):
        self.assertEqual(emulator.phone(self.cfg, self.root), ("R1", None))

    def test_falls_back_with_the_reason(self):
        for change, why in ((("window", "mDreamingLockscreen=true"), "locked"),
                            (("devices", "R1\tunauthorized\n"), "not connected")):
            setattr(self, *change)
            serial, said = emulator.phone(self.cfg, self.root)
            self.assertIsNone(serial)
            self.assertIn(why, said)
        self.lib.write_text("old runner")
        self.assertIn("cannot use a physical device", emulator.phone(self.cfg, self.root)[1])

    def test_each_run_gets_its_own_device_and_lock(self):
        self.cfg["emulator"]["device"] = {"serials": ["R1", "R2"], "supportFile": "pick.ps1"}
        self.devices = "R1\tdevice\nR2\tdevice\n"
        ctx = Ctx(Path(self.root))
        got = [worker.enter_device_run(ctx, self.cfg, key, self.root, None) for key in ("A-1", "A-2")]
        self.assertEqual([g[0] for g in got], ["R1", "R2"])
        self.assertEqual([g[1].path.name for g in got], ["emulator.lock", "device-R2.lock"])

    def test_skips_an_unusable_device(self):
        self.cfg["emulator"]["device"] = {"serials": ["R1", "R2"], "supportFile": "pick.ps1"}
        self.devices = "R2\tdevice\n"
        serial, lock, why = worker.enter_device_run(Ctx(Path(self.root)), self.cfg, "A-1", self.root, None)
        self.assertEqual((serial, lock.path.name, why), ("R2", "device-R2.lock", None))
        lock.__exit__(None, None, None)
        self.devices = ""
        serial, lock, why = worker.enter_device_run(Ctx(Path(self.root)), self.cfg, "A-3", self.root, None)
        self.assertEqual((serial, lock), (None, None))
        self.assertIn("not connected", why)

    def test_waits_while_every_device_is_held(self):
        ctx = Ctx(Path(self.root))
        worker.enter_device_run(ctx, self.cfg, "A-1", self.root, None)
        with mock.patch.object(worker.clock, "sleep", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            worker.enter_device_run(ctx, self.cfg, "A-2", self.root, None)

    def test_slot_freed_only_once_the_device_stage_starts(self):
        slot = worker.TestLock(Ctx(Path(self.root)), "A-1", 1)
        slot.try_enter()
        check = worker.free_slot_on_marker(slot, "on a device")
        check("backend unit")
        self.assertTrue(slot.path.exists())
        held = slot.path
        check("Running tests on a device...")
        self.assertFalse(held.exists())

    def test_watched_run_reports_output_so_far(self):
        run.set_runner(None)
        seen = []
        run.run_watched([sys.executable, "-c", "import time; print('x', flush=True); time.sleep(1)"],
                        tick=0.3, on_output=seen.append)
        self.assertIn("x", seen[-1])

    def test_unset_says_nothing(self):
        self.assertEqual(emulator.phone({"emulator": {"device": None}}, self.root), (None, None))


if __name__ == "__main__":
    unittest.main()
