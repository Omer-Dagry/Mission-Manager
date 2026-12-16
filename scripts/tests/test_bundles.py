"""Bundled commands: tick, prune, intake, commit, pr, rebase, batch reply, merge --report."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from helpers import MERGED_REPORT, MMTest, base_config, lane, mission, state
from mmlib import l10n, manager, worker
from mmlib.run import Result
from test_dispatch import DispatchTest
from test_worker import HEAD, WorkerTest, comment, thread

URL = "https://github.com/own/rep/pull/14"
OK_JSON = Result(0, json.dumps({"results": [{"status": "SUCCESS"}], "successCount": 1}))


def passing_tests(fake):
    for shell in ("bash", "cmd"):
        fake.on([shell], Result(0, "Passed!  - Failed: 0, Passed: 3\n"))


class Tick(DispatchTest):
    def setUp(self):
        super().setUp()
        wt = self.worktree("L1")
        self.setup_state(mission("A-1", "L1", "running", branch="feat/A-1"), mission("B-1", "L2"),
                         lanes=[lane("L1", ["A-1"], "A-1", wt, "s1"), lane("L2", ["B-1"])])
        self.report("A-1", MERGED_REPORT.format(pr=14, key="A-1", areas="x"))
        self.fake.on(["git", "worktree", "add"], lambda a, c: (os.makedirs(a[4], exist_ok=True), Result(0))[1])

    def test_ingests_then_dispatches_in_one_call(self):
        code, out = self.mm("tick")
        self.assertEqual(code, 0, out)
        self.assertIn("A-1 merged", out)
        self.assertIn("SLOTS", out)
        self.assertIn("OK B-1 → L2", out)
        self.assertIn("LAUNCH B-1 ", out)
        self.assertEqual(self.state()["missions"][0]["status"], "running")
        self.assertIn("A-1", self.state()["doneKeys"])

    def test_no_dispatch_stops_after_ingest(self):
        code, out = self.mm("tick", "--no-dispatch")
        self.assertIn("A-1 merged", out)
        self.assertNotIn("OK B-1", out)



class Prune(MMTest):
    def test_deletes_only_matching_tips(self):
        self.fake.on(["gh", "pr", "list"], Result(0, json.dumps([
            {"number": 5, "headRefName": "feat/A-1-x", "headRefOid": "sha1", "baseRefName": "main"},
            {"number": 6, "headRefName": "feat/B-2-y", "headRefOid": "sha2", "baseRefName": "main"},
            {"number": 7, "headRefName": "release/1", "headRefOid": "sha3", "baseRefName": "main"},
            {"number": 8, "headRefName": "feat/C-3-z", "headRefOid": "sha4", "baseRefName": "main"}])))
        self.fake.on(["git", "for-each-ref"], Result(0, "feat/A-1-x sha1\nfeat/B-2-y MOVED\nrelease/1 sha3\nfeat/C-3-z sha4\n"))
        self.fake.on(["git", "ls-remote"], Result(0, "sha1\trefs/heads/feat/A-1-x\nsha2\trefs/heads/feat/B-2-y\n"
                                                      "sha3\trefs/heads/release/1\n"))
        self.fake.on(["git", "worktree", "list"], Result(0, f"worktree {self.repo}\nbranch refs/heads/feat/C-3-z\n"))
        code, out = self.mm("prune")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.called("git", "branch", "-D", "feat/A-1-x"))
        self.assertFalse(self.fake.called("git", "branch", "-D", "feat/B-2-y"))   # moved since merge
        self.assertFalse(self.fake.called("git", "branch", "-D", "feat/C-3-z"))   # checked out
        self.assertTrue(self.fake.called("git", "push", "origin", "--delete", "feat/A-1-x"))
        self.assertTrue(self.fake.called("git", "push", "origin", "--delete", "feat/B-2-y"))
        self.assertFalse(self.fake.called("git", "push", "origin", "--delete", "release/1"))
        self.assertIn("pruned 1 local, 2 remote", out)

    def test_dry_run_deletes_nothing(self):
        self.fake.on(["gh", "pr", "list"], Result(0, json.dumps(
            [{"number": 5, "headRefName": "feat/A-1-x", "headRefOid": "sha1", "baseRefName": "main"}])))
        self.fake.on(["git", "for-each-ref"], Result(0, "feat/A-1-x sha1\n"))
        code, out = self.mm("--dry-run", "prune")
        self.assertIn("DRY git branch -D feat/A-1-x", out)
        self.assertFalse(self.fake.called("git", "branch", "-D"))


def adf(text):
    return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


def issue(key, title, desc="Do the thing.", links=(), status="new", sub=False, parent=None):
    return {"fields": {"summary": title, "description": adf(desc), "labels": [], "priority": {"name": "Medium"},
                       "status": {"name": "Backlog", "statusCategory": {"key": status}},
                       "issuetype": {"name": "Subtask" if sub else "Task", "subtask": sub},
                       "parent": {"key": parent} if parent else None, "subtasks": [], "issuelinks": list(links)}}


def blocked_by(key, cat="new"):
    return {"type": {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
            "inwardIssue": {"key": key, "fields": {"status": {"statusCategory": {"key": cat}}}}}


class Intake(MMTest):
    def setUp(self):
        super().setUp()
        self.write_config(base_config())
        (self.repo / ".git" / "info").mkdir(parents=True)
        (self.repo / "backend" / "Logic").mkdir(parents=True)
        self.issues = {
            "A-1": issue("A-1", "Add endpoint", "Change backend/Logic and more."),
            "A-2": issue("A-2", "Wire UI", links=[blocked_by("A-1")]),
            "A-3": issue("A-3", "Fix typo in docs"),
            "A-4": issue("A-4", "Needs outsider", links=[blocked_by("Z-9")]),
            "A-5": issue("A-5", "Needs merged", links=[blocked_by("Z-1", "done")]),
            "A-6": issue("A-6", "Security: auth rework", "Touches RBAC and tenancy."),
        }
        self.fake.on(["acli", "jira", "workitem", "search"], Result(0, json.dumps([{"key": k} for k in self.issues])))
        self.fake.on(["acli", "jira", "workitem", "view"], lambda a, c: Result(0, json.dumps(self.issues[a[4]])))
        self.fake.on(["git", "branch", "--show-current"], Result(0, "staging\n"))
        self.out = self.tmp / "plan.json"

    def test_plan_lanes_blockers_tiers_and_skips(self):
        code, out = self.mm("intake", "--providers", "prov", "--project", "A", "--test-command", "make test", "--out", str(self.out))
        self.assertEqual(code, 0, out)
        self.assertIn("SKIP A-4: blocked by Z-9", out)
        plan = json.loads(self.out.read_text(encoding="utf-8"))
        lanes = {l["id"]: l["queue"] for l in plan["lanes"]}
        self.assertEqual(lanes["L1"], ["A-1", "A-2"])
        self.assertEqual(sorted(sum(lanes.values(), [])), ["A-1", "A-2", "A-3", "A-5", "A-6"])
        by = {m["id"]: m for m in plan["missions"]}
        self.assertEqual(by["A-2"]["blockedBy"], ["A-1"])
        self.assertEqual(by["A-1"]["areas"], ["backend/Logic"])
        self.assertEqual((by["A-3"]["tier"], by["A-6"]["tier"], by["A-1"]["tier"]), ("small", "large", "medium"))
        self.assertEqual(by["A-1"]["goal"], "Change backend/Logic and more.")
        self.assertEqual(plan["doneKeys"], ["Z-1"])
        self.assertEqual(plan["config"], {"testCommand": "make test", "providers": ["prov"]})  # only per-run choices

    def test_plan_is_accepted_by_init(self):
        self.mm("intake", "--providers", "prov", "--project", "A", "--test-command", "make test", "--out", str(self.out))
        self.fake.on(["git", "ls-remote", "--heads", "origin", "staging"], Result(0, "abc\trefs/heads/staging\n"))
        code, out = self.mm("init", "--plan", str(self.out))
        self.assertEqual(code, 0, out)
        self.assertIn("5 missions", out)

    def test_plan_sets_emulator_from_areas_and_init_keeps_it(self):
        (self.repo / "src" / "frontend" / "lib").mkdir(parents=True)
        self.issues = {"A-1": issue("A-1", "Add endpoint", "Change backend/Logic and more."),
                       "A-7": issue("A-7", "Widget spacing", "Change src/frontend/lib only.")}
        self.fake.on(["acli", "jira", "workitem", "search"], Result(0, json.dumps([{"key": k} for k in self.issues])))
        code, out = self.mm("intake", "--providers", "prov", "--project", "A", "--test-command", "make test", "--out", str(self.out))
        self.assertEqual(code, 0, out)
        by = {m["id"]: m for m in json.loads(self.out.read_text(encoding="utf-8"))["missions"]}
        self.assertEqual((by["A-1"]["emulator"], by["A-7"]["emulator"]), (False, True))
        self.assertRegex(out, r"A-7\[\w+,emu\]")
        self.fake.on(["git", "ls-remote", "--heads", "origin", "staging"], Result(0, "abc\trefs/heads/staging\n"))
        self.assertEqual(self.mm("init", "--plan", str(self.out))[0], 0)
        st = {m["id"]: m for m in self.state()["missions"]}
        self.assertEqual((st["A-1"]["emulator"], st["A-7"]["emulator"]), (False, True))

    def test_subtask_joins_parent_lane_and_state_dedupes(self):
        self.issues = {"A-1": issue("A-1", "Parent"), "A-2": issue("A-2", "Child", sub=True, parent="A-1"),
                       "A-3": issue("A-3", "Other")}
        self.fake.on(["acli", "jira", "workitem", "search"], Result(0, json.dumps([{"key": k} for k in self.issues])))
        self.write_state(state([mission("A-3", "L9", "running")], [lane("L9", ["A-3"], "A-3")]))
        code, out = self.mm("intake", "--project", "A", "--out", str(self.out))
        plan = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual([l["queue"] for l in plan["lanes"]], [["A-1", "A-2"]])  # A-3 already live


class IntakeReview(Intake):
    def intake(self, *extra):
        return self.mm("intake", "--providers", "prov", "--project", "A", "--out", str(self.out), *extra)

    def test_prints_reviewer_thread_request_with_configured_model(self):
        code, out = self.intake()
        self.assertEqual(code, 0, out)
        line = next(l for l in out.splitlines() if l.startswith("LAUNCH INTAKE "))
        req = json.loads(line[len("LAUNCH INTAKE "):])
        self.assertEqual((req["modelSelection"]["model"], req["workspaceStrategy"]), ("model-intake", {"type": "root"}))
        prompt = self.p("prompts", "intake-review.txt").read_text(encoding="utf-8")
        self.assertIn("intake-review.json", prompt)
        self.assertIn('{"threadId": "mgr-1", "message": "Intake reviewer finished. Run: mm intake-apply"', prompt)
        self.assertIn('"draftTier": "large"', prompt)

    def test_apply_overrides_tiers_areas_and_merges_lanes(self):
        (self.repo / "backend" / "Api").mkdir()
        self.intake()
        self.p("intake-review.json").write_text(json.dumps({"missions": [
            {"id": "A-3", "tier": "medium", "areas": ["backend/Api", "nope/missing"], "why": "touches api"},
            {"id": "A-6", "tier": "medium", "areas": []}, {"id": "A-1", "tier": "gigantic", "areas": []}],
            "sameLane": [["A-3", "A-5"]]}), encoding="utf-8")
        code, out = self.mm("intake-apply")
        self.assertEqual(code, 0, out)
        self.assertIn("REVIEW 2 changed, 1 same-lane links", out)
        plan = json.loads(self.out.read_text(encoding="utf-8"))
        by = {m["id"]: m for m in plan["missions"]}
        self.assertEqual((by["A-3"]["tier"], by["A-3"]["areas"]), ("medium", ["backend/Api"]))  # missing dir dropped
        self.assertEqual((by["A-6"]["tier"], by["A-1"]["areas"]), ("medium", ["backend/Logic"]))  # unknown tier ignored
        lane_of = {m["id"]: m["lane"] for m in plan["missions"]}
        self.assertEqual(lane_of["A-3"], lane_of["A-5"])

    def test_apply_without_result_keeps_the_draft(self):
        self.intake()
        before = self.out.read_text(encoding="utf-8")
        code, out = self.mm("intake-apply")
        self.assertEqual(code, 1)
        self.assertIn("reviewer wrote nothing", out)
        self.assertEqual(self.out.read_text(encoding="utf-8"), before)

    def test_no_review_prints_no_request(self):
        code, out = self.intake("--no-review")
        self.assertEqual(code, 0, out)
        self.assertNotIn("LAUNCH", out)

    def test_new_run_needs_the_providers_answer_before_any_agent(self):
        code, out = self.mm("intake", "--project", "A", "--out", str(self.out))
        self.assertEqual(code, 2)
        self.assertIn("first ask the user which of t3code's available providers", out)
        self.assertNotIn("LAUNCH", out)
        self.assertFalse(self.fake.called("acli"))

    def test_intake_refuses_a_reviewer_on_an_unchosen_provider(self):
        code, out = self.mm("intake", "--providers", "other", "--project", "A", "--out", str(self.out))
        self.assertEqual(code, 2)
        self.assertIn("models.intake: provider prov is not in providers (other)", out)
        self.assertNotIn("LAUNCH", out)

    def test_needs_jira_config(self):
        self.write_config(base_config(jira=None))
        code, out = self.intake()
        self.assertEqual(code, 2)
        self.assertIn("config.jira is null", out)


class WorktreeRelease(MMTest):
    def lane_state(self, wt, **kw):
        self.write_state(state([mission("A-1", "L1", "running")], [lane("L1", ["A-1"], "A-1", wt, "s1")], **kw))
        self.report("A-1", MERGED_REPORT.format(pr=3, key="A-1", areas="x"))

    def test_containers_mounting_the_worktree_are_removed_first(self):
        wt = self.worktree("L1")
        self.lane_state(wt, removeBindMountContainers=True)
        self.fake.on(["docker", "ps", "-a", "-q"], Result(0, "c1\nc2\n"))
        host = "/run/desktop/mnt/host/" + wt[0].lower() + wt[2:]
        self.fake.on(["docker", "inspect"], Result(0, f"/app-api-1|{wt.replace('/', chr(92))}/backend/db;\n"
                                                      f"/other|/var/lib/docker/volumes/x;\n"
                                                      f"/pg|{host}/backend/db/init;\n"))
        code, out = self.mm("ingest")
        self.assertEqual(code, 0, out)
        removed = [c[-1] for c in self.fake.called("docker", "rm", "-f")]
        self.assertEqual(sorted(removed), ["app-api-1", "pg"])
        calls = self.fake.calls
        self.assertLess(calls.index(["docker", "rm", "-f", "pg"]), calls.index(["git", "worktree", "remove", wt]))
        self.assertIn("WARN L1: removed container app-api-1", out)


    def test_containers_untouched_unless_configured(self):
        wt = self.worktree("L1")
        self.lane_state(wt)
        self.mm("ingest")
        self.assertFalse(self.fake.called("docker", "rm"))
        # the lane's own test stack still goes, volumes included
        self.assertEqual(self.fake.called("docker"),
                         [["docker", "compose", "-p", "app-test-l1", "down", "-v", "--remove-orphans"]])

    def test_retries_then_succeeds(self):
        wt = self.worktree("L1")
        self.lane_state(wt)
        self.fake.on(["git", "worktree", "remove"], Result(1, "", "Permission denied"), Result(1, "", "Permission denied"),
                     Result(0))
        code, out = self.mm("ingest")
        self.assertIn("L1 done → worktree removed", out)
        self.assertEqual(len(self.fake.called("git", "worktree", "remove")), 3)
    def test_leftover_empty_dirs_are_swept_when_git_dropped_the_worktree(self):
        wt = self.worktree("L1")
        (self.tmp / "wt" / "L1" / "backend" / "db").mkdir(parents=True)
        self.lane_state(wt)
        self.fake.on(["git", "worktree", "remove"], Result(1, "", "Permission denied"))
        code, out = self.mm("ingest")
        self.assertIn("L1 done → worktree removed", out)
        self.assertFalse((self.tmp / "wt" / "L1").exists())
        self.assertTrue(self.fake.called("git", "worktree", "prune"))

    def test_empty_folder_held_open_does_not_keep_the_lane(self):
        wt = self.worktree("L1")
        self.lane_state(wt)
        self.fake.on(["git", "worktree", "remove"], Result(1, "", "is not a working tree"))
        with mock.patch.object(manager.shutil, "rmtree", lambda *a, **k: None):  # the OS refuses: handle open
            code, out = self.mm("ingest")
        self.assertIn("L1 done → worktree removed", out)
        self.assertIn("still held open", out)
        self.assertEqual(self.state()["lanes"], [])

    def test_leftover_with_files_is_kept_and_flagged_then_retried_by_scrub(self):
        wt = self.worktree("L1")
        (self.tmp / "wt" / "L1" / "keep.txt").write_text("x", encoding="utf-8")
        self.lane_state(wt)
        self.fake.on(["git", "worktree", "remove"], Result(1, "", "Permission denied"))
        code, out = self.mm("ingest")
        self.assertIn("worktree kept", out)
        self.assertEqual(self.state()["lanes"][0]["cleanup"], "remove-failed")
        (self.tmp / "wt" / "L1" / "keep.txt").unlink()
        self.fake.on(["git", "worktree", "remove"], Result(0))
        self.fake.on(["git", "worktree", "list"], Result(0, f"worktree {self.repo}\nworktree {wt}\n"))
        code, out = self.mm("scrub")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["lanes"], [])


class Commit(WorkerTest):
    def test_rejects_non_conventional(self):
        code, out = self.mm("commit", "A-1", "-m", "did stuff")
        self.assertEqual(code, 2)

    def test_stages_paths_and_adds_footer(self):
        self.fake.on(["git", "diff", "--cached", "--name-only"], Result(0, "a.cs\nb.cs\n"))
        self.fake.on(["git", "rev-parse", "--short", "HEAD"], Result(0, "abc1234\n"))
        code, out = self.mm("commit", "A-1", "-m", "feat(api): add retry", "--trailer", "Co-Authored-By: Bot <b@x>",
                            "--", "a.cs", "b.cs")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.called("git", "add", "--", "a.cs", "b.cs"))
        commit = self.fake.called("git", "commit")[0]
        self.assertEqual(commit[-1], "Refs: A-1\nCo-Authored-By: Bot <b@x>")
        self.assertIn("feat(api): add retry", commit)
        self.assertTrue(self.p("status", "A-1.txt").read_text(encoding="utf-8").startswith("committing"))

    def test_nothing_staged(self):
        code, out = self.mm("commit", "A-1", "-m", "fix: x")
        self.assertEqual(code, 1)
        self.assertIn("nothing staged", out)


class Pr(WorkerTest):
    def setUp(self):
        super().setUp()
        st = self.state()
        st["config"]["delivery"] = "pr"
        st["config"]["jira"].update(siteUrl="https://x.atlassian.net", doneOnMerge="worker")
        st["source"] = {"type": "jira"}
        self.write_state(st)
        self.fake.on(["git", "branch", "--show-current"], Result(0, "feat/A-1\n"))
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, HEAD + "\n"))
        self.fake.on(["gh", "pr", "view"], Result(1, "", "no pull requests found"))
        self.fake.on(["gh", "pr", "create"], Result(0, f"{URL}\n"))
        self.fake.on(["acli", "jira", "workitem", "view"], Result(0, json.dumps({"fields": {
            "status": {"name": "In Progress"}, "assignee": {"x": 1}, "labels": ["mission-manager"]}})))
        for verb in ("transition", "comment"):
            self.fake.on(["acli", "jira", "workitem", verb], OK_JSON)

    def test_push_create_review_request_jira(self):
        code, out = self.mm("pr", "A-1", "--title", "Add retry", "--body", "Also touches A-2.", "--tests", "backend PASS 12; frontend PASS 30")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.called("git", "push", "-u", "origin", "feat/A-1"))
        create = self.fake.called("gh", "pr", "create")[0]
        self.assertEqual(create[create.index("--title") + 1], "A-1: Add retry")
        with open(create[create.index("--body-file") + 1], encoding="utf-8") as f:
            body = f.read()
        self.assertTrue(body.startswith("Jira: [A-1](https://x.atlassian.net/browse/A-1)"))
        self.assertIn("[A-2](https://x.atlassian.net/browse/A-2)", body)
        self.assertIn('LAUNCH REVIEW {"title": "mm review #14 A-1"', out)
        comment = self.fake.called("gh", "pr", "comment")[0]
        self.assertEqual(comment[3], "14")
        self.assertIn("backend PASS 12; frontend PASS 30", comment[-1])
        rv = json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))
        self.assertEqual((rv["url"], rv["jiraComment"]), (URL, URL))
        tr = self.fake.called("acli", "jira", "workitem", "transition")[0]
        self.assertEqual(tr[tr.index("--status") + 1], "In Review")

    def test_tests_flag_required(self):  # optional only while tests are paused (test_tests_paused.py)
        code, out = self.mm("pr", "A-1", "--title", "t", "--body", "x")
        self.assertEqual(code, 2)
        self.assertIn("--tests required", out)
        self.assertFalse(self.fake.called("git", "push"))

    def test_tests_comment_failure_only_warns(self):
        self.fake.on(["gh", "pr", "comment"], Result(1, "", "boom"))
        code, out = self.mm("pr", "A-1", "--title", "A-1 x", "--body", "x", "--tests", "t")
        self.assertEqual(code, 0, out)
        self.assertIn("tests comment failed", out)

    def test_existing_open_pr_is_reused(self):
        self.fake.on(["gh", "pr", "view"], Result(0, json.dumps({"number": 14, "url": URL, "state": "OPEN"})))
        code, out = self.mm("pr", "A-1", "--title", "A-1 Add retry", "--body", "x", "--tests", "backend PASS 12; frontend PASS 30")
        self.assertEqual(code, 0, out)
        self.assertIn("PR already open", out)
        self.assertFalse(self.fake.called("gh", "pr", "create"))

    def test_jira_failure_only_warns(self):
        self.fake.on(["acli", "jira", "workitem", "view"], Result(1, "", "boom"))
        code, out = self.mm("pr", "A-1", "--title", "A-1 x", "--body", "x", "--tests", "backend PASS 12; frontend PASS 30")
        self.assertEqual(code, 0, out)
        self.assertIn("WARN", out)
        self.assertEqual(out.count("LAUNCH REVIEW "), 1)


    def test_paused_reviews_open_the_pr_but_request_nothing(self):
        self.p("reviews-paused").write_text("", encoding="utf-8")
        code, out = self.mm("pr", "A-1", "--title", "A-1 x", "--body", "x", "--tests", "t")
        self.assertEqual(code, 1)
        self.assertTrue(self.fake.called("gh", "pr", "create"))
        self.assertNotIn("LAUNCH", out)
    def test_push_delivery_refused(self):
        st = self.state()
        st["config"]["delivery"] = "push"
        self.write_state(st)
        self.assertEqual(self.mm("pr", "A-1", "--title", "t", "--tests", "x")[0], 2)


class Rebase(WorkerTest):
    def setUp(self):
        super().setUp()
        self.fake.on(["git", "branch", "--show-current"], Result(0, "feat/A-1\n"))
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, "aaaaaaa\n"), Result(0, "bbbbbbb\n"))
        passing_tests(self.fake)

    def test_no_pr_stops_with_next(self):
        code, out = self.mm("rebase", "A-1")
        self.assertEqual(code, 0, out)
        self.assertIn("rebased onto origin/staging", out)
        self.assertFalse(self.fake.called("git", "push"))
        self.assertIn("mm pr A-1", out)

    def test_open_pr_force_pushes_comments_and_retriggers(self):
        self.review_json()
        code, out = self.mm("rebase", "A-1", "--reason", "A-0 merged")
        self.assertEqual(code, 0, out)
        push = self.fake.called("git", "push")[0]
        self.assertEqual(push[:3], ["git", "push", "--force-with-lease"])
        self.assertEqual(push[-1], "HEAD:refs/heads/feat/A-1")
        self.assertIn("A-0 merged", self.fake.called("gh", "pr", "comment")[0][-1])
        self.assertEqual(out.count("LAUNCH REVIEW "), 1)

    def test_head_unchanged_skips_push(self):
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, "aaaaaaa\n"))
        self.review_json()
        code, out = self.mm("rebase", "A-1")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.fake.called("git", "push"))


    def conflict(self, resolver):
        st = self.state()
        st["config"]["conflictResolver"] = resolver
        self.write_state(st)
        self.fake.on(["git", "rebase", "origin/staging"], Result(1, "", "CONFLICT"))
        old = (l10n.rebase_in_progress, l10n.cmd_l10n_resolve)
        self.addCleanup(lambda: (setattr(l10n, "rebase_in_progress", old[0]), setattr(l10n, "cmd_l10n_resolve", old[1])))
        calls = []
        l10n.rebase_in_progress = lambda: True
        l10n.cmd_l10n_resolve = lambda ctx, args: (calls.append(1), 1)[1]
        code, out = self.mm("rebase", "A-1")
        self.assertEqual(code, 1)
        self.assertIn("ESCALATE", out)
        self.assertTrue(self.fake.called("git", "rebase", "--abort"))
        return calls

    def test_conflict_without_resolver_escalates(self):
        self.assertEqual(self.conflict(None), [])

    def test_configured_resolver_runs_and_non_mechanical_escalates(self):
        self.assertEqual(self.conflict("flutter-l10n"), [1])
    def test_same_failures_as_baseline_is_ok_new_failures_stop(self):
        self.p("status", "A-1.baseline.json").write_text(
            json.dumps({"failing": ["t1"], "code": 1, "sha": "ba5e000", "clean": True}), encoding="utf-8")
        for shell in ("bash", "cmd"):
            self.fake.on([shell], Result(1, "Failed t1\n"))
        code, out = self.mm("rebase", "A-1")
        self.assertEqual(code, 0, out)
        for shell in ("bash", "cmd"):
            self.fake.on([shell], Result(1, "Failed t1\nFailed t2\n"))
        code, out = self.mm("rebase", "A-1")
        self.assertEqual(code, 1)
        self.assertIn("NEW failures: t2", out)


class ReviewerCleanup(MMTest):
    """A reviewer's own worktree and branch are removed once its mission merged, unless something in it would be lost."""

    BRANCH = "mm/review-a-1-1-20261201t175938z"

    def setUp(self):
        super().setUp()
        self.folder = self.tmp / "t3-trees" / "review"
        self.folder.mkdir(parents=True)
        self.write_state(state([mission("A-1", "L1", "running"), mission("A-10", "L2", "running")],
                               [lane("L1", ["A-1"], "A-1"), lane("L2", ["A-10"], "A-10")]))
        self.report("A-1", MERGED_REPORT.format(pr=3, key="A-1", areas="x"))
        self.trees((self.folder, self.BRANCH))

    def trees(self, *rows):
        text = f"worktree {self.repo}\nHEAD 1\nbranch refs/heads/main\n\n" + "".join(
            f"worktree {path}\nHEAD 2\nbranch refs/heads/{branch}\n\n" for path, branch in rows)
        self.fake.on(["git", "worktree", "list"], Result(0, text))

    def removed(self):
        return [c[-1] for c in self.fake.called("git", "worktree", "remove")]

    def deleted(self):
        return [c[-1] for c in self.fake.called("git", "branch", "-D")]

    def test_clean_reviewer_worktree_and_branch_are_removed(self):
        code, out = self.mm("ingest")
        self.assertEqual(code, 0, out)
        self.assertEqual([Path(p) for p in self.removed()], [self.folder])
        self.assertIn(self.BRANCH, self.deleted())
        self.assertIn("reviewer worktree removed", out)
        self.assertNotIn("--force", sum(self.fake.calls, []))

    def test_dirty_reviewer_worktree_is_kept(self):
        self.fake.on(["git", "-C", str(self.folder).replace("\\", "/"), "status"], Result(0, "?? notes.md\n"))
        out = self.mm("ingest")[1]
        self.assertEqual(self.removed(), [])
        self.assertNotIn(self.BRANCH, self.deleted())
        self.assertIn("notes.md", out)

    def test_branch_with_commits_found_nowhere_else_is_kept(self):
        self.fake.on(["git", "log", "--oneline", self.BRANCH], Result(0, "abc1 local work\n"))
        out = self.mm("ingest")[1]
        self.assertEqual(self.removed(), [])
        self.assertNotIn(self.BRANCH, self.deleted())
        self.assertIn("commits on no remote", out)

    def test_other_missions_and_other_branches_are_left_alone(self):
        self.trees((self.folder, "mm/review-a-10-1-20261201t175938z"), (self.tmp / "mine", "mm/review-a-1-notes"))
        (self.tmp / "mine").mkdir()
        self.mm("ingest")
        self.assertEqual(self.removed(), [])

    def test_scrub_retries_for_merged_missions(self):
        self.trees()
        self.mm("ingest")
        self.trees((self.folder, self.BRANCH))
        code, out = self.mm("scrub")
        self.assertEqual(code, 0, out)
        self.assertEqual([Path(p) for p in self.removed()], [self.folder])


