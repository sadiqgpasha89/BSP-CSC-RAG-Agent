"""Issue #3: outside development no customer data is reachable without a valid, subscriber-bound signed login token."""

import time

import pytest

from src.api.ratelimit import limiter
from src.core.config import settings
from src.core.security import SecurityService, security_service
from src.data_engineering.synthetic_data_generator import data_generator

A, B = "SUB-882194", "SUB-773019"


def _msisdn(sub):
    return data_generator.get_subscriber(sub)["msisdn"]


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "admin_api_key", "operator-secret-key")
    limiter.reset()
    yield
    limiter.reset()


def _token(sub, level="basic_pin", at=None):
    if at is None:
        return security_service.generate_session_token(sub, _msisdn(sub), level)
    payload = f"{sub}:{_msisdn(sub)}:{level}:{int(at)}"
    return f"{payload}:{security_service._sign(payload)}"


def _chat(client, sub, token=None, header=None, session="s-auth-1"):
    body = {"subscriber_id": sub, "session_id": session, "message": "What is my current balance?"}
    if token:
        body["session_token"] = token
    return client.post("/api/v1/chat/message", json=body, headers={"Authorization": f"Bearer {header}"} if header else {})


def test_default_assurance_is_unauthenticated_outside_development(prod):
    assert settings.default_auth_level == "unauthenticated"
    ctx = security_service.resolve_auth_context(A, _msisdn(A), None)
    assert ctx.auth_level == "unauthenticated" and ctx.granted_scopes == []


def test_request_without_token_is_401_and_reveals_nothing(test_client, prod):
    res = _chat(test_client, A)
    assert res.status_code == 401
    assert "balance" not in res.text.lower() and A not in res.text
    # the same answer for a subscriber that does not exist: no enumeration
    assert _chat(test_client, "SUB-000000").status_code == 401


@pytest.mark.parametrize("kind", ["garbage", "bad_signature", "expired", "future"])
def test_invalid_tokens_are_rejected(test_client, prod, kind):
    good = _token(A)
    tokens = {
        "garbage": "not-a-token",
        "bad_signature": good[:-4] + ("0000" if not good.endswith("0000") else "1111"),
        "expired": _token(A, at=time.time() - 3 * 3600),
        "future": _token(A, at=time.time() + 3600),
    }
    assert _chat(test_client, A, tokens[kind]).status_code == 401


def test_token_for_another_subscriber_is_403(test_client, prod):
    assert _chat(test_client, A, _token(B)).status_code == 403
    assert _chat(test_client, A, header=_token(B)).status_code == 403


def test_valid_token_is_accepted_in_body_or_bearer_header_and_grants_only_pin_scopes(test_client, prod):
    assert _chat(test_client, A, _token(A)).status_code == 200
    ok = _chat(test_client, A, header=_token(A), session="s-auth-2")
    assert ok.status_code == 200 and ok.json()["subscriber_id"] == A
    ctx = security_service.resolve_auth_context(A, _msisdn(A), _token(A))
    assert ctx.auth_level == "basic_pin" and "cpni:modify:credential_sim" not in ctx.granted_scopes


def test_confirm_cancel_csat_and_polling_require_the_token(test_client, prod):
    body = {"subscriber_id": A, "session_id": "s-auth-3"}
    for path in ("/api/v1/chat/confirm", "/api/v1/chat/cancel"):
        assert test_client.post(path, json=body).status_code == 401
        assert test_client.post(path, json={**body, "session_token": _token(B)}).status_code == 403
    assert test_client.post("/api/v1/chat/csat", json={**body, "rating": 5}).status_code == 401
    assert test_client.get("/api/v1/chat/s-auth-3/messages", params={"subscriber_id": A}).status_code == 401
    assert test_client.get("/api/v1/chat/s-auth-3/messages", params={"subscriber_id": A, "session_token": _token(B)}).status_code == 403


def test_voice_and_contact_centre_need_operator_key_and_customer_token(test_client, prod):
    voice = {"subscriber_id": A, "transcript": "what is my balance", "call_id": "call-1"}
    cc = {"subscriber_id": A, "customer_text": "what is my balance", "interaction_id": "cc-1"}
    op = {"X-API-Key": "operator-secret-key"}
    for path, body in (("/api/v1/channels/voice", voice), ("/api/v1/channels/contact-centre", cc)):
        assert test_client.post(path, json=body).status_code == 401                       # no operator credential
        assert test_client.post(path, json=body, headers=op).status_code == 401           # operator but no customer token
        assert test_client.post(path, json={**body, "session_token": _token(B)}, headers=op).status_code == 403
        assert test_client.post(path, json={**body, "session_token": _token(A)}, headers=op).status_code == 200


def test_unauthenticated_session_cannot_read_account_data_through_the_pipeline(prod):
    """Defence in depth: even if a request reached the supervisor with no token, the tool gateway holds no scopes."""
    from src.agents.supervisor import supervisor_agent
    res = supervisor_agent.process_turn("What is my current balance and last bill amount?", A, session_id="s-auth-pipe")
    assert res.subscriber_id == A
    assert "sign in" in res.final_response.lower() or "verify" in res.final_response.lower()


def test_login_is_rate_limited_per_client(test_client, prod, monkeypatch):
    monkeypatch.setattr(settings, "login_rate_per_min", 3)
    codes = [test_client.post("/api/v1/auth/login", json={"identifier": f"SUB-{i:06d}", "pin": "000000"}).status_code for i in range(5)]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]
    assert test_client.post("/api/v1/auth/login", json={"identifier": A, "pin": "0000"}).headers.get("Retry-After")


def test_chat_is_rate_limited_per_client(test_client, prod, monkeypatch):
    monkeypatch.setattr(settings, "chat_rate_per_min", 2)
    codes = [_chat(test_client, A, _token(A), session=f"s-rl-{i}").status_code for i in range(4)]
    assert codes == [200, 200, 429, 429]


def test_login_token_round_trip_only_yields_basic_pin():
    svc = SecurityService("x" * 40)
    tok = svc.generate_session_token(A, _msisdn(A), "basic_pin")
    assert svc.verify_session_token(tok)[2] == "basic_pin"
