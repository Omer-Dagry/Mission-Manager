import json
import unittest

from helpers import MERGED_REPORT, MMTest, lane, mission, state
from mmlib import dispatch, sessions
from mmlib.run import Result

SONNET, OPUS = "claude-sonnet-5-5", "claude-opus-5-5"


class FakeClaude:
    """Stateful stand-in for the claude CLI."""

    def __init__(self, projects):
        self.projects = projects
        self.s = {}
        self.launches = []
        self.n = 0
        self.stop_works = True

    def add(self, short, live=False, model=SONNET, tokens=None):
        self.s[short] = {"id": short, "sessionId": f"{short}-uuid", "state": "done", "status": "idle" if live else None}
        if tokens is not None:
            self.transcript(f"{short}-uuid", model, tokens)

    def transcript(self, uuid, model, tokens):
        d = self.projects / "proj"
        d.mkdir(parents=True, exist_ok=True)
        line = {"type": "assistant", "message": {"model": model, "usage": {
            "input_tokens": 2, "cache_read_input_tokens": tokens - 2, "cache_creation_input_tokens": 0}}}
        (d / f"{uuid}.jsonl").write_text(json.dumps({"type": "user"}) + "\n" + json.dumps(line) + "\n", encoding="utf-8")

    def __call__(self, args, cwd):
        sub = args[1]
        if sub == "agents":
            return Result(0, json.dumps([{k: v for k, v in a.items() if v is not None} for a in self.s.values()]))
        if sub == "stop":
            if self.stop_works and args[2] in self.s:
                self.s[args[2]]["status"] = None
            return Result(0, f"stopped {args[2]}")
        if sub == "rm":
            self.s.pop(args[2], None)
            return Result(0, f"removed {args[2]}")
        if sub == "logs":
            return Result(0, "")
        if sub == "--bg":
            self.launches.append((args, cwd))
            if args[2] == "--resume":
                short = args[3].split("-")[0]
                a = self.s[short]
                if a["status"]:
                    self.n += 1
                    copy = f"{0xc0000000 + self.n:08x}"
                    self.add(copy, live=True)
                    return Result(0, f"note: session {short} is already running in the background, so this started a copy as {copy}.\nbackgrounded · {copy}\n")
                a["status"] = "busy"
                return Result(0, f"note: woke session {short} with its saved options.\nbackgrounded · {short} · x\n")
            self.n += 1
            short = f"{0xa0000000 + self.n:08x}"
            model = args[args.index("--model") + 1]
            self.add(short, live=True, model=model, tokens=56000)
            self.s[short]["status"] = "busy"
            return Result(0, f"Starting background service…\nbackgrounded · {short} · {args[3]}\n")
        return Result(0, "")


class DispatchTest(MMTest):
    def setUp(self):
        super().setUp()
        self.claude = FakeClaude(self.tmp / "projects")
        sessions.PROJECTS = self.tmp / "projects"
        self.fake.on(["claude"], self.claude)
        self.fake.on(["claude", "agents"], self.claude)
        self.wtroot = str(self.tmp / "wts").replace("\\", "/")

    def st(self, missions, lanes, **cfg):
        s = state(missions, lanes, worktreeRoot=self.wtroot, **cfg)
        s["config"]["review"].update({"hookUrl": "https://hook", "maxRounds": 4})
        s["config"]["jira"].update({"siteUrl": "https://x.atlassian.net", "cloudId": "cid"})
        s["config"]["reuse"] = {"maxContextTokens": 80000, "requireSameModel": True, "requireConnected": True}
        return s

    def done_lane(self, short="aaaa0001", tokens=40000, model=SONNET, live=True, **mkw):
        """L1 with A-1 merged, A-2 next; session `short` alive after the merge."""
        wt = self.worktree("L1")
        nxt = mission("A-2", "L1", areas=["backend/x"], **mkw)
        ln = lane("L1", ["A-2"], None, wt, short, missionsDone=[{"key": "A-1", "pr": 1, "summary": "did A-1", "areas": ["backend/x"]}])
        ln["session"] = {"short": short, "uuid": f"{short}-uuid", "model": model, "missions": ["A-1"]}
        self.write_state(self.st([nxt], [ln], doneKeys=None))
        st = self.state()
        st["doneKeys"] = ["A-1"]
        self.write_state(st)
        self.claude.add(short, live=live, model=model, tokens=tokens)
        return wt


