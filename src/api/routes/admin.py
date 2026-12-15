"""Operator administration: policy pack, audit trail, KPIs, proactive notices."""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.api.deps import require_permission
from src.core.audit import audit_log
from src.core.i18n import coverage
from src.core.operators import (P_AUDIT_READ, P_KPI_READ, P_MLOPS_OPERATE, P_OPERATORS_MANAGE, P_OUTAGE_NOTIFY, P_POLICY_READ, P_POLICY_WRITE, Principal,
                                operator_directory)
from src.core.policy import policy_engine
from src.core.proactive import outage_notifier
from src.metrics.kpi import kpi_service

router = APIRouter(prefix="/admin", tags=["Administration"])


# The acting person is the authenticated principal. Bodies carry no actor: a caller-supplied name is never recorded.
class PolicyPatch(BaseModel):
    patch: Dict[str, Any]


class PermissionPatch(BaseModel):
    actions: List[str]


@router.get("/policy", dependencies=[Depends(require_permission(P_POLICY_READ))])
def get_policy():
    return {"version": policy_engine.version, "policy": policy_engine.snapshot()}


@router.patch("/policy/actions/{action}")
def patch_action(action: str, body: PolicyPatch, principal: Principal = Depends(require_permission(P_POLICY_WRITE))):
    try:
        return policy_engine.update_action(action, body.patch, principal.principal_id, principal=principal.audit_details())
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown action")
    except PermissionError as exc:           # guard rails admins cannot relax
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.put("/policy/agents/{agent}")
def put_permissions(agent: str, body: PermissionPatch, principal: Principal = Depends(require_permission(P_POLICY_WRITE))):
    try:
        return {"agent": agent, "actions": policy_engine.set_agent_permissions(agent, body.actions, principal.principal_id, principal=principal.audit_details())}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/audit", dependencies=[Depends(require_permission(P_AUDIT_READ))])
def query_audit(correlation_id: Optional[str] = None, session_id: Optional[str] = None, subscriber_id: Optional[str] = None,
                event_type: Optional[str] = None, limit: int = Query(default=100, ge=1, le=500)):
    return [r.model_dump() for r in audit_log.query(correlation_id=correlation_id, session_id=session_id, subscriber_id=subscriber_id, event_type=event_type, limit=limit)]


@router.get("/audit/verify", dependencies=[Depends(require_permission(P_AUDIT_READ))])
def verify_audit():
    return audit_log.verify_chain()


@router.get("/kpis", dependencies=[Depends(require_permission(P_KPI_READ))])
def kpis():
    return kpi_service.compute()


@router.get("/i18n/coverage", dependencies=[Depends(require_permission(P_KPI_READ))])
def i18n_coverage():
    return coverage()


class RestoreRequest(BaseModel):
    alarm_id: str = Field(min_length=1, max_length=64)


@router.post("/outage/restore", dependencies=[Depends(require_permission(P_OUTAGE_NOTIFY))])
def outage_restored(req: RestoreRequest):
    """Send the 'service restored' notice to everyone who subscribed to this incident (consent-aware)."""
    return {"notified": outage_notifier.restore(req.alarm_id)}


class RevokeRequest(BaseModel):
    reason: str = Field(default="", max_length=200)


@router.post("/operators/{principal_id}/revoke")
def revoke_operator(principal_id: str, body: RevokeRequest, principal: Principal = Depends(require_permission(P_OPERATORS_MANAGE))):
    """Block one operator immediately; nobody else's credentials change. Their tokens stop working on the next request."""
    operator_directory.revoke(principal_id, by=principal, reason=body.reason)
    return {"principal_id": principal_id, "revoked": True}


@router.post("/operators/{principal_id}/reinstate")
def reinstate_operator(principal_id: str, principal: Principal = Depends(require_permission(P_OPERATORS_MANAGE))):
    return {"principal_id": principal_id, "reinstated": operator_directory.reinstate(principal_id, by=principal)}


# ---- LLM phrasing layer: observability and kill switch (docs/LLM_RESPONSE_LAYER.md)
class KillSwitch(BaseModel):
    disabled: bool
    reason: str


@router.get("/llm", dependencies=[Depends(require_permission(P_KPI_READ))])
def llm_status():
    from src.llm.phrasing import llm_control
    return llm_control.status()


@router.post("/llm/kill-switch")
def llm_kill_switch(body: KillSwitch, principal: Principal = Depends(require_permission(P_MLOPS_OPERATE))):
    from src.llm.phrasing import llm_control
    if len(body.reason.strip()) < 5:
        raise HTTPException(status_code=422, detail="a reason of at least 5 characters is required")
    return llm_control.set_runtime_disabled(body.disabled, principal.principal_id, body.reason.strip())
