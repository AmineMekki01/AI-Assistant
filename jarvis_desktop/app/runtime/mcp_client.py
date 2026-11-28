"""Connect MCP servers from ~/.jarvis/mcp.json and expose their tools in REGISTRY.

Config is the common ``mcpServers`` format, so snippets from MCP server docs can be
pasted as-is::

    {"mcpServers": {
        "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/Users/me/Documents"]},
        "remote":     {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ..."}},
        "github":     {"command": "...", "tools": ["search_issues", "create_issue"]},
        "paused":     {"command": "...", "disabled": true}
    }}

Each tool is registered as ``mcp_<server>_<tool>``. Kept in its own file because
the Settings UI rewrites ~/.jarvis/settings.json wholesale.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Dict, List

from ..core.logging import StructuredLog
from .registry import REGISTRY, RegistryEntry

log = StructuredLog(__name__)

CONFIG_PATH = Path.home() / ".jarvis" / "mcp.json"

CONNECT_TIMEOUT_SECONDS = 60  # first `npx -y ...` run downloads the server

# Open servers, kept for the process lifetime. Contexts must stay in the task that
# entered them (anyio), hence run_mcp_servers() never returns.
_open_stacks: List[AsyncExitStack] = []


def load_config(path: Path | None = None) -> Dict[str, Dict[str, Any]]:
    path = path or CONFIG_PATH
    if not path.exists():
        return {}
    servers = json.loads(path.read_text()).get("mcpServers", {}) or {}
    return {name: cfg for name, cfg in servers.items() if not cfg.get("disabled")}


def tool_name(server: str, tool: str) -> str:
    """OpenAI function names: [A-Za-z0-9_-], max 64 chars."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"mcp_{server}_{tool}")[:64]


def _schema(input_schema: Dict[str, Any] | None) -> Dict[str, Any]:
    schema = dict(input_schema or {})
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return schema


def _result_text(result: Any) -> str:
    parts = [c.text for c in (getattr(result, "content", None) or []) if getattr(c, "text", None)]
    text = "\n".join(parts)
    structured = getattr(result, "structured_content", None)
    if not text and structured:
        text = json.dumps(structured, ensure_ascii=False, default=str)
    if getattr(result, "is_error", False):
        return f"Error: {text or 'tool failed'}"
    return text or "Done."


def register_session_tools(server: str, session: Any, tools: List[Any]) -> List[str]:
    names = []
    for t in tools:
        name = tool_name(server, t.name)

        async def handler(_tool=t.name, **kwargs):
            return _result_text(await session.call_tool(_tool, kwargs))

        annotations = getattr(t, "annotations", None)
        read_only = bool(annotations and getattr(annotations, "read_only_hint", False))
        REGISTRY.register(RegistryEntry(
            name=name,
            description=f"[{server}] {t.description or t.name}",
            parameters=_schema(getattr(t, "input_schema", None)),
            handler=handler,
            kind="mcp",
            module=f"mcp:{server}",
            requires_confirm=not read_only,  # external side effects need a spoken yes
        ))
        names.append(name)
    return names


async def _connect(server: str, cfg: Dict[str, Any]) -> List[str]:
    stack = AsyncExitStack()
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
            names = await _open(stack, server, cfg)
    except BaseException:
        await stack.aclose()  # don't leave a half-started server process behind
        raise
    _open_stacks.append(stack)
    return names


async def _open(_stack: AsyncExitStack, server: str, cfg: Dict[str, Any]) -> List[str]:
    from mcp import ClientSession

    if "url" in cfg:
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        http = await _stack.enter_async_context(create_mcp_http_client(headers=cfg.get("headers")))
        read, write = await _stack.enter_async_context(streamable_http_client(cfg["url"], http_client=http))
    else:
        from mcp.client.stdio import StdioServerParameters, stdio_client

        params = StdioServerParameters(
            command=cfg["command"],
            args=list(cfg.get("args", [])),
            env={**os.environ, **cfg.get("env", {})},
            cwd=cfg.get("cwd"),
        )
        read, write = await _stack.enter_async_context(stdio_client(params))

    session = await _stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    tools = (await session.list_tools()).tools
    if cfg.get("tools"):  # optional allowlist: big servers expose dozens of tools
        tools = [t for t in tools if t.name in set(cfg["tools"])]
    return register_session_tools(server, session, tools)


async def start_mcp_servers(config: Dict[str, Dict[str, Any]] | None = None) -> Dict[str, List[str]]:
    """Connect every configured server; a broken one is logged and skipped."""
    config = load_config() if config is None else config
    connected: Dict[str, List[str]] = {}
    for server, cfg in config.items():
        try:
            connected[server] = await _connect(server, cfg)
            log.info("mcp.connected", server=server, tools=connected[server])
        except Exception as e:
            log.error("mcp.connect_failed", server=server, error=str(e))
    return connected


async def run_mcp_servers() -> None:
    """Background task: connect all servers, then stay alive to keep them open."""
    config = load_config()
    if not config:
        return
    connected = await start_mcp_servers(config)
    total = sum(len(v) for v in connected.values())
    print(f"🔌 MCP: {len(connected)}/{len(config)} server(s) connected, {total} tool(s)", flush=True)
    await asyncio.Event().wait()
