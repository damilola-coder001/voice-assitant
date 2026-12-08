"""Guests use the app without signing in, but only their own data and a limited share of credits."""
import jwt
import pytest
from sqlalchemy import select
from starlette.requests import Request
from starlette.testclient import TestClient

from app.api import speech
from app.config import PUBLIC_JWT_SECRETS, Settings, settings
from app.main import app, seed_initial_owner
from app.models.usage import ElevenLabsUsageLog
from app.models.user import RoleEnum, User
from app.security import dependencies
from app.security.rate_limiter import client_ip
from app.security.tokens import create_access_token
from app.services.usage_tracker import usage_tracker


async def guest(client):
    res = await client.post("/api/auth/guest")
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


async def guest_user(client, db):
    me = await client.get("/api/auth/me", headers=await guest(client))
    return (await db.execute(select(User).where(User.id == me.json()["id"]))).scalar_one()


ADMIN_ROUTES = [
    "/api/admin/stats", "/api/admin/users", "/api/admin/audit-logs", "/api/admin/health", "/api/owner/system-config",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ADMIN_ROUTES)
async def test_admin_routes_closed_to_public_and_guests(client, path):
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers=await guest(client))).status_code == 403


@pytest.mark.asyncio
async def test_guests_cannot_see_each_other(client):
    a, b = await guest(client), await guest(client)
    created = await client.post("/api/conversations", json={"title": "private"}, headers=a)
    assert created.status_code == 201
    sid = created.json()["id"]
    assert len((await client.get("/api/conversations", headers=a)).json()) == 1
    assert (await client.get("/api/conversations", headers=b)).json() == []
    assert (await client.get(f"/api/conversations/{sid}", headers=b)).status_code == 404


