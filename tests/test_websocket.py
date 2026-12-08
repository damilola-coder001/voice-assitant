from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from app.main import app
from app.security.dependencies import get_fallback_guest_user
from app.websockets import voice_stream

def test_websocket_auth_required():
    client = TestClient(app, raise_server_exceptions=False)
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/voice"):
            pass

def test_websocket_valid_connection_and_ping(user_token: str):
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/voice?token={user_token}") as ws:
            # First message should be ready packet
            ready_data = ws.receive_json()
            assert ready_data["type"] == "ready"

            # Send ping
            ws.send_json({"type": "ping"})
            pong_data = ws.receive_json()
            assert pong_data["type"] == "pong"

def test_websocket_interrupt_handling(user_token: str):
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/voice?token={user_token}") as ws:
            ready_data = ws.receive_json()
            assert ready_data["type"] == "ready"

            # Send interrupt
            ws.send_json({"type": "interrupt"})
            resp = ws.receive_json()
            assert resp["type"] == "interrupted"

def test_fallback_guest_has_usable_voice_settings():
    """Every preference must be set: a None here crashed TTS and left the UI waiting."""
    pref = get_fallback_guest_user().voice_preference
    unset = [
        c.name for c in pref.__table__.columns
        if c.default is not None and c.name != "updated_at" and c.name != "created_at"
        and getattr(pref, c.name) is None
    ]
    assert unset == []

@pytest.mark.asyncio
async def test_crashed_turn_reports_error_to_client(monkeypatch):
    async def boom(**kwargs):
        raise TypeError("boom")

    monkeypatch.setattr(voice_stream, "handle_voice_turn", boom)
    websocket = AsyncMock()
    await voice_stream.run_voice_turn(websocket)
    assert websocket.send_json.await_args.args[0]["type"] == "error"
