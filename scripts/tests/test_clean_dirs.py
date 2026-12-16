"""config.cleanDirs: build output is deleted from a kept lane worktree after a merge or park."""
import unittest

from helpers import lane, mission
from mmlib import config as C
from mmlib import manager
from mmlib.run import Result
from test_dispatch import DispatchTest


class CleanDirs(DispatchTest):
    def run_clean(self, dry=False, ignored=True, tracked="", rel="app/build"):
        wt = self.tmp / "wts" / "L1"
        (wt / "app" / "build").mkdir(parents=True)
        self.fake.on(["git", "-C", str(wt), "ls-files"], Result(0, tracked))
        self.fake.on(["git", "-C", str(wt), "check-ignore"], Result(0 if ignored else 1))
        ctx = unittest.mock.Mock(dry=dry, repo=self.repo)
        ctx.act = lambda label, fn, *a, **k: None if dry else fn(*a, **k)
        with unittest.mock.patch.object(C, "load", return_value={"cleanDirs": [rel]}):
            line = manager.clean_dirs(ctx, lane("L1", [], worktree=str(wt)))
        return line, (wt / "app" / "build").exists()

    def test_deletes_ignored_folder(self):
        self.assertEqual(self.run_clean(), ("; cleaned app/build", False))

    def test_dry_run_keeps_it(self):
        self.assertTrue(self.run_clean(dry=True)[1])

    def test_not_ignored_is_kept(self):
        self.assertEqual(self.run_clean(ignored=False), ("", True))

    def test_tracked_files_are_kept(self):
        self.assertEqual(self.run_clean(tracked="app/build/x\n"), ("", True))


if __name__ == "__main__":
    unittest.main()
