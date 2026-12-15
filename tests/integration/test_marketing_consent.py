"""Issue #6: promotional retention offers need an explicit, current marketing opt-in at proposal AND at confirmation."""

import pytest

from src.agents.supervisor import supervisor_agent
from src.core.confirmations import ActionStatus, pending_actions
from src.core.consent import consent_service
from src.core.policy import policy_engine
from src.tools.gateway import ToolContext, ToolStatus, tool_gateway

SUB = "SUB-882194"
CHURN = "I'm fed up, I want to cancel my plan and switch to another operator"


def _say(text, session="mkt-1", sub=SUB):
    return supervisor_agent.process_turn(text, sub, session_id=session)


def _ctx(session="mkt-1", step_up=False, agent="RetentionAgent"):
    from src.core.security import security_service
    return ToolContext(subscriber_id=SUB, session_id=session, trace_id="t-mkt", agent=agent,
                       auth_context=security_service.issue_default_auth_context(SUB, "+1-415-555-0199", "authenticated_mfa"), step_up_verified=step_up)


def _offer_ids():
    from src.tools.catalog_adapter import catalog_adapter
    return [o["offer_id"] for o in catalog_adapter.list_offers(SUB)["offers"]]


def test_absent_or_default_false_consent_gets_no_offer_and_cannot_apply_one():
    assert consent_service.has_consent(SUB, "marketing") is False          # shipped default is false
    res = _say(CHURN)
    assert "you qualify for" not in res.final_response.lower() and res.pending_action is None
    assert "I agree" in res.final_response                                  # the customer is asked, not marketed to
    if _offer_ids():
        direct = tool_gateway.invoke(_ctx(), "offer.apply", {"offer_id": _offer_ids()[0]})
        assert direct.status == ToolStatus.CONSENT_REQUIRED and direct.pending_action_id is None
        assert tool_gateway.invoke(_ctx(), "catalog.list_offers").status == ToolStatus.CONSENT_REQUIRED


def test_a_pack_default_of_true_is_not_consent(monkeypatch):
    """Defaults and inferred preferences are never explicit marketing consent."""
    monkeypatch.setitem(policy_engine._pack["consent"]["defaults"], "marketing", True)
    consent_service.reset()
    assert consent_service.get_preferences(SUB).consents["marketing"].granted is True      # present as a default ...
    assert consent_service.has_consent(SUB, "marketing") is False                           # ... but not consent
    assert consent_service.can_contact(SUB, "sms", "marketing") is False
    assert _say(CHURN).pending_action is None


def test_opt_in_in_conversation_then_offer_is_shown_and_needs_confirmation():
    _say(CHURN)
    res = _say("I agree")
    assert consent_service.has_consent(SUB, "marketing") and not consent_service.has_consent(SUB, "case_processing")
    rec = consent_service.get_preferences(SUB).consents["marketing"]
    assert rec.source == "customer" and rec.evidence                        # who/when/where is on record
    assert "you qualify for" in res.final_response.lower()
    # applying still needs the customer's explicit confirmation
    prop = tool_gateway.invoke(_ctx("mkt-1"), "offer.apply", {"offer_id": _offer_ids()[0]})
    assert prop.status in (ToolStatus.CONFIRMATION_REQUIRED, ToolStatus.APPROVAL_REQUIRED)


def test_withdrawal_between_proposal_and_confirmation_blocks_execution():
    consent_service.record_consent(SUB, "marketing", True, correlation_id="c1")
    prop = tool_gateway.invoke(_ctx(), "offer.apply", {"offer_id": _offer_ids()[0]})
    assert prop.status == ToolStatus.CONFIRMATION_REQUIRED
    consent_service.record_consent(SUB, "marketing", False, correlation_id="c2")        # opt-out race
    res = tool_gateway.confirm(_ctx(), prop.pending_action_id)
    assert res.status == ToolStatus.CONSENT_REQUIRED and res.error_code == "CONSENT_WITHDRAWN"
    assert pending_actions.get(prop.pending_action_id).status == ActionStatus.REJECTED


def test_withdrawal_through_preferences_cancels_pending_promotions():
    consent_service.record_consent(SUB, "marketing", True, correlation_id="c1")
    prop = tool_gateway.invoke(_ctx(), "offer.apply", {"offer_id": _offer_ids()[0]})
    assert pending_actions.get(prop.pending_action_id).status == ActionStatus.PENDING_CONFIRMATION
    out = tool_gateway.invoke(_ctx(agent="CustomerCareAgent"), "preferences.update", {"purpose": "marketing", "granted": False})
    assert out.status in (ToolStatus.CONFIRMATION_REQUIRED, ToolStatus.OK)
    if out.status == ToolStatus.CONFIRMATION_REQUIRED:
        tool_gateway.confirm(_ctx(agent="CustomerCareAgent"), out.pending_action_id)
    assert pending_actions.get(prop.pending_action_id).status == ActionStatus.REJECTED


def test_withdrawal_after_customer_confirmation_blocks_human_approval_path():
    consent_service.record_consent(SUB, "marketing", True, correlation_id="c1")
    prop = tool_gateway.invoke(_ctx(), "offer.apply", {"offer_id": _offer_ids()[0]})
    act = pending_actions.get(prop.pending_action_id)
    act.status = ActionStatus.AWAITING_APPROVAL                                          # as if the customer had confirmed an over-limit offer
    consent_service.record_consent(SUB, "marketing", False, correlation_id="c2")
    res = tool_gateway.approve(prop.pending_action_id, "operator-1")
    assert res.status == ToolStatus.DENIED and act.status == ActionStatus.REJECTED


def test_transactional_and_service_flows_do_not_need_marketing_consent():
    assert consent_service.can_contact(SUB, "sms", "otp") and consent_service.can_contact(SUB, "sms", "transaction_receipt")
    assert consent_service.can_contact(SUB, "sms", "case_update")
    assert consent_service.can_contact(SUB, "sms", "marketing") is False
    # a customer-requested plan comparison is catalogue information, not a promotion
    assert tool_gateway.invoke(_ctx(), "catalog.list_plans").status == ToolStatus.OK


@pytest.mark.parametrize("channel", ["sms", "email", "whatsapp", "push"])
def test_marketing_contact_is_blocked_on_every_channel_without_opt_in_and_allowed_after(channel):
    consent_service.set_channel(SUB, channel, True, correlation_id="c0")
    assert consent_service.can_contact(SUB, channel, "marketing") is False
    consent_service.record_consent(SUB, "marketing", True, correlation_id="c1", channel=channel)
    assert consent_service.can_contact(SUB, channel, "marketing") is True
    consent_service.record_consent(SUB, "marketing", False, correlation_id="c2", channel=channel)
    assert consent_service.can_contact(SUB, channel, "marketing") is False


def test_proactive_notices_keep_their_own_purpose():
    assert consent_service.has_consent(SUB, "proactive_service_notices") is True        # service notices default on, independent of marketing
    consent_service.record_consent(SUB, "marketing", False, correlation_id="c1")
    assert consent_service.has_consent(SUB, "proactive_service_notices") is True
