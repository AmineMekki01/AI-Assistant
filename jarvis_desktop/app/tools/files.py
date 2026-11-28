"""Find and read the user's local files (Spotlight via `mdfind`)."""

from __future__ import annotations

from pathlib import Path

from ..runtime import tool
from ..core.shell import run_subprocess as _run_subprocess

MAX_READ_BYTES = 20_000


def _allowed(path: Path) -> str:
    """Return an error string if the path must not be read, else ''."""
    home = Path.home().resolve()
    if home != path and home not in path.parents:
        return "Error: only files inside the home folder can be read."
    if any(part.startswith(".") for part in path.relative_to(home).parts):
        # .ssh, .env, .aws, .jarvis tokens...: never send secrets to the model
        return "Error: hidden files and folders are off limits."
    return ""


@tool(
    name="files_search",
    description=(
        "Search the user's files with Spotlight. Matches file names and contents. "
        "Returns up to 10 paths, most recently modified first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Words to look for, e.g. 'invoice march' or 'resume'"},
            "name_only": {"type": "boolean", "description": "Match file names only (default false)"},
        },
        "required": ["query"],
    },
)
async def files_search(query: str, name_only: bool = False) -> str:
    query = (query or "").strip()
    if not query:
        return "Error: query is required."
    args = ["mdfind", "-onlyin", str(Path.home())] + (["-name", query] if name_only else [query])
    proc = await _run_subprocess(args, timeout=15)
    if proc.returncode != 0:
        return f"Error searching files: {(proc.stderr or '').strip()}"
    paths = [Path(p) for p in proc.stdout.splitlines() if p.strip()]
    paths = [p for p in paths if not _allowed(p) and p.exists()]
    paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if not paths:
        return f"No files found for '{query}'."
    return "\n".join(str(p) for p in paths[:10])


@tool(
    name="files_read",
    description="Read a text file from the user's home folder (first 20 KB). Use a path from files_search.",
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string", "description": "Absolute path or ~/..."}},
        "required": ["path"],
    },
)
async def files_read(path: str) -> str:
    target = Path(path or "").expanduser().resolve()
    err = _allowed(target)
    if err:
        return err
    if not target.is_file():
        return f"Error: no file at {target}."
    data = target.read_bytes()[:MAX_READ_BYTES]
    if b"\x00" in data:
        return "Error: that is a binary file, not text."
    text = data.decode("utf-8", errors="replace")
    more = " (truncated)" if target.stat().st_size > MAX_READ_BYTES else ""
    return f"{target.name}{more}:\n{text}"