@pytest.mark.asyncio
async def test_token_id_alone_does_not_open_an_account(client, test_owner):
    token = create_access_token(test_owner.id, "someone.else@example.com", "owner")
    res = await client.get("/api/admin/stats", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_public_jwt_secret_cannot_forge_tokens(client, test_owner):
    for secret in PUBLIC_JWT_SECRETS:
        assert Settings(JWT_SECRET_KEY=secret).JWT_SECRET_KEY not in PUBLIC_JWT_SECRETS
        forged = jwt.encode(
            {"sub": str(test_owner.id), "email": test_owner.email, "role": "owner", "type": "access",
             "token_version": 1, "exp": 9999999999}, secret, algorithm="HS256")
        res = await client.get("/api/admin/stats", headers={"Authorization": f"Bearer {forged}"})
        assert res.status_code == 401


@pytest.mark.asyncio
async def test_guest_domain_cannot_be_registered(client):
    res = await client.post("/api/auth/register", json={
        "email": "x@guest.nore.ai", "password": "LongPassword123!", "full_name": "X"})
    assert res.status_code == 400


@pytest.mark.asyncio
async def test_registering_owner_email_does_not_grant_ownership(client, db_session, monkeypatch):
    res = await client.post("/api/auth/register", json={
        "email": "boss@example.com", "password": "LongPassword123!", "full_name": "X"})
    assert res.status_code == 201
    monkeypatch.setattr(settings, "OWNER_INITIAL_EMAIL", "boss@example.com")
    monkeypatch.setattr(settings, "OWNER_INITIAL_PASSWORD", "AnotherLongPassword1!")
    await seed_initial_owner()
    assert (await db_session.execute(select(User).where(User.role == RoleEnum.OWNER))).first() is None


@pytest.mark.asyncio
async def test_guest_quota_counts_at_start_and_failures_are_returned(client, db_session):
    user = await guest_user(client, db_session)
    quota = settings.GUEST_DAILY_CHARACTER_QUOTA
    assert user.daily_character_quota == quota
    first = await usage_tracker.reserve(db_session, user, "ip1", "tts", quota - 1)
    assert first
    assert not await usage_tracker.reserve(db_session, user, "ip1", "tts", 2)
    await usage_tracker.finish(db_session, first, 5, 500)
    assert await usage_tracker.reserve(db_session, user, "ip1", "tts", 2)


@pytest.mark.asyncio
async def test_new_guest_sessions_do_not_reset_network_or_global_limit(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "IP_DAILY_CHARACTER_LIMIT", 100)
    monkeypatch.setattr(settings, "PUBLIC_DAILY_CHARACTER_LIMIT", 250)
    a, b = await guest_user(client, db_session), await guest_user(client, db_session)
    assert await usage_tracker.reserve(db_session, a, "ip1", "tts", 100)
    assert not await usage_tracker.reserve(db_session, b, "ip1", "tts", 1)
    assert await usage_tracker.reserve(db_session, b, "ip2", "tts", 100)
    assert not await usage_tracker.reserve(db_session, b, "ip3", "tts", 60)  # everyone together


@pytest.mark.asyncio
async def test_http_turn_is_charged_then_uses_free_voice(client, db_session, monkeypatch):
    async def fake_tts(**kwargs):
        yield b"\x00\x00"

    class Reply:
        sources = fact_check = briefing = None
        spoken_response = "word " * 20

    async def fake_query(**kwargs):
        return Reply()

    monkeypatch.setattr(settings, "ELEVENLABS_API_KEY", "test")
    monkeypatch.setattr(settings, "IP_DAILY_CHARACTER_LIMIT", 150)
    monkeypatch.setattr(speech.elevenlabs_service, "stream_text_to_speech", fake_tts)
    monkeypatch.setattr(speech.tech_orchestrator, "process_query", fake_query)
    headers = await guest(client)
    first = (await client.post("/api/speech/turn", json={"text": "hi"}, headers=headers)).json()
    assert first["audio_base64"]
    second = (await client.post("/api/speech/turn", json={"text": "hi"}, headers=headers)).json()
    assert second["audio_base64"] is None
    assert (second["fallback"], second["fallback_reason"]) == ("browser_speech", "daily_limit")
    assert second["text_response"]
    logs = (await db_session.execute(select(ElevenLabsUsageLog))).scalars().all()
    assert [entry.character_count for entry in logs] == [first["characters"]]


@pytest.mark.asyncio
async def test_turn_count_is_limited_per_network(client, monkeypatch):
    monkeypatch.setattr(settings, "IP_TURNS_PER_MINUTE", 1)
    body = {"text": "   "}  # refused after the limit check, before any provider call
    assert (await client.post("/api/speech/turn", json=body, headers=await guest(client))).status_code == 400
    assert (await client.post("/api/speech/turn", json=body, headers=await guest(client))).status_code == 429


def test_websocket_turns_are_limited_and_need_a_token(monkeypatch):
    monkeypatch.setattr(settings, "IP_TURNS_PER_MINUTE", -1)
    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/voice?token=guest_fallback_token"):
                pass
        token = client.post("/api/auth/guest").json()["access_token"]
        with client.websocket_connect(f"/ws/voice?token={token}") as ws:
            assert ws.receive_json()["user"]["email"].endswith("@guest.nore.ai")
            ws.send_json({"type": "message", "text": "hi"})
            assert "usage limit" in ws.receive_json()["error"]


@pytest.mark.asyncio
async def test_database_outage_never_resolves_to_a_real_account(client, owner_token, monkeypatch):
    async def down(*args):
        raise OSError("db down")

    headers = await guest(client)
    monkeypatch.setattr(dependencies, "load_token_user", down)
    owner = {"Authorization": f"Bearer {owner_token}"}
    assert (await client.get("/api/admin/stats", headers=owner)).status_code == 401
    assert (await client.get("/api/admin/stats", headers=headers)).status_code == 403
    assert dependencies.get_fallback_guest_user().id == 0


def test_forwarded_ip_is_only_trusted_on_vercel(monkeypatch):
    request = Request({"type": "http", "headers": [(b"x-real-ip", b"9.9.9.9")], "client": ("1.2.3.4", 1)})
    monkeypatch.delenv("VERCEL", raising=False)
    assert client_ip(request) == "1.2.3.4"
    monkeypatch.setenv("VERCEL", "1")
    assert client_ip(request) == "9.9.9.9"


@pytest.mark.asyncio
async def test_provider_errors_are_masked(client, monkeypatch):
    from app.services.elevenlabs import ElevenLabsError

    async def broken_tts(**kwargs):
        raise ElevenLabsError("ElevenLabs error (401): invalid key sk_live_SECRET123", status_code=401)

    monkeypatch.setattr(speech.elevenlabs_service, "text_to_speech_bytes", broken_tts)
    res = await client.post("/api/speech/tts?stream=false", json={"text": "hello"}, headers=await guest(client))
    assert res.status_code == 502  # a provider 401 must not look like "you are logged out"
    assert "SECRET123" not in res.text and "ElevenLabs" not in res.text
