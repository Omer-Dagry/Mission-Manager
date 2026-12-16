import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mmlib import auth, clock, run, watch  # noqa: E402

OK = run.Result(0, "{}", "")


class Auth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.down = {"acli", "gh", "git"}
        run.set_runner(self.runner)
        auth.watch_commands(Path(self.tmp.name) / "auth.json")
        self.out = mock.patch.object(auth, "emit").start()

    def tearDown(self):
        mock.patch.stopall()
        auth.watch_commands(None)
        run.set_runner(None)
        self.tmp.cleanup()

    def runner(self, args, cwd=None, input=None):
        if args[0] not in self.down:
            return OK
        if args[0] == "acli":  # as the real one: only `auth status` says why
            why = "unauthorized: use 'acli jira auth login'" if "auth" in args else "failed to fetch work item details"
            return run.Result(1, "", why)
        if args[0] == "gh":
            return run.Result(1, "", "HTTP 401: Bad credentials")
        return run.Result(128, "", "fatal: Authentication failed for 'https://github.com/x/y'")

    def test_silent_acli_failure_is_found_by_the_status_probe_and_said_once(self):
        run.run(["acli", "jira", "workitem", "view", "K-1"])
        run.run(["acli", "jira", "workitem", "view", "K-2"])
        self.assertEqual(list(auth.marked()), ["acli"])
        self.out.assert_called_once()
        self.assertIn("acli jira auth login", self.out.call_args[0][1])

    def test_marker_goes_once_the_login_works(self):
        run.run(["gh", "pr", "view", "1"])
        run.run(["git", "push", "origin", "x"])
        run.run(["git", "status"])  # local: says nothing
        self.assertEqual(sorted(auth.pending()), ["gh", "git"])
        self.down.clear()
        self.assertEqual(auth.pending(), [])

    def test_ordinary_failure_is_not_a_logout(self):
        run.set_runner(lambda a, c=None, i=None: OK if "auth" in a else run.Result(1, "", "no pull requests found"))
        run.run(["gh", "pr", "view", "branch"])
        self.assertEqual(auth.marked(), {})

    def test_a_broken_marker_never_breaks_the_watched_command(self):
        (Path(self.tmp.name) / "auth.json").write_text("{garbage")
        self.assertEqual(run.run(["gh", "pr", "view", "1"]).code, 1)
        self.down.clear()
        self.assertTrue(run.run(["gh", "pr", "view", "1"]).ok)
        watch.tell_logins("m", {}, False, clock.now())

    def test_watcher_tells_the_manager_once_an_hour(self):
        run.run(["gh", "pr", "view", "1"])
        with mock.patch.object(watch.t3, "send") as send:
            self.assertEqual(watch.tell_logins("m", {}, True, clock.now()), {})  # busy: later
            told = watch.tell_logins("m", {}, False, clock.now())
            watch.tell_logins("m", told, False, clock.now())
        send.assert_called_once()
        self.assertIn("gh auth login", send.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
