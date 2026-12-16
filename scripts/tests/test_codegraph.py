"""codebase-memory-mcp is set up in a lane worktree only when installed."""
import json
import unittest
from unittest import mock

from helpers import MMTest, lane, mission, state
from mmlib import codegraph, dispatch


class CodeGraph(MMTest):
    def setup_lane(self):
        ctx = mock.Mock(repo=self.repo, p=self.p)
        ctx.act = lambda label, fn, *a, **k: fn(*a, **k)
        wt = self.tmp / "wt"
        codegraph.setup(ctx, str(wt))
        return ctx, wt

    def prompt(self):
        self.write_state(state([mission("A-1", "L1")], [lane("L1", ["A-1"])]))
        st = self.state()
        ctx = mock.Mock(repo=self.repo, p=self.p)
        return dispatch.build_prompt(ctx, st, st["missions"][0], st["lanes"][0], "new")[0]

    def test_installed(self):
        with mock.patch.object(codegraph, "available", return_value=True):
            ctx, wt = self.setup_lane()
            codegraph.setup(ctx, str(wt))  # again: nothing is duplicated
            self.assertIn(codegraph.NAME, self.prompt())
        self.assertTrue(self.fake.called(codegraph.NAME, "cli", "index_repository"))
        self.assertIn(codegraph.NAME, json.loads((wt / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"])
        local = json.loads((wt / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
        self.assertEqual(local["enabledMcpjsonServers"], [codegraph.NAME])
        excluded = (self.repo / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines()
        self.assertEqual([excluded.count(p) for p in codegraph.LOCAL_FILES], [1, 1])

    def test_not_installed(self):
        _, wt = self.setup_lane()
        self.assertFalse(wt.exists())
        self.assertFalse(self.fake.called(codegraph.NAME))
        self.assertNotIn(codegraph.NAME, self.prompt())


if __name__ == "__main__":
    unittest.main()
