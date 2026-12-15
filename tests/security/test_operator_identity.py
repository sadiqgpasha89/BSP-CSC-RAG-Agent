"""Issue #4: named operators, roles, separation of duties and trusted audit attribution (no client-supplied operator/actor)."""

import time

import pytest

from src.api.ratelimit import limiter
from src.core.audit import audit_log
from src.core.config import settings
from src.core.confirmations import pending_actions
from src.core.operators import ROLE_PERMISSIONS, ROLES, issue_operator_token, operator_directory

SUB = "SUB-773019"


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "admin_api_key", "break-glass-shared-secret")
    operator_directory.reset()
    limiter.reset()
    yield
    operator_directory.reset()


def hdr(principal, role, **kw):
    return {"Authorization": f"Bearer {issue_operator_token(principal, role, **kw)}"}


@pytest.fixture
def awaiting_esim(prod):
    from src.agents.supervisor import supervisor_agent
    from src.core.security import security_service
    from src.tools.notification_adapter import notification_adapter
    sess = "op-esim-1"
    tok = security_service.generate_session_token(SUB, "+1-415-555-0466", "authenticated_mfa")
    for text in ("I need an eSIM profile QR code for my new phone.", "My EID is EID-12345678901234"):
        supervisor_agent.process_turn(text, SUB, session_id=sess, session_token=tok)
    supervisor_agent.process_turn(notification_adapter.outbox(SUB)[-1]["sandbox_visible"]["otp"], SUB, session_id=sess, session_token=tok)
    supervisor_agent.process_turn("yes", SUB, session_id=sess, session_token=tok)
    acts = [a for a in pending_actions.awaiting_approval() if a.session_id == sess]
    assert len(acts) == 1
    return acts[0]


def test_every_role_has_a_distinct_permission_set_and_only_supervisors_decide_approvals():
    assert [r for r in ROLES if "approval:decide" in ROLE_PERMISSIONS[r]] == ["supervisor"]
    assert [r for r in ROLES if "policy:write" in ROLE_PERMISSIONS[r]] == ["policy_admin"]
    assert "approval:decide" not in ROLE_PERMISSIONS["break_glass"] and "policy:write" not in ROLE_PERMISSIONS["break_glass"]
    for role in ("auditor",):
        assert not any(p.endswith((":work", ":decide", ":write", ":operate", ":manage", ":resolve")) for p in ROLE_PERMISSIONS[role])


@pytest.mark.parametrize("role,status", [("care_agent", 403), ("policy_admin", 403), ("auditor", 403), ("platform_admin", 403), ("supervisor", 200)])
def test_only_a_supervisor_can_approve(test_client, awaiting_esim, role, status):
    res = test_client.post(f"/api/v1/approvals/{awaiting_esim.action_id}/approve", json={}, headers=hdr(f"{role}-1", role))
    assert res.status_code == status
    assert (pending_actions.get(awaiting_esim.action_id).status.value == "EXECUTED") == (status == 200)


@pytest.mark.parametrize("role,status", [("supervisor", 403), ("care_agent", 403), ("auditor", 403), ("platform_admin", 403), ("policy_admin", 200)])
def test_only_a_policy_admin_can_edit_policy(test_client, prod, role, status):
    res = test_client.patch("/api/v1/admin/policy/actions/ticket.create", json={"patch": {"max_attempts_per_hour": 7}}, headers=hdr(f"{role}-1", role))
    assert res.status_code == status


def test_auditor_reads_but_cannot_execute(test_client, prod):
    h = hdr("aud-1", "auditor")
    assert test_client.get("/api/v1/admin/audit", headers=h).status_code == 200
    assert test_client.get("/api/v1/admin/audit/verify", headers=h).status_code == 200
    assert test_client.get("/api/v1/approvals", headers=h).status_code == 200
    for method, path, body in [("post", "/api/v1/network/core-reset", {"msisdn": "+1-415-555-0199"}), ("post", "/api/v1/mlops/self-heal", None),
                               ("post", "/api/v1/hitl/claim", {"escalation_id": "ESC-1"}), ("post", "/api/v1/admin/outage/restore", {"alarm_id": "A-1"}),
                               ("post", "/api/v1/admin/operators/x/revoke", {})]:
        assert getattr(test_client, method)(path, headers=h, **({"json": body} if body is not None else {})).status_code == 403


def test_care_agent_cannot_read_audit_or_policy_or_approvals(test_client, prod):
    h = hdr("agent-1", "care_agent")
    for path in ("/api/v1/admin/audit", "/api/v1/admin/policy", "/api/v1/approvals", "/api/v1/admin/kpis", "/api/v1/chat/subscribers"):
        assert test_client.get(path, headers=h).status_code == 403
    assert test_client.get("/api/v1/hitl/queue", headers=h).status_code == 200


