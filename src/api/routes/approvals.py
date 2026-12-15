"""Operator approval queue for human-approval actions (SIM/eSIM/port, over-limit offers). Never reachable by an agent.

The approver is the authenticated principal (role ``supervisor``); the request body carries no operator name. High-risk actions also need a
second pair of eyes: the person who handled the customer's conversation may not approve that customer's action.
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.deps import require_permission
from src.core.audit import audit_log
from src.core.confirmations import pending_actions
from src.core.operators import P_APPROVAL_DECIDE, P_APPROVAL_READ, Principal
from src.hitl.warm_handoff import warm_handoff_manager
from src.tools.gateway import ToolStatus, tool_gateway

router = APIRouter(prefix="/approvals", tags=["Human Approvals"])
SOD_RISKS = {"high", "critical"}


class DecisionRequest(BaseModel):
    note: Optional[str] = Field(default=None, max_length=500)


@router.get("", dependencies=[Depends(require_permission(P_APPROVAL_READ))])
def list_awaiting():
    return [{"action_id": a.action_id, "tool": a.tool, "summary": a.summary, "risk": a.risk, "subscriber_id": a.subscriber_id, "created_at": a.created_at,
             "confirmed_at": a.confirmed_at} for a in pending_actions.awaiting_approval()]


def _decide(action_id: str, req: DecisionRequest, approve: bool, principal: Principal):
    act = pending_actions.get(action_id)
    if act is not None and approve and act.risk in SOD_RISKS and principal.principal_id in warm_handoff_manager.handlers_for_session(act.session_id):
        audit_log.append("CONFIRMATION", act.correlation_id or action_id, "approval", "BLOCKED_SELF_APPROVAL", session_id=act.session_id,
                         subscriber_id=act.subscriber_id, actor=principal.principal_id, details={"action_id": action_id, "principal": principal.audit_details()})
        raise HTTPException(status_code=403, detail="Separation of duties: you handled this customer's conversation, so another approver must decide")
    res = tool_gateway.approve(action_id, principal.principal_id, approve=approve, note=req.note or "", principal=principal.audit_details())
    if res.status == ToolStatus.NOT_FOUND:
        raise HTTPException(status_code=404, detail="No such request awaiting approval")
    return {"status": res.status.value, "message": res.message, "data": res.data, "error_code": res.error_code}


@router.post("/{action_id}/approve")
def approve(action_id: str, req: DecisionRequest, principal: Principal = Depends(require_permission(P_APPROVAL_DECIDE))):
    return _decide(action_id, req, True, principal)


@router.post("/{action_id}/reject")
def reject(action_id: str, req: DecisionRequest, principal: Principal = Depends(require_permission(P_APPROVAL_DECIDE))):
    return _decide(action_id, req, False, principal)
