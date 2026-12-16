"""Dispatch / resume print t3code thread requests; the lane worktree gets a pre-push guard; prompts render cleanly."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import MMTest, base_config, lane, mission, state
from mmlib import dispatch, hooks, run
from mmlib.run import Result


def request(out, tag, key):
    line = next(l for l in out.splitlines() if l.startswith(f"{tag} {key} "))
    return json.loads(line[len(tag) + len(key) + 2:])


class DispatchTest(MMTest):
    def setUp(self):
        super().setUp()
        self.guard = mock.patch.object(hooks, "install", return_value=None)
        self.install = self.guard.start()

    def tearDown(self):
        self.guard.stop()
        super().tearDown()

    def m(self, key):
        return next(m for m in self.state()["missions"] if m["id"] == key)

    def setup_state(self, *missions, lanes=None, **cfg):
        cfg.setdefault("worktreeRoot", str(self.tmp / "wts").replace("\\", "/"))
        cfg.setdefault("jira", None)
        self.write_state(state(list(missions), lanes or [lane("L1", [m["id"] for m in missions])], **cfg))


class Dispatch(DispatchTest):
    def test_creates_worktree_guard_prompt_and_thread_launch(self):
        self.setup_state(mission("A-1", "L1", tier="large", title="Add thing"))
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.called("git", "worktree", "add", "--detach"))
        self.assertEqual(self.install.call_count, 1)
        req = request(out, "LAUNCH", "A-1")
        self.assertEqual(req["modelSelection"], {"instanceId": "prov", "model": "model-large"})
        self.assertEqual(req["workspaceStrategy"],
                         {"type": "existing_worktree", "worktreePath": str(self.tmp / "wts" / "L1").replace("\\", "/")})
        self.assertIn(str(self.p("prompts", "A-1.new.txt")).replace("\\", "/"), req["message"])
        self.assertIn("no delegate_task", req["message"])
        self.assertIn("a Mission Manager run that the user started", req["message"])  # honest provenance
        self.assertIn("rather than being typed by the user", req["message"])
        self.assertIn("schedule_task, interval 900000 ms", out)
        ln = self.state()["lanes"][0]
        self.assertEqual((ln["current"], ln["worker"]["mission"], ln["worker"]["threadId"]), ("A-1", "A-1", None))
        self.assertEqual((self.m("A-1")["status"], self.m("A-1")["branch"]), ("running", "feat/A-1-add-thing"))
        prompt = self.p("prompts", "A-1.new.txt").read_text(encoding="utf-8")
        self.assertNotIn("{{", prompt)
        self.assertIn("Your t3code thread starts in this worktree", prompt)
        self.assertIn("SEND MANAGER", prompt)
        self.assertIn("Emulator: ONE machine-wide", prompt)  # config.emulator is set in the fixture

    def test_env_files_copied_never_into_prompt(self):
        (self.repo / "backend").mkdir()
        (self.repo / "backend" / ".env.development").write_text("SECRET=1", encoding="utf-8")
        self.setup_state(mission("A-1", "L1"), envFiles=["backend/.env.development", "missing.env"])
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.tmp / "wts" / "L1" / "backend" / ".env.development").read_text(encoding="utf-8"), "SECRET=1")
        self.assertIn("WARN env file missing", out)
        self.assertNotIn("SECRET", self.p("prompts", "A-1.new.txt").read_text(encoding="utf-8"))

    def test_slots_draining_and_dry_run(self):
        self.setup_state(mission("A-1", "L1", "running"), mission("B-1", "L2"),
                         lanes=[lane("L1", ["A-1"], "A-1"), lane("L2", ["B-1"])], maxSessions=1)
        self.assertIn("slots full", self.mm("dispatch", "B-1")[1])
        self.assertIn("WAIT L2 B-1 slots full", self.mm("next")[1])
        self.setup_state(mission("A-1", "L1"), draining=True)
        self.assertIn("draining", self.mm("dispatch", "A-1")[1])
        self.setup_state(mission("A-1", "L1"))
        code, out = self.mm("--dry-run", "dispatch", "A-1")
        self.assertEqual(code, 0, out)
        self.assertNotIn("LAUNCH", out)
        self.assertEqual(self.m("A-1")["status"], "pending")

    def test_empty_leftover_folder_is_reused_but_files_are_not(self):
        self.setup_state(mission("A-1", "L1"))
        folder = self.tmp / "wts" / "L1"
        folder.mkdir(parents=True)
        (folder / "keep.txt").write_text("x", encoding="utf-8")
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 1, out)
        self.assertIn("never deleted", out)
        (folder / "keep.txt").unlink()
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.called("git", "worktree", "add"))

    def test_relative_worktree_root_is_resolved_against_the_repo(self):
        """t3code needs an absolute worktreePath, and the lane guard resolves it from inside the worktree."""
        self.setup_state(mission("A-1", "L1"), worktreeRoot="../rel-wts")
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 0, out)
        wt = self.state()["lanes"][0]["worktree"]
        self.assertTrue(Path(wt).is_absolute(), wt)
        self.assertEqual(Path(wt), self.repo.resolve().parent / "rel-wts" / "L1")
        launch = json.loads(next(l for l in out.splitlines() if l.startswith("LAUNCH ")).split(" ", 2)[2])
        self.assertEqual(launch["workspaceStrategy"]["worktreePath"], wt)

    def test_invalid_config_blocks_dispatch(self):
        self.setup_state(mission("A-1", "L1"), testCommand="")
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 2)
        self.assertIn("testCommand is empty", out)
        self.assertFalse(self.fake.called("git", "worktree", "add"))

    def test_second_mission_gets_a_fresh_worker_with_history(self):
        wt = self.worktree("L1")
        ln = lane("L1", ["A-2"], worktree=wt, missionsDone=[{"key": "A-1", "summary": "did one", "areas": ["x"]}],
                  worker={"threadId": "old", "tier": "medium", "mission": "A-1"})
        self.setup_state(mission("A-2", "L1"), lanes=[ln])
        code, out = self.mm("dispatch", "A-2")
        self.assertEqual(code, 0, out)
        self.assertIn("LAUNCH A-2", out)
        self.assertNotIn("SEND", out)
        self.assertEqual(self.state()["lanes"][0]["workersUsed"][0]["threadId"], "old")
        self.assertIn("- A-1: did one (areas: x)", self.p("prompts", "A-2.new.txt").read_text(encoding="utf-8"))


    def test_needs_the_manager_thread_and_model_options_are_a_list(self):
        self.p("manager-thread").unlink()
        self.setup_state(mission("A-1", "L1"))
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 2)
        self.assertIn("mm manager --thread", out)
        self.assertFalse(self.fake.called("git", "worktree", "add"))
        self.assertEqual(self.mm("manager", "--thread", "mgr-9")[0], 0)
        st = self.state()
        st["config"]["models"]["tiers"]["medium"]["options"] = {"effort": "low"}
        self.write_state(st)
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(request(out, "LAUNCH", "A-1")["modelSelection"]["options"], [{"id": "effort", "value": "low"}])


class Resume(DispatchTest):
    def waiting(self, status="waiting_user", **kw):
        wt = self.worktree("L1")
        ln = lane("L1", ["A-1"], "A-1", wt, "th1")
        self.setup_state(mission("A-1", "L1", status, **kw), lanes=[ln])

    def test_the_worker_can_reach_the_manager_when_mm_cannot(self):
        """MM reads the manager thread id from a file in .missions; a worker whose run files are gone has nothing."""
        self.waiting("partial_retry")
        self.mm("resume", "A-1", "--kind", "retry", "--fresh")
        prompt = self.p("prompts", "A-1.retry-new.txt").read_text(encoding="utf-8")
        self.assertIn("t3_thread_send with threadId mgr-1", prompt)
        self.assertIn("no .missions/state.json", prompt)

    def test_decision_messages_the_same_worker(self):
        self.waiting(question="q")
        code, out = self.mm("resume", "A-1", "--kind", "decision", "--answer", "use B.")
        self.assertEqual(code, 0, out)
        req = request(out, "SEND", "A-1")
        self.assertEqual(req["threadId"], "th1")
        self.assertIn("Decision on A-1: use B. Continue", req["message"])
        self.assertEqual(self.m("A-1")["status"], "running")
        self.assertEqual(self.state()["lanes"][0]["worker"]["threadId"], "th1")

    def test_fresh_flag_or_tier_change_launches_a_new_thread(self):
        for argv, extra in ((["--fresh"], {}), ([], {"tier": "large"})):
            self.waiting("partial_retry", lastError="boom", **extra)
            code, out = self.mm("resume", "A-1", "--kind", "retry", *argv)
            self.assertEqual(code, 0, out)
            self.assertIn("previous worker on A-1 stopped: boom", self.p("prompts", "A-1.retry-new.txt").read_text(encoding="utf-8"))
            self.assertIn("LAUNCH A-1", out)

    def test_failed_launch_retries_with_new_worker(self):
        self.waiting("partial_retry")
        st = self.state()
        st["lanes"][0]["worker"] = {"threadId": None, "tier": "medium", "mission": "A-1"}
        self.write_state(st)
        self.assertIn("LAUNCH A-1", self.mm("resume", "A-1", "--kind", "retry")[1])

    def test_stuck_continues_the_same_thread(self):
        self.waiting("running")
        code, out = self.mm("resume", "A-1", "--kind", "stuck")
        self.assertEqual(code, 0, out)
        sent = request(out, "SEND", "A-1")
        self.assertEqual(sent["threadId"], "th1")
        self.assertIn("Your context is intact", sent["message"])

    def test_wrong_state(self):
        self.waiting("running")
        self.assertEqual(self.mm("resume", "A-1", "--kind", "limit")[0], 2)


class Sync(DispatchTest):
    def running(self, awaiting=False, reviewer="rev-1", **mission_kw):
        wt = self.worktree("L1")
        self.setup_state(mission("A-1", "L1", mission_kw.pop("status", "running"), **mission_kw),
                         lanes=[lane("L1", ["A-1"], "A-1", wt, "th1")])
        if awaiting:
            self.p("status", "A-1.review.json").write_text(json.dumps(
                {"pr": 3, "awaiting": True, "reviewer": {"thread": reviewer, "level": "standard"}, "round": 0,
                 "handled": [], "declined": {}}), encoding="utf-8")

    def sync(self, *pairs):
        code, out = self.mm("sync", *pairs)
        self.assertEqual(code, 0, out)
        return out

    def test_lists_threads_to_look_up(self):
        self.running(awaiting=True)
        out = self.sync()
        self.assertIn("CHECK A-1 worker=th1 reviewer=rev-1", out)
        self.assertIn("mm sync th1=<status> rev-1=<status>", out)
        self.assertIn("MISSING A-1", self.sync("th1=completed"))

    def test_working_or_waiting_on_review_is_left_alone(self):
        self.running()
        self.assertIn("OK A-1 worker running", self.sync("th1=running"))
        self.running(awaiting=True)
        out = self.sync("th1=completed", "rev-1=running")
        self.assertIn("OK A-1 waiting on its reviewer", out)
        self.assertNotIn("SEND", out)

    def test_stopped_worker_is_continued_in_place(self):
        self.running()
        self.assertIn("mm resume A-1 --kind stuck", self.sync("th1=interrupted"))
        out = self.sync("th1=failed")
        self.assertIn("mm done A-1 --error", out)

    def test_stopped_reviewer_is_continued_not_replaced(self):
        self.running(awaiting=True)
        out = self.sync("th1=completed", "rev-1=interrupted")
        self.assertEqual(request(out, "SEND", "A-1-reviewer")["threadId"], "rev-1")
        self.assertNotIn("LAUNCH", out)

    def test_finished_reviewer_that_never_messaged_wakes_the_worker(self):
        self.running(awaiting=True)
        out = self.sync("th1=completed", "rev-1=completed")
        self.assertEqual(request(out, "SEND", "A-1")["threadId"], "th1")
        self.assertIn("MM review check A-1", out)

    def test_repeated_stops_ask_the_user_and_progress_resets_the_count(self):
        self.running()
        for _ in range(3):
            self.assertIn("STOPPED", self.sync("th1=interrupted"))
        self.assertIn("ASK A-1 stopped 4 times in a row", self.sync("th1=interrupted"))
        self.sync("th1=running")
        self.assertIn("STOPPED", self.sync("th1=interrupted"))

    def test_report_pending_limit_due_and_unrecorded_launch(self):
        self.running()
        self.report("A-1", "STATUS: failed\nNOTES: x\n")
        self.assertIn("REPORT A-1 report pending → mm done A-1", self.sync("th1=completed"))
        self.p("reports", "A-1.md").unlink()
        self.running(status="waiting_limit", resumeAt="2026-10-19T11:00:00Z")
        self.assertIn("DUE A-1", self.sync())
        self.running()
        st = self.state()
        st["lanes"][0]["worker"]["threadId"] = None
        self.write_state(st)
        self.assertIn("no worker thread recorded", self.sync())

    def test_bad_pair_refused(self):
        self.running()
        self.assertEqual(self.mm("sync", "th1=sleeping")[0], 2)


class Bash(unittest.TestCase):
    """Windows' system32 bash.exe is the WSL launcher; test commands must not go through it."""

    def setUp(self):
        import tempfile
        self.root = Path(tempfile.mkdtemp(prefix="mmbash-"))
        self.git_bash = self.root / "Git" / "bin" / "bash.exe"
        self.git_bash.parent.mkdir(parents=True)
        self.git_bash.write_text("", encoding="utf-8")
        self.addCleanup(run.set_tools, None)
        run.set_tools(None)

    def find(self, bash, git):
        with mock.patch.object(run.shutil, "which", lambda name: {"bash": bash, "git": git}[name]):
            return run.find_bash(windows=True)

    def test_git_bash_beats_the_wsl_launcher(self):
        git = str(self.root / "Git" / "mingw64" / "bin" / "git.exe")
        self.assertEqual(self.find(r"X:\Windows\system32\bash.exe", git), str(self.git_bash))

    def test_only_wsl_means_no_bash_and_other_bash_is_kept(self):
        self.assertIsNone(self.find(r"X:\Windows\System32\bash.exe", None))
        self.assertIsNone(self.find(r"X:\apps\WindowsApps\bash.exe", None))
        self.assertEqual(self.find(r"X:\msys\bin\bash.exe", None), r"X:\msys\bin\bash.exe")

    def test_configured_tool_wins(self):
        run.set_tools({"bash": "X:/custom/bash.exe"})
        self.assertEqual(self.find("anything", None), "X:/custom/bash.exe")
        self.assertEqual(run.tool("bash"), "X:/custom/bash.exe")


