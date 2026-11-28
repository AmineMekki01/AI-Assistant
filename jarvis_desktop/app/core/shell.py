"""Run subprocesses (osascript, open, mdfind, shortcuts, ...) without blocking the event loop."""

from __future__ import annotations

import asyncio
import subprocess
from typing import List


async def run_subprocess(args: List[str], timeout: float = 10.0) -> subprocess.CompletedProcess:
    """Run ``args`` in a worker thread; raises asyncio.TimeoutError if it hangs."""
    return await asyncio.wait_for(
        asyncio.get_running_loop().run_in_executor(
            None,
            lambda: subprocess.run(args, capture_output=True, text=True, timeout=timeout),
        ),
        timeout=timeout + 1.0,
    )


async def run_osascript(script: str, timeout: float = 10.0) -> subprocess.CompletedProcess:
    return await run_subprocess(["osascript", "-e", script], timeout=timeout)