class ReplyBatchAndMerge(WorkerTest):
    def threads(self):
        self.pr(threads=[thread("T1", [comment("x")]), thread("T2", [comment("y")])])
        self.mm("review", "check", "A-1")

    def test_several_threads_one_text(self):
        self.threads()
        code, out = self.mm("review", "reply", "A-1", "T1", "T2", "--fixed", "renamed both")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.fake.called("gh", "api", "repos/own/rep/pulls/14/comments/100/replies")), 2)
        rv = json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))
        self.assertEqual(rv["handled"], ["T1", "T2"])

    def test_batch_file_mixed(self):
        self.threads()
        f = self.tmp / "b.json"
        f.write_text(json.dumps([{"thread": "T1", "fixed": "done"}, {"thread": "T2", "declined": "out of scope"}]),
                     encoding="utf-8")
        code, out = self.mm("review", "reply", "A-1", "--batch", str(f))
        self.assertEqual(code, 0, out)
        rv = json.loads(self.p("status", "A-1.review.json").read_text(encoding="utf-8"))
        self.assertEqual((rv["handled"], list(rv["declined"])), (["T1"], ["T2"]))

    def test_needs_exactly_one_action(self):
        self.threads()
        self.assertEqual(self.mm("review", "reply", "A-1", "T1")[0], 2)
        self.assertEqual(self.mm("review", "reply", "A-1", "T1", "--fixed", "a", "--declined", "b")[0], 2)

    def test_merge_with_summary_writes_report(self):
        self.proven_head(HEAD)
        self.pr(comments=[comment("Approved 3fa9c21")])
        self.fake.on(["git", "log"], Result(0, "abc1 feat: x\n"))
        code, out = self.mm("review", "merge", "A-1", "--summary", "did it", "--areas", "backend/x", "--tests", "green")
        self.assertEqual(code, 0, out)
        text = self.p("reports", "A-1.md").read_text(encoding="utf-8")
        self.assertIn("STATUS: merged", text)
        self.assertIn("SUMMARY: did it", text)
        self.assertIn("backend/x", text)

    def test_merge_refused_writes_no_report(self):
        self.pr(comments=[comment("Approved 1111111")])
        code, out = self.mm("review", "merge", "A-1", "--summary", "did it")
        self.assertEqual(code, 1)
        self.assertFalse(self.p("reports", "A-1.md").exists())


if __name__ == "__main__":
    unittest.main()
