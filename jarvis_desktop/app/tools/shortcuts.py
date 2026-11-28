"""Run the user's Apple Shortcuts (HomeKit, Notes, Messages, Focus, ...) via the `shortcuts` CLI."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import List

from ..runtime import tool
from ..core.shell import run_subprocess as _run_subprocess


async def _names() -> List[str]:
    proc = await _run_subprocess(["shortcuts", "list"], timeout=15)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "").strip() or "shortcuts list failed")
    return [n.strip() for n in proc.stdout.splitlines() if n.strip()]


@tool(
    name="shortcuts_list",
    description="List the user's Apple Shortcuts by name. Call this to find the right shortcut before shortcuts_run.",
)
async def shortcuts_list() -> str:
    try:
        names = await _names()
    except Exception as e:
        return f"Error listing shortcuts: {e}"
    return "Shortcuts:\n" + "\n".join(names) if names else "The user has no shortcuts yet."


@tool(
    name="shortcuts_run",
    description=(
        "Run one of the user's Apple Shortcuts by exact name, optionally with text input, and "
        "return its output. This is how JARVIS controls the home (HomeKit), Focus modes, Notes, "
        "Messages and anything else the user automated. Names can be in any language. "
        "The first call only returns a preview: tell the user what will run, and call again "
        "with the same arguments after they say yes."
    ),
    requires_confirm=True,
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Shortcut name as returned by shortcuts_list"},
            "input": {"type": "string", "description": "Optional text passed to the shortcut as input"},
        },
        "required": ["name"],
    },
)
async def shortcuts_run(name: str, input: str = "") -> str:
    try:
        names = await _names()
    except Exception as e:
        return f"Error listing shortcuts: {e}"
    match = next((n for n in names if n.lower() == (name or "").strip().lower()), None)
    if match is None:
        return f"No shortcut named '{name}'. Available: {', '.join(names) or 'none'}."

    with tempfile.TemporaryDirectory() as tmp:
        out_path = Path(tmp) / "output.txt"
        args = ["shortcuts", "run", match, "--output-path", str(out_path), "--output-type", "public.plain-text"]
        if input:
            in_path = Path(tmp) / "input.txt"
            in_path.write_text(input, encoding="utf-8")
            args += ["--input-path", str(in_path)]
        try:
            proc = await _run_subprocess(args, timeout=60)
        except Exception as e:  # asyncio.TimeoutError and friends
            return f"Error: shortcut '{match}' did not finish ({type(e).__name__})."
        if proc.returncode != 0:
            return f"Error running '{match}': {(proc.stderr or '').strip() or 'failed'}"
        output = out_path.read_text(encoding="utf-8", errors="replace").strip() if out_path.exists() else ""
    return f"Ran '{match}'." + (f" Output: {output[:2000]}" if output else "")
