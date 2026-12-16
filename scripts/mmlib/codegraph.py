"""Optional codebase-memory-mcp for lane worktrees: used only when the binary is on PATH.

The one place in the skill that names an agent client: its project MCP settings have no vendor-neutral form.
"""
import json
import shutil
from pathlib import Path

from . import run
from .out import emit, short

NAME = "codebase-memory-mcp"
INDEX_TIMEOUT = 600  # dispatch holds the state lock while this runs
LOCAL_FILES = ("/.mcp.json", "/.claude/settings.local.json")


def available():
    return shutil.which(NAME) is not None


def setup(ctx, wt):
    """Index the lane worktree and register the server for its worker. Both files stay out of git."""
    if not available():
        return

    def index():
        r = run.run([NAME, "cli", "index_repository", "--repo-path", wt], timeout=INDEX_TIMEOUT)
        if not r.ok:
            emit("WARN", f"{NAME} index of {wt} failed: {short(r.err or r.out, 160)}")

    def register():
        conf = {"mcpServers": {NAME: {"type": "stdio", "command": NAME, "args": ["--tool-profile", "scout"]}}}
        Path(wt).mkdir(parents=True, exist_ok=True)
        Path(wt, ".mcp.json").write_text(json.dumps(conf, indent=2) + "\n", encoding="utf-8")
        local = Path(wt, ".claude", "settings.local.json")  # pre-approve the project server (no trust prompt)
        local.parent.mkdir(exist_ok=True)
        s = json.loads(local.read_text(encoding="utf-8")) if local.exists() else {}
        s["enabledMcpjsonServers"] = sorted(set(s.get("enabledMcpjsonServers", [])) | {NAME})
        local.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
        exclude = ctx.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        add = [p for p in LOCAL_FILES if p not in lines]
        if add:
            exclude.write_text("\n".join(lines + add) + "\n", encoding="utf-8")

    ctx.act(f"index {wt} with {NAME}", index)
    ctx.act(f"register {NAME} in {wt}", register)
