"""Test fixtures: temp repo with .missions/, fake subprocess runner, pinned clock."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mm  # noqa: E402
from unittest import mock  # noqa: E402

from mmlib import clock, codegraph, config as C, emulator, run, t3  # noqa: E402
from mmlib.run import Result  # noqa: E402

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)


def target(model):
    return {"provider": "prov", "model": model, "options": {}}


def isolation(**over):
    out = {"match": "run_all_tests", "args": [{"flag": "-PortOffset", "value": "{portOffset}"},
                                                  {"flag": "-ProjectName", "value": "{project}"}],
           "project": "app-test-{lane}", "ports": [3000, 5432, 8080], "portStep": 100,
           "env": {"APP_CI_ROOT": "X:\\app-ci"}, "sweepDir": "X:\\app-ci\\{project}"}
    out.update(over)
    return out


def emulator_cfg(**over):
    out = {"avd": "Test_Phone", "serial": "emulator-5554", "androidSdk": "X:\\sdk", "headless": False,
           "memoryMb": None, "noSnapshot": False, "gpu": None, "logOutput": True,
           "bootMaxMin": 4, "idleCloseMin": 5, "timeoutMin": 40, "match": "run_all_tests",
           "unlessArgs": ["-SkipUiTests", "-ServicesOnly"], "skipArg": "-SkipUiTests",
           "waiver": "Emulator stage skipped with the owner's permission",
           "areaRegex": r"(?:^|/)(?:frontend|flutter)(?:/|$)|^lib(?:/|$)|\.dart$",
           "textRegex": r"\b(?:flutter|frontend|dart)\b"}
    out.update(over)
    return out


def base_config(**over):
    """A complete, valid config.json. Keyword args replace top-level keys; `review` is merged."""
    cfg = C.template()
    cfg.update(baseBranch="staging", worktreeRoot="../repo-worktrees", testCommand="make test", providers=["prov"])
    cfg["models"].update(tiers={t: target(f"model-{t}") for t in ("small", "medium", "large")},
                         intake=target("model-intake"))
    cfg["review"].update(levels={n: target(f"review-{n}") for n in ("light", "standard", "deep")},
                         selfTag="🤖 Claude:")
    cfg["jira"] = {"siteUrl": "https://x.atlassian.net", "jql": "project = {project}", "label": "mission-manager",
                   "doneOnMerge": "automation", "statuses": {"start": "In Progress", "review": "In Review", "done": "Done"}}
    cfg["testIsolation"] = isolation()
    cfg["emulator"] = emulator_cfg()
    for section in ("review", "jira"):  # partial overrides merge into the section
        if isinstance(over.get(section), dict):
            cfg[section].update(over.pop(section))
    cfg.update(over)
    return cfg


class FakeRunner:
    """Answers subprocess calls by longest matching argv prefix. Records every call."""

    def __init__(self):
        self.calls = []
        self.inputs = []  # (argv, stdin) per call, same order as calls
        self.rules = []

    def on(self, prefix, *responses):
        """responses: Result objects (used in order, last one repeats) or callables(args, cwd)."""
        self.rules.insert(0, (tuple(prefix), list(responses)))  # newest wins among equal prefixes
        self.rules.sort(key=lambda r: -len(r[0]))

    def __call__(self, args, cwd, input=None):
        self.calls.append(args)
        self.inputs.append((args, input))
        for prefix, responses in self.rules:
            if tuple(args[: len(prefix)]) == prefix:
                resp = responses.pop(0) if len(responses) > 1 else responses[0]
                return resp(args, cwd) if callable(resp) else resp
        return Result(0, "", "")

    def called(self, *prefix):
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]


def json_result(value):
    return Result(0, json.dumps(value))


class MMTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mmtest-"))
        self.repo = self.tmp / "repo"
        (self.repo / ".missions").mkdir(parents=True)
        self.fake = FakeRunner()
        self.fake.on(["git", "worktree", "list"], Result(0, f"worktree {self.repo}\n"))
        # Emulator: never touch the real one. Default = emulator-5554 online + booted, no emulator processes.
        adb = emulator.adb_exe(base_config())
        self.fake.on([adb, "devices"], Result(0, "List of devices attached\nemulator-5554\tdevice\n\n"))
        self.fake.on([adb, "-s"], Result(0, "1\n"))
        self._emu_patches = [mock.patch.object(emulator, "emulator_processes", return_value=[]),
                             mock.patch.object(emulator, "spawn_detached", side_effect=AssertionError("real boot"))]
        # t3code: never the real CLI. Default = none, so mm prints the tool call (test_t3 turns it on).
        self._emu_patches.append(mock.patch.object(t3, "find", return_value=None))
        # Companion skills: never the ones installed on this machine. Tests add their own under self.tmp.
        self._emu_patches.append(mock.patch.object(C, "SKILLS_DIR", self.tmp / "companions"))
        # codebase-memory-mcp: never the installed one; test_codegraph turns it on.
        self._emu_patches.append(mock.patch.object(codegraph, "available", return_value=False))
        for p in self._emu_patches:
            p.start()
        run.set_runner(self.fake)
        clock.set_now(NOW)
        clock.set_sleep(lambda s: None)
        (self.repo / ".missions" / "manager-thread").write_text("mgr-1\n", encoding="utf-8")
        self._env = os.environ.get("MM_REPO")
        os.environ["MM_REPO"] = str(self.repo)

    def tearDown(self):
        for p in self._emu_patches:
            p.stop()
        run.set_runner(None)
        clock.set_now(None)
        clock.set_sleep(None)
        if self._env is None:
            os.environ.pop("MM_REPO", None)
        else:
            os.environ["MM_REPO"] = self._env
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- helpers ---
    def p(self, *parts):
        return self.repo.joinpath(".missions", *parts)

    def mm(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = mm.main(list(argv))
        return code, buf.getvalue()

    def write_state(self, st):
        st = dict(st)
        cfg = dict(st.pop("config"))
        st["draining"] = cfg.pop("draining", False)
        self.write_config(cfg)
        self.p("state.json").write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        for d in ("reports/ingested", "status", "locks", "archived", "logs", "prompts"):
            self.p(*d.split("/")).mkdir(parents=True, exist_ok=True)

    def write_config(self, cfg):
        self.p("config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def config(self):
        return json.loads(self.p("config.json").read_text(encoding="utf-8"))

    def state(self):
        """state.json with config.json attached (as mmlib.state.load sees it)."""
        st = json.loads(self.p("state.json").read_text(encoding="utf-8"))
        st["config"] = {**self.config(), "draining": st.get("draining", False)}
        return st

    def proven_head(self, sha):
        """HEAD is `sha` and the full test command already passed on it (what the delivery gate requires)."""
        self.fake.on(["git", "rev-parse", "HEAD"], Result(0, sha + "\n"))
        self.p("tested").mkdir(parents=True, exist_ok=True)
        self.p("tested", sha).write_text("{}", encoding="utf-8")

    def report(self, key, text):
        path = self.p("reports", f"{key}.md")
        path.write_text(text, encoding="utf-8")
        old = NOW.timestamp() - 60
        os.utime(path, (old, old))
        return path

    def heartbeat(self, key, phase, minutes_ago, pr=None):
        t = clock.iso(datetime.fromtimestamp(NOW.timestamp() - minutes_ago * 60, timezone.utc))
        self.p("status", f"{key}.txt").write_text(f"{phase} {t} {pr or '-'}\n", encoding="utf-8")

    def worktree(self, name):
        wt = self.tmp / "wt" / name
        wt.mkdir(parents=True, exist_ok=True)
        return str(wt).replace("\\", "/")


def mission(key, lane, status="pending", **kw):
    m = {"id": key, "jira": key, "title": f"title {key}", "goal": "goal", "areas": [], "blockedBy": [],
         "links": [], "base": None, "tier": "medium", "lane": lane, "status": status,
         "branch": None, "attempts": 0, "summary": None, "pr": None}
    m.update(kw)
    return m


def lane(lid, queue, current=None, worktree=None, thread=None, **kw):
    ln = {"id": lid, "queue": list(queue), "current": current, "worktree": worktree,
          "worker": {"threadId": thread,
                     "tier": "medium" if thread else None, "mission": current if thread else None},
          "workersUsed": [], "missionsDone": [], "hold": None}
    ln.update(kw)
    return ln


def state(missions, lanes, **config):
    config.setdefault("draining", False)
    return {"schemaVersion": 3, "source": {}, "config": base_config(**config), "doneKeys": [],
            "missions": missions, "lanes": lanes}


MERGED_REPORT = """STATUS: merged
PR: https://github.com/o/r/pull/{pr}
ROUNDS: 1
COMMITS:
abc1234 feat(x): one
def5678 test(x): two
FILES:
backend/a.cs
AREAS:
{areas}
TESTS: all green
SUMMARY: did {key}
NOTES:
"""
