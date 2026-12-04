import json

import pytest
import websockets
# Imported directly: another test module swaps out websockets.exceptions.
from websockets.exceptions import InvalidStatus

from app.core import websocket_bridge as bridge_module


async def _serve(monkeypatch, env=None):
    if env is None:
        monkeypatch.delenv("JARVIS_UI_ORIGINS", raising=False)
    else:
        monkeypatch.setenv("JARVIS_UI_ORIGINS", env)
    bridge = bridge_module.WebSocketBridge(port=0)
    server = await bridge._serve_ws()
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://localhost:{port}/ws"


@pytest.mark.asyncio
async def test_ui_origin_connects_and_foreign_origin_is_refused(monkeypatch):
    server, uri = await _serve(monkeypatch)
    try:
        async with websockets.connect(uri, origin="http://localhost:5175") as ws:
            assert json.loads(await ws.recv())["type"] == "status"

        with pytest.raises(InvalidStatus) as refused:
            await websockets.connect(uri, origin="https://evil.example")
        assert refused.value.response.status_code == 403
    finally:
        server.close()


@pytest.mark.asyncio
async def test_origins_come_from_env(monkeypatch):
    server, uri = await _serve(monkeypatch, env="http://localhost:3000/, http://other:1")
    try:
        async with websockets.connect(uri, origin="http://localhost:3000"):
            pass
        with pytest.raises(InvalidStatus):
            await websockets.connect(uri, origin="http://localhost:5175")
    finally:
        server.close()
