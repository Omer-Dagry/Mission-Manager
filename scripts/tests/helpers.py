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

from mmlib import clock, emulator, run  # noqa: E402
from mmlib.run import Result  # noqa: E402

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)


class FakeRunner:
    """Answers subprocess calls by longest matching argv prefix. Records every call."""

    def __init__(self):
        self.calls = []
        self.rules = []

    def on(self, prefix, *responses):
        """responses: Result objects (used in order, last one repeats) or callables(args, cwd)."""
        self.rules.insert(0, (tuple(prefix), list(responses)))  # newest wins among equal prefixes
        self.rules.sort(key=lambda r: -len(r[0]))

    def __call__(self, args, cwd):
        self.calls.append(args)
        for prefix, responses in self.rules:
            if tuple(args[: len(prefix)]) == prefix:
                resp = responses.pop(0) if len(responses) > 1 else responses[0]
                return resp(args, cwd) if callable(resp) else resp
        return Result(0, "", "")

    def called(self, *prefix):
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]


def agents_json(*entries):
    return Result(0, json.dumps(list(entries)))


class MMTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mmtest-"))
        self.repo = self.tmp / "repo"
        (self.repo / ".missions").mkdir(parents=True)
        self.fake = FakeRunner()
        self.fake.on(["claude", "agents"], agents_json())
        self.fake.on(["git", "worktree", "list"], Result(0, f"worktree {self.repo}\n"))
        # Emulator: never touch the real one. Default = emulator-5554 online + booted, no emulator processes.
        adb = emulator.adb_exe({})
        self.fake.on([adb, "devices"], Result(0, "List of devices attached\nemulator-5554\tdevice\n\n"))
        self.fake.on([adb, "-s"], Result(0, "1\n"))
        self._emu_patches = [mock.patch.object(emulator, "emulator_processes", return_value=[]),
                             mock.patch.object(emulator, "spawn_detached", side_effect=AssertionError("real boot"))]
        for p in self._emu_patches:
            p.start()
        run.set_runner(self.fake)
        clock.set_now(NOW)
        clock.set_sleep(lambda s: None)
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
        self.p("state.json").write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        for d in ("reports/ingested", "status", "locks", "archived", "logs", "prompts"):
            self.p(*d.split("/")).mkdir(parents=True, exist_ok=True)
        for ln in st.get("lanes", []):
            self.p("events", ln["id"], "done").mkdir(parents=True, exist_ok=True)

    def state(self):
        return json.loads(self.p("state.json").read_text(encoding="utf-8"))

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
         "links": [], "base": None, "model": "claude-sonnet-5-5", "lane": lane, "status": status,
         "branch": None, "attempts": 0, "summary": None, "pr": None}
    m.update(kw)
    return m


def lane(lid, queue, current=None, worktree=None, short=None, **kw):
    ln = {"id": lid, "queue": list(queue), "current": current, "worktree": worktree, "eventsDir": f"x/{lid}",
          "session": {"short": short, "uuid": f"uuid-{short}" if short else None,
                      "model": "claude-sonnet-5-5" if short else None},
          "sessionsUsed": [], "missionsDone": [], "hold": None}
    ln.update(kw)
    return ln


def state(missions, lanes, **config):
    cfg = {"baseBranch": "staging", "delivery": "pr", "testCommand": "make test", "maxSessions": 3,
           "draining": False, "review": {"timeoutMin": 30, "selfTag": "🤖 Claude:"},
           "jira": {"doneOnMerge": "automation"}}
    cfg.update(config)
    return {"schemaVersion": 2, "source": {}, "config": cfg, "doneKeys": [], "missions": missions, "lanes": lanes}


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
