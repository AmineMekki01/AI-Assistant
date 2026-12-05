import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.core import websocket_bridge as bridge_module


@pytest.mark.asyncio
async def test_other_websites_cannot_call_the_api(monkeypatch, tmp_path):
    monkeypatch.delenv("JARVIS_UI_ORIGINS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # settings and speaker profile live under ~/.jarvis
    evil = {"Origin": "https://evil.example"}
    ui = {"Origin": "http://localhost:5175"}

    async with TestClient(TestServer(bridge_module.build_http_app())) as client:
        for method, path in (
            ("POST", "/api/settings/save"),
            ("GET", "/api/settings/load"),
            ("DELETE", "/api/speaker/profile"),
            ("GET", "/api/google/auth_state"),
        ):
            refused = await client.request(method, path, headers=evil, json={"x": 1} if method == "POST" else None)
            assert refused.status == 403, path
        assert not (tmp_path / ".jarvis" / "settings.json").exists()  # the write never ran

        saved = await client.post("/api/settings/save", headers=ui, json={"personal": {"name": "A"}})
        assert saved.status == 200
        assert saved.headers["Access-Control-Allow-Origin"] == "http://localhost:5175"

        no_origin = await client.get("/api/health")  # curl, OAuth redirect
        assert no_origin.status == 200
