import json
import sys
from pathlib import Path

import pytest

from app.runtime import mcp_client
from app.runtime.registry import REGISTRY

SERVER = str(Path(__file__).parent / "fixtures" / "mcp_echo_server.py")


def test_load_config_skips_disabled(tmp_path):
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"a": {"command": "x"}, "b": {"command": "y", "disabled": True}}}))
    assert list(mcp_client.load_config(cfg)) == ["a"]
    assert mcp_client.load_config(tmp_path / "missing.json") == {}


def test_tool_names_are_openai_safe():
    assert mcp_client.tool_name("home assistant", "turn.on") == "mcp_home_assistant_turn_on"
    assert len(mcp_client.tool_name("s" * 50, "t" * 50)) == 64


@pytest.mark.asyncio
async def test_real_stdio_server_tools_are_callable_through_registry():
    connected = await mcp_client.start_mcp_servers({
        "echo": {"command": sys.executable, "args": [SERVER]},
        "broken": {"command": "/nonexistent/binary"},
        "only_add": {"command": sys.executable, "args": [SERVER], "tools": ["add"]},
    })
    try:
        assert set(connected) == {"echo", "only_add"}  # broken server skipped, not fatal
        assert set(connected["echo"]) == {"mcp_echo_add", "mcp_echo_boom"}
        assert connected["only_add"] == ["mcp_only_add_add"]  # allowlist applied

        ok = await REGISTRY.call("mcp_echo_add", {"a": 2, "b": 40})
        assert ok == {"ok": True, "result": "42"}

        bad = await REGISTRY.call("mcp_echo_boom", {})
        assert bad["ok"] is True and bad["result"].startswith("Error:")  # server hides exception text
    finally:
        for stack in reversed(mcp_client._open_stacks):  # anyio: close newest first
            await stack.aclose()
        mcp_client._open_stacks.clear()
