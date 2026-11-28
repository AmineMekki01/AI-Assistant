"""Tiny stdio MCP server used by tests/test_mcp_client.py."""
from mcp.server import MCPServer

server = MCPServer("echo")


@server.tool(description="Add two numbers.")
def add(a: int, b: int) -> str:
    return str(a + b)


@server.tool(description="Always fails.")
def boom() -> str:
    raise ValueError("kaboom")


if __name__ == "__main__":
    server.run("stdio")