class Prompt(DispatchTest):
    def test_render_pr_and_push(self):
        self.write_state(self.st([mission("A-1", "L1", title="Add retry to client!", goal="AC: {braces} ok")],
                                 [lane("L1", ["A-1"])]))
        code, out = self.mm("prompt", "A-1")
        self.assertEqual(code, 0, out)
        text = self.p("prompts", "A-1.new.txt").read_text(encoding="utf-8")
        self.assertNotIn("{{", text)
        self.assertIn("feat/A-1-add-retry-to-client", text)
        self.assertIn("AC: {braces} ok", text)
        self.assertNotIn("https://hook", text)  # hook URL stays in config; mm review trigger reads it
        self.assertIn("MM review trigger A-1 <N>", text)
        self.assertIn("Python313/python.exe", text)
        self.assertNotIn("`MM push A-1`", text)
        self.assertIn("PowerShell: `& ", text)
        self.assertIn("🤖 Claude:", text)
        self.mm("config", "delivery=push")
        self.mm("prompt", "A-1")
        text = self.p("prompts", "A-1.new.txt").read_text(encoding="utf-8")
        self.assertIn("`MM push A-1`", text)
        self.assertNotIn("Review loop", text)

    def test_reuse_prefix_and_history(self):
        self.done_lane()
        self.mm("prompt", "A-2", "--kind", "reuse")
        text = self.p("prompts", "A-2.reuse.txt").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("New mission. Previous PR merged."))
        self.assertIn("- A-1: did A-1 (areas: backend/x)", text)


class Reuse(DispatchTest):
    def test_rules_in_order(self):
        self.done_lane(tokens=40000)
        self.assertIn("REUSE aaaa0001 tokens=40000", self.mm("reuse", "A-2")[1])
        st = self.state()
        st["missions"][0]["areas"] = ["frontend/z"]
        self.write_state(st)
        self.assertIn("NEW unconnected", self.mm("reuse", "A-2")[1])
        st["missions"][0]["links"] = ["A-1"]
        st["missions"][0]["model"] = OPUS
        self.write_state(st)
        self.assertIn("NEW model", self.mm("reuse", "A-2")[1])

    def test_context_threshold(self):
        self.done_lane(tokens=80000)
        self.assertIn("NEW context tokens=80000", self.mm("reuse", "A-2")[1])
        self.claude.transcript("aaaa0001-uuid", SONNET, 79999)
        self.assertIn("REUSE aaaa0001 tokens=79999", self.mm("reuse", "A-2")[1])

    def test_dirty(self):
        wt = self.done_lane()
        self.fake.on(["git", "-C", wt, "status"], Result(0, " M a.cs\n"))
        self.assertIn("DIRTY L1:  M a.cs", self.mm("reuse", "A-2")[1])


class Next(DispatchTest):
    def test_slots_and_overlap(self):
        self.write_state(self.st(
            [mission("A-1", "L1", areas=["backend/x"]), mission("B-1", "L2", "running", areas=["backend/x/y"]),
             mission("C-1", "L3"), mission("D-1", "L4")],
            [lane("L1", ["A-1"]), lane("L2", ["B-1"], "B-1"), lane("L3", ["C-1"]), lane("L4", ["D-1"])], maxSessions=2))
        code, out = self.mm("next")
        self.assertIn("HELD L1 A-1 by L2", out)
        self.assertIn("DISPATCH L3 C-1 model=claude-sonnet-5-5 reuse=NEW no-session", out)
        self.assertIn("WAIT L4 D-1 slots full", out)


