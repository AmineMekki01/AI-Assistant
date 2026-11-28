"""Clipboard and "what's on my screen" (screencapture + a vision model)."""

from __future__ import annotations

import base64
import io
import os
import subprocess
import tempfile
from pathlib import Path

from ..runtime import tool
from ..core.shell import run_subprocess as _run_subprocess

MAX_CLIPBOARD_CHARS = 8000
MAX_IMAGE_SIDE = 1600  # downscale before upload: faster and cheaper, text stays readable


@tool(name="clipboard_get", description="Read the text currently on the user's clipboard.")
async def clipboard_get() -> str:
    proc = await _run_subprocess(["pbpaste"], timeout=5)
    text = proc.stdout or ""
    if not text.strip():
        return "The clipboard is empty (or holds no text)."
    return text[:MAX_CLIPBOARD_CHARS]


@tool(
    name="clipboard_set",
    description="Put text on the user's clipboard so they can paste it (e.g. a drafted reply, an address).",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "Text to copy"}},
        "required": ["text"],
    },
)
async def clipboard_set(text: str) -> str:
    if not text:
        return "Error: text is required."
    subprocess.run(["pbcopy"], input=text, text=True, check=True, timeout=5)
    return f"Copied {len(text)} characters to the clipboard."


def _jpeg_b64(png_path: Path) -> str:
    from PIL import Image

    img = Image.open(png_path).convert("RGB")
    img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


@tool(
    name="screen_describe",
    description=(
        "Look at the user's screen and answer a question about it ('what's on my screen', "
        "'summarise this page', 'what does this error say'). Takes a screenshot of the main display."
    ),
    parameters={
        "type": "object",
        "properties": {"question": {"type": "string", "description": "What the user wants to know about the screen"}},
        "required": [],
    },
)
async def screen_describe(question: str = "") -> str:
    with tempfile.TemporaryDirectory() as tmp:
        shot = Path(tmp) / "screen.png"
        # -x: no shutter sound, -m: main display only
        proc = await _run_subprocess(["screencapture", "-x", "-m", str(shot)], timeout=10)
        if proc.returncode != 0 or not shot.exists():
            return (
                "Error: could not take a screenshot. Allow Screen Recording for the app running "
                "JARVIS in System Settings -> Privacy & Security."
            )
        image_b64 = _jpeg_b64(shot)

    from openai import AsyncOpenAI

    resp = await AsyncOpenAI().chat.completions.create(
        model=os.getenv("OPENAI_VISION_MODEL", "gpt-5.4-mini"),
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": (question or "Describe what is on this screen.")
                 + " Answer in a few plain spoken sentences."},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
            ],
        }],
    )
    return (resp.choices[0].message.content or "").strip() or "I couldn't make out the screen."