class WorkerCompanion(MMTest):
    def prompt(self):
        st = state([mission("A-1", "L1")], [lane("L1", ["A-1"])])
        self.write_state(st)
        st = self.state()
        return dispatch.build_prompt(mock.Mock(repo=self.repo, p=self.p), st, st["missions"][0], st["lanes"][0], "new")[0]

    def test_installed_coding_skill_is_given_to_the_worker(self):
        path = self.tmp / "companions" / "ponytail" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("lazy", encoding="utf-8")
        prompt = self.prompt()
        self.assertIn(f"read {path.resolve().as_posix()} ", prompt)
        self.assertIn("level full", prompt)
        self.assertNotIn("{{", prompt)

    def test_without_it_the_prompt_says_nothing(self):
        prompt = self.prompt()
        self.assertNotIn("ponytail", prompt)
        self.assertNotIn("Coding skill", prompt)
        self.assertNotIn("{{", prompt)


class Template(unittest.TestCase):
    def test_render_blocks(self):
        t = "a\n{{#pr}}\nP {{x}}\n{{/pr}}\n{{#push}}\nU\n{{/push}}\n{{#paused}}\nZ\n{{/paused}}\n"
        self.assertEqual(dispatch.render(t, {"x": 1}, "pr"), "a\nP 1\n")
        self.assertEqual(dispatch.render(t, {"x": 1}, "push", {"paused": True}), "a\nU\nZ\n")

    def test_skill_files_name_no_vendor(self):
        root = Path(__file__).resolve().parents[1]
        for path in [*root.glob("templates/*"), root / "config.template.json", *root.glob("mmlib/*.py"), root / "mm.py"]:
            if path.name == "codegraph.py":  # writes one client's MCP settings files: no neutral form
                continue
            text = path.read_text(encoding="utf-8").lower()
            for word in ("claude", "t3.codes"):
                self.assertNotIn(word, text, f"{path.name} mentions {word}")