class Dispatch(DispatchTest):
    def jira_view(self, labels):
        self.fake.on(["acli", "jira", "workitem", "view"], Result(0, __import__("json").dumps(
            {"fields": {"status": {"name": "Backlog"}, "assignee": None, "labels": labels}})))
        self.fake.on(["acli", "jira", "workitem", "edit"], Result(0, __import__("json").dumps(
            {"results": [{"status": "SUCCESS"}], "successCount": 1})))

    def dispatch_one(self):
        self.write_state(self.st([mission("A-1", "L1", title="Do it")], [lane("L1", ["A-1"])]))
        self.fake.on(["git", "worktree", "add"], lambda a, c: (__import__("os").makedirs(a[4], exist_ok=True), Result(0))[1])
        return self.mm("dispatch", "A-1")

    def test_dispatch_adds_tag_keeping_existing_labels(self):
        self.jira_view(["compliance"])
        code, out = self.dispatch_one()
        self.assertEqual(code, 0, out)
        edit = self.fake.called("acli", "jira", "workitem", "edit")[0]
        self.assertEqual(edit[edit.index("--labels") + 1], "compliance,mission-manager")
        self.assertIn("jira A-1: label mission-manager", out)

    def test_dispatch_skips_when_tagged(self):
        self.jira_view(["mission-manager"])
        code, out = self.dispatch_one()
        self.assertEqual(code, 0, out)
        self.assertFalse(self.fake.called("acli", "jira", "workitem", "edit"))

    def test_tag_failure_only_warns(self):
        self.fake.on(["acli", "jira", "workitem", "view"], Result(1, "", "boom"))
        code, out = self.dispatch_one()
        self.assertEqual(code, 0, out)
        self.assertIn("WARN", out)
        self.assertEqual(self.state()["missions"][0]["status"], "running")

    def test_new_lane(self):
        (self.repo / "backend").mkdir()
        (self.repo / "backend" / ".env.development").write_text("SECRET=1", encoding="utf-8")
        self.write_state(self.st([mission("A-1", "L1", title="Do it")], [lane("L1", ["A-1"])],
                                 envFiles=["backend/.env.development"]))
        self.fake.on(["git", "worktree", "add"], lambda a, c: (__import__("os").makedirs(a[4], exist_ok=True), Result(0))[1])
        code, out = self.mm("dispatch", "A-1")
        self.assertEqual(code, 0, out)
        wt = f"{self.wtroot}/L1"
        self.assertTrue(self.fake.called("git", "fetch", "origin", "staging"))
        self.assertTrue(self.fake.called("git", "worktree", "add", "--detach", wt, "origin/staging"))
        self.assertEqual((self.tmp / "wts" / "L1" / "backend" / ".env.development").read_text(encoding="utf-8"), "SECRET=1")
        args, cwd = self.claude.launches[0]
        self.assertEqual(cwd, wt)
        self.assertEqual(args[args.index("--model") + 1], SONNET)
        self.assertIn("Bash(git push origin HEAD:staging*)", args)
        self.assertIn("PowerShell(git reset --hard*)", args)
        self.assertEqual(args[-2], "--")
        self.assertTrue(args[-1].startswith("Mission A-1: Do it"))
        st = self.state()
        self.assertEqual(st["missions"][0]["status"], "running")
        self.assertEqual(st["missions"][0]["branch"], "feat/A-1-do-it")
        sess = st["lanes"][0]["session"]
        self.assertEqual((sess["uuid"], sess["model"]), (f"{sess['short']}-uuid", SONNET))
        self.assertIn("(verified)", out)
        self.assertNotIn("TODO jira", out)

    def test_reuse_waits_for_stop_and_resumes_in_place(self):
        wt = self.done_lane(tokens=40000, live=True)
        code, out = self.mm("dispatch", "A-2")
        self.assertEqual(code, 0, out)
        args, cwd = self.claude.launches[-1]
        self.assertEqual(args[:4], ["claude", "--bg", "--resume", "aaaa0001-uuid"])
        self.assertEqual(len(args), 5)  # no flags on resume
        self.assertTrue(args[4].startswith("New mission. Previous PR merged."))
        sess = self.state()["lanes"][0]["session"]
        self.assertEqual((sess["short"], sess["missions"]), ("aaaa0001", ["A-1", "A-2"]))
        self.assertIn("reuse=REUSE aaaa0001", out)

    def test_context_full_retires_old_session(self):
        self.done_lane(tokens=95000)
        code, out = self.mm("dispatch", "A-2")
        self.assertEqual(code, 0, out)
        ln = self.state()["lanes"][0]
        self.assertEqual(ln["sessionsUsed"][-1]["retiredReason"], "context")
        self.assertNotIn("aaaa0001", self.claude.s)  # stopped + rm'd
        self.assertNotEqual(ln["session"]["short"], "aaaa0001")
        self.assertIn("--model", self.claude.launches[-1][0])

    def test_refuses_resume_when_stop_hangs(self):
        self.done_lane(tokens=40000, live=True)
        self.claude.stop_works = False
        code, out = self.mm("dispatch", "A-2")
        self.assertEqual(code, 1)
        self.assertIn("would start a copy", out)
        self.assertEqual(self.claude.launches, [])
        self.assertEqual(self.state()["missions"][0]["status"], "pending")

    def test_dry_run(self):
        self.write_state(self.st([mission("A-1", "L1")], [lane("L1", ["A-1"])]))
        code, out = self.mm("--dry-run", "dispatch", "A-1")
        self.assertIn("DRY launch new session", out)
        self.assertEqual(self.claude.launches, [])
        self.assertEqual(self.state()["missions"][0]["status"], "pending")