def test_body_cannot_spoof_the_operator_or_actor(test_client, awaiting_esim):
    res = test_client.post(f"/api/v1/approvals/{awaiting_esim.action_id}/approve", json={"operator": "ceo@example.com", "note": "ok"},
                           headers=hdr("sup-real", "supervisor"))
    assert res.status_code == 200
    assert pending_actions.get(awaiting_esim.action_id).approved_by == "sup-real"
    recs = [r for r in audit_log.query(limit=500) if r.details.get("action_id") == awaiting_esim.action_id and r.details.get("principal")]
    assert recs and all(r.details["principal"]["principal_id"] == "sup-real" and r.details["principal"]["role"] == "supervisor" for r in recs)
    assert "ceo@example.com" not in str([r.model_dump() for r in audit_log.query(limit=500)])

    res = test_client.patch("/api/v1/admin/policy/actions/ticket.create", json={"actor": "someone-else", "patch": {"max_attempts_per_hour": 9}},
                            headers=hdr("pol-real", "policy_admin"))
    assert res.status_code == 200
    rec = next(r for r in audit_log.query(event_type="POLICY_CHANGE", limit=50) if r.action == "update:ticket.create")
    assert rec.actor == "pol-real" and rec.details["principal"]["role"] == "policy_admin"


def test_hitl_claim_uses_the_principal_not_a_body_operator(test_client, prod):
    from src.agents.state import AgenticSessionState
    from src.hitl.warm_handoff import warm_handoff_manager
    state = AgenticSessionState(session_id="s-h", trace_id="t", subscriber_id=SUB, sanitized_utterance="hello")
    esc = warm_handoff_manager.create_manifest(state, "test").escalation_id
    assert test_client.post("/api/v1/hitl/claim", json={"escalation_id": esc, "operator": "forged"}, headers=hdr("agent-7", "care_agent")).status_code == 200
    assert warm_handoff_manager.queue[-1].claimed_by == "agent-7"
    # another operator cannot speak into someone else's claim
    assert test_client.post("/api/v1/hitl/reply", json={"escalation_id": esc, "text": "hi"}, headers=hdr("agent-8", "care_agent")).status_code == 409
    assert test_client.post("/api/v1/hitl/reply", json={"escalation_id": esc, "text": "hi"}, headers=hdr("agent-7", "care_agent")).status_code == 200


def test_revoking_one_operator_blocks_only_that_operator(test_client, prod):
    alice, bob, boss = hdr("alice", "supervisor"), hdr("bob", "supervisor"), hdr("root-1", "platform_admin")
    assert test_client.get("/api/v1/approvals", headers=alice).status_code == 200
    assert test_client.post("/api/v1/admin/operators/alice/revoke", json={"reason": "left the company"}, headers=boss).status_code == 200
    assert test_client.get("/api/v1/approvals", headers=alice).status_code == 401           # same token, now refused
    assert test_client.get("/api/v1/approvals", headers=bob).status_code == 200              # nobody else rotated anything
    assert hdr("alice", "supervisor") and test_client.get("/api/v1/approvals", headers=hdr("alice", "supervisor")).status_code == 401   # a fresh token too
    rec = next(r for r in audit_log.query(event_type="OPERATOR_ADMIN", limit=20) if r.action == "operator:revoke")
    assert rec.actor == "root-1" and rec.details["target"] == "alice"
    assert test_client.post("/api/v1/admin/operators/alice/reinstate", headers=boss).status_code == 200
    assert test_client.get("/api/v1/approvals", headers=alice).status_code == 200


@pytest.mark.parametrize("kind", ["tampered", "expired", "future", "unknown_role", "garbage", "customer_token"])
def test_invalid_operator_tokens_are_rejected(test_client, prod, kind):
    from src.core.security import security_service
    good = issue_operator_token("x-1", "supervisor")
    tokens = {
        "tampered": good[:-3] + ("aaa" if not good.endswith("aaa") else "bbb"),
        "expired": issue_operator_token("x-1", "supervisor", now=time.time() - 9 * 3600, ttl_sec=3600),
        "future": issue_operator_token("x-1", "supervisor", now=time.time() + 3600),
        "unknown_role": good.replace(good.split(".")[1], good.split(".")[1][:-2] + "AA"),
        "garbage": "not.a.token",
        "customer_token": security_service.generate_session_token(SUB, "+1-415-555-0466", "authenticated_mfa"),
    }
    assert test_client.get("/api/v1/approvals", headers={"Authorization": f"Bearer {tokens[kind]}"}).status_code == 401


