"""config.dedupe: duperemove runs over the lane worktrees; its failure is only a warning."""
import unittest
from unittest import mock

from helpers import MMTest
from mmlib import config as C
from mmlib import worker
from mmlib.run import Result


class Dedupe(MMTest):
    def dedupe(self, enabled, result=Result(0)):
        self.fake.on(["duperemove"], result)
        ctx = mock.Mock(repo=self.repo)
        ctx.p = lambda name: self.repo / ".missions" / name
        cfg = {"dedupe": enabled, "worktreeRoot": "wts"}
        with mock.patch.object(C, "load", return_value=cfg), mock.patch.object(worker, "emit") as emit:
            worker.dedupe_worktrees(ctx)
        return bool(self.fake.called("duperemove", "-dr")), emit.call_count

    def test_off_by_default(self):
        self.assertEqual(self.dedupe(False), (False, 0))

    def test_runs_when_enabled(self):
        self.assertEqual(self.dedupe(True), (True, 0))

    def test_failure_only_warns(self):
        self.assertEqual(self.dedupe(True, Result(127, "", "duperemove: not found")), (True, 1))


if __name__ == "__main__":
    unittest.main()