class Resume(DispatchTest):
    def running(self, status, model=SONNET, tokens=40000, **mkw):
        wt = self.worktree("L1")
        m = mission("A-1", "L1", status, attempts=1, branch="feat/A-1", model=SONNET, **mkw)
        ln = lane("L1", ["A-1"], "A-1", wt, "aaaa0001")
        ln["session"].update(model=model, uuid="aaaa0001-uuid")
        self.write_state(self.st([m], [ln]))
        self.claude.add("aaaa0001", live=False, model=model, tokens=tokens)

    def test_decision(self):
        self.running("waiting_user", question="A or B?")
        code, out = self.mm("resume", "A-1", "--kind", "decision", "--answer", "B, keep it small")
        self.assertEqual(code, 0, out)
        args, _ = self.claude.launches[-1]
        self.assertEqual(args[4], "Decision on A-1: B, keep it small. Continue where you stopped; same rules. Write a new final report when done.")
        m = self.state()["missions"][0]
        self.assertEqual((m["status"], m["answers"]), ("running", ["B, keep it small"]))

    def test_retry_new_session_when_model_differs(self):
        self.running("failed", model=OPUS, lastError="tests broke")
        code, out = self.mm("resume", "A-1", "--kind", "retry")
        self.assertEqual(code, 0, out)
        args, _ = self.claude.launches[-1]
        self.assertIn("--model", args)
        self.assertIn("Retry note: a previous session on A-1 failed: tests broke", args[-1])
        st = self.state()
        self.assertEqual(st["lanes"][0]["sessionsUsed"][-1]["retiredReason"], "model")
        self.assertEqual((st["missions"][0]["status"], st["missions"][0]["attempts"]), ("running", 2))

    def test_retry_same_session(self):
        self.running("failed", lastError="lint")
        code, out = self.mm("resume", "A-1", "--kind", "retry")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.claude.launches[-1][0][4][:12], "Retry A-1: l")

    def test_retry_from_partial_retry_same_session_no_attempt(self):
        self.running("partial_retry", lastError="stopped early (partial, no usage limit): reaper")
        code, out = self.mm("resume", "A-1", "--kind", "retry")
        self.assertEqual(code, 0, out)
        self.assertIn("Retry A-1: last attempt failed: stopped early", self.claude.launches[-1][0][4])
        m = self.state()["missions"][0]
        self.assertEqual((m["status"], m["attempts"]), ("running", 1))  # not a failure: no attempt counted

    def test_wrong_state(self):
        self.running("running")
        self.assertEqual(self.mm("resume", "A-1", "--kind", "decision", "--answer", "x")[0], 2)


class Template(unittest.TestCase):
    def test_render_blocks(self):
        t = "a\n{{#pr}}\nPR {{x}}\n{{/pr}}\n{{#push}}\nPUSH\n{{/push}}\nz {{x}}\n"
        self.assertEqual(dispatch.render(t, {"x": 1}, "pr"), "a\nPR 1\nz 1\n")
        self.assertEqual(dispatch.render(t, {"x": 1}, "push"), "a\nPUSH\nz 1\n")


if __name__ == "__main__":
    unittest.main()