def test_token_issue_validates_role_and_caps_lifetime():
    with pytest.raises(ValueError):
        issue_operator_token("x", "root")
    with pytest.raises(ValueError):
        issue_operator_token("bad name!", "supervisor")
    from src.core.operators import LocalTokenVerifier
    p = LocalTokenVerifier().verify(issue_operator_token("long-1", "auditor", ttl_sec=10 ** 9))
    assert p and p.role == "auditor"
    import base64, json
    body = json.loads(base64.urlsafe_b64decode(issue_operator_token("long-1", "auditor", ttl_sec=10 ** 9).split(".")[1] + "=="))
    assert body["exp"] - body["iat"] <= 12 * 3600


def test_break_glass_is_narrow_audited_expiring_and_can_be_disabled(test_client, prod, monkeypatch):
    bg = {"X-API-Key": "break-glass-shared-secret"}
    assert test_client.get("/api/v1/hitl/queue", headers=bg).status_code == 200
    assert any(r.action.endswith("/hitl/queue") and r.outcome == "BREAK_GLASS_USED" for r in audit_log.query(event_type="OPERATOR_ACCESS", limit=50))
    assert test_client.patch("/api/v1/admin/policy/actions/ticket.create", json={"patch": {}}, headers=bg).status_code == 403
    assert test_client.post("/api/v1/approvals/x/approve", json={}, headers=bg).status_code == 403
    monkeypatch.setattr(settings, "break_glass_expires_at", time.time() - 1)
    assert test_client.get("/api/v1/hitl/queue", headers=bg).status_code == 401
    monkeypatch.setattr(settings, "break_glass_expires_at", None)
    monkeypatch.setattr(settings, "break_glass_enabled", False)
    assert test_client.get("/api/v1/hitl/queue", headers=bg).status_code == 401
    assert test_client.get("/api/v1/hitl/queue", headers=hdr("agent-1", "care_agent")).status_code == 200      # named operators unaffected


def test_missing_or_wrong_credentials_are_401(test_client, prod):
    assert test_client.get("/api/v1/approvals").status_code == 401
    assert test_client.get("/api/v1/approvals", headers={"X-API-Key": "wrong"}).status_code == 401
    assert test_client.get("/api/v1/approvals", headers={"Authorization": "Bearer "}).status_code == 401


def test_the_approver_who_handled_the_customer_cannot_approve_their_high_risk_action(test_client, awaiting_esim):
    """Four eyes: a supervisor who took over this customer's conversation may not approve their SIM/eSIM/port request."""
    from src.agents.state import AgenticSessionState
    from src.hitl.warm_handoff import warm_handoff_manager
    state = AgenticSessionState(session_id=awaiting_esim.session_id, trace_id="t", subscriber_id=SUB, sanitized_utterance="help")
    esc = warm_handoff_manager.create_manifest(state, "needs a person").escalation_id
    assert test_client.post("/api/v1/hitl/claim", json={"escalation_id": esc}, headers=hdr("sup-a", "supervisor")).status_code == 200
    blocked = test_client.post(f"/api/v1/approvals/{awaiting_esim.action_id}/approve", json={}, headers=hdr("sup-a", "supervisor"))
    assert blocked.status_code == 403 and "Separation of duties" in blocked.json()["detail"]
    assert pending_actions.get(awaiting_esim.action_id).status.value == "AWAITING_APPROVAL"
    assert any(r.outcome == "BLOCKED_SELF_APPROVAL" and r.actor == "sup-a" for r in audit_log.query(limit=500))
    assert test_client.post(f"/api/v1/approvals/{awaiting_esim.action_id}/approve", json={}, headers=hdr("sup-b", "supervisor")).status_code == 200


def test_rejecting_is_also_a_supervisor_decision_and_recorded(test_client, awaiting_esim):
    assert test_client.post(f"/api/v1/approvals/{awaiting_esim.action_id}/reject", json={"note": "fraud suspected"}, headers=hdr("care-1", "care_agent")).status_code == 403
    assert test_client.post(f"/api/v1/approvals/{awaiting_esim.action_id}/reject", json={"note": "fraud suspected"}, headers=hdr("sup-r", "supervisor")).status_code == 200
    rec = next(r for r in audit_log.query(limit=500) if r.outcome == "REJECTED_BY_OPERATOR")
    assert rec.details["principal"]["principal_id"] == "sup-r" and rec.details["note"] == "fraud suspected"


def test_development_console_stays_open_without_credentials(test_client):
    assert settings.is_development and not settings.admin_api_key
    assert test_client.get("/api/v1/approvals").status_code == 200
    assert test_client.get("/api/v1/hitl/queue").status_code == 200


def test_policy_changes_still_cannot_relax_guard_rails_for_a_policy_admin(test_client, prod):
    res = test_client.patch("/api/v1/admin/policy/actions/billing.credit", json={"patch": {"autonomous_limit": 500}}, headers=hdr("pol-1", "policy_admin"))
    assert res.status_code == 403 and "guard rail" in res.json()["detail"].lower()