class Guard(unittest.TestCase):
    OLD, NEW, ZERO = "a" * 40, "b" * 40, "0" * 40

    def check(self, remote, local=None, old=None, ancestor=True, delivery="pr", branch="feat/A-1"):
        row = f"refs/heads/x {local or self.NEW} refs/heads/{remote} {old or self.OLD}"
        return hooks.verdict("staging", delivery, branch, [row], lambda a, b: ancestor)

    def test_rules(self):
        self.assertIsNone(self.check("feat/A-1"))
        self.assertIsNone(self.check("feat/A-1", ancestor=False))  # own branch may be rewritten (with-lease)
        self.assertIsNone(self.check("feat/new", old=self.ZERO, ancestor=False))
        self.assertIn("base branch", self.check("staging"))
        self.assertIn("non-fast-forward", self.check("feat/other", ancestor=False))
        self.assertIn("deleting", self.check("feat/A-1", local=self.ZERO))
        self.assertIn("not proven", self.check("staging", delivery="push"))  # proof gate: test_proof.HookGate
        self.assertIn("non-fast-forward", self.check("staging", delivery="push", ancestor=False, branch="staging"))


class GuardRealGit(unittest.TestCase):
    """The installed hook really blocks a push from the lane worktree, chains the repo's own hook, and leaves the
    main checkout alone."""

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="mmhook-"))
        self.repo, self.remote, self.wt = self.tmp / "main repo", self.tmp / "remote.git", self.tmp / "wt L1"
        run.set_runner(None)
        self.sh(self.tmp, "init", "-q", "--bare", str(self.remote))
        self.sh(self.tmp, "init", "-q", "-b", "staging", str(self.repo))
        for k, v in (("user.name", "t"), ("user.email", "t@example.invalid"), ("core.autocrlf", "false")):
            self.sh(self.repo, "config", k, v)
        (self.repo / "a").write_text("1", encoding="utf-8")
        self.sh(self.repo, "add", "a")
        self.sh(self.repo, "commit", "-qm", "one")
        self.sh(self.repo, "remote", "add", "origin", str(self.remote))
        self.sh(self.repo, "push", "-q", "origin", "staging")
        original = self.repo / ".git" / "hooks" / "pre-push"
        original.write_text('#!/bin/sh\necho ran >> "%s"\n' % (self.tmp / "chained").as_posix(), encoding="utf-8", newline="\n")
        os.chmod(original, 0o755)
        self.sh(self.repo, "worktree", "add", "-q", "-b", "feat/A-1", str(self.wt), "staging")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sh(self, cwd, *args, ok=True):
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
        if ok:
            self.assertEqual(p.returncode, 0, f"git {args}: {p.stderr}")
        return p

    def test_blocks_base_push_and_chains_original(self):
        git = lambda *a: run.run(["git", *a], cwd=self.repo)
        self.assertIsNone(hooks.install(git, self.tmp / "hooks L1", str(self.wt), "staging", "pr", self.tmp / "tested"))
        self.assertIsNone(hooks.install(git, self.tmp / "hooks L1", str(self.wt), "staging", "pr", self.tmp / "tested"))  # idempotent
        (self.wt / "b").write_text("2", encoding="utf-8")
        self.sh(self.wt, "add", "b")
        self.sh(self.wt, "commit", "-qm", "two")
        blocked = self.sh(self.wt, "push", "origin", "HEAD:staging", ok=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("mm pre-push guard", blocked.stderr)
        self.assertFalse((self.tmp / "chained").exists())
        self.sh(self.wt, "push", "-q", "origin", "feat/A-1")
        self.assertTrue((self.tmp / "chained").exists())
        main = self.sh(self.repo, "config", "--get", "core.hooksPath", ok=False)
        self.assertEqual(main.stdout.strip(), "")

    def test_push_delivery_needs_a_test_proof_for_the_pushed_commit(self):
        git = lambda *a: run.run(["git", *a], cwd=self.repo)
        tested = self.tmp / "tested dir"
        self.assertIsNone(hooks.install(git, self.tmp / "hooks L1", str(self.wt), "staging", "push", tested))
        (self.wt / "b").write_text("2", encoding="utf-8")
        self.sh(self.wt, "add", "b")
        self.sh(self.wt, "commit", "-qm", "two")
        blocked = self.sh(self.wt, "push", "origin", "HEAD:staging", ok=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("not proven", blocked.stderr)
        tested.mkdir()
        (tested / self.sh(self.wt, "rev-parse", "HEAD").stdout.strip()).write_text("{}", encoding="utf-8")
        self.sh(self.wt, "push", "-q", "origin", "HEAD:staging")


if __name__ == "__main__":
    unittest.main()
