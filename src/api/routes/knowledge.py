"""Operator API for the knowledge-source lifecycle (issue #7). The acting person is always the authenticated principal."""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.deps import require_permission
from src.core.operators import (P_KNOWLEDGE_APPROVE, P_KNOWLEDGE_PROPOSE, P_KNOWLEDGE_READ, P_KNOWLEDGE_REFRESH, Principal)
from src.knowledge.lifecycle import LifecycleError, index_manager

router = APIRouter(prefix="/admin/knowledge", tags=["Knowledge sources"])


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except LifecycleError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


class NewSource(BaseModel):
    source_id: str = Field(min_length=3, max_length=80, pattern=r"^[A-Za-z0-9:_\-\.]+$")
    title: str = ""
    owner: str = Field(min_length=2, description="Accountable team or person for this content")
    source_type: str = "other"
    uri: str = ""
    jurisdiction: str = "default"
    product_scope: List[str] = []
    language: str = "en"
    review_interval_days: Optional[int] = Field(default=None, ge=7, le=730)
    documents: List[Dict[str, Any]]
    effective_from: Optional[str] = None
    effective_to: Optional[str] = None
    reason: str


class NewVersion(BaseModel):
    documents: List[Dict[str, Any]]
    effective_from: Optional[str] = None
    effective_to: Optional[str] = None
    reason: str


class Reason(BaseModel):
    reason: str


class Note(BaseModel):
    note: str = ""


def _req(r):
    return r.model_dump()


@router.get("/sources", dependencies=[Depends(require_permission(P_KNOWLEDGE_READ))])
def list_sources():
    return {"sources": [index_manager.summary(s) for s in index_manager.sources.values()], "index_id": index_manager.index_id}


@router.get("/sources/{source_id}", dependencies=[Depends(require_permission(P_KNOWLEDGE_READ))])
def get_source(source_id: str):
    return _guard(lambda: index_manager.summary(index_manager.get(source_id)))


@router.post("/sources", status_code=202)
def propose_source(body: NewSource, principal: Principal = Depends(require_permission(P_KNOWLEDGE_PROPOSE))):
    meta = body.model_dump(exclude={"documents", "effective_from", "effective_to", "reason"}, exclude_none=True)
    return _req(_guard(index_manager.propose_version, body.source_id, body.documents, who=principal.principal_id, reason=body.reason,
                       effective_from=body.effective_from, effective_to=body.effective_to, new_source=meta))


@router.post("/sources/{source_id}/versions", status_code=202)
def propose_version(source_id: str, body: NewVersion, principal: Principal = Depends(require_permission(P_KNOWLEDGE_PROPOSE))):
    return _req(_guard(index_manager.propose_version, source_id, body.documents, who=principal.principal_id, reason=body.reason,
                       effective_from=body.effective_from, effective_to=body.effective_to))


@router.post("/sources/{source_id}/retire", status_code=202)
def propose_retire(source_id: str, body: Reason, principal: Principal = Depends(require_permission(P_KNOWLEDGE_PROPOSE))):
    return _req(_guard(index_manager.propose_retire, source_id, who=principal.principal_id, reason=body.reason))


@router.post("/sources/{source_id}/delete", status_code=202)
def propose_delete(source_id: str, body: Reason, principal: Principal = Depends(require_permission(P_KNOWLEDGE_PROPOSE))):
    return _req(_guard(index_manager.propose_delete, source_id, who=principal.principal_id, reason=body.reason))


@router.get("/requests", dependencies=[Depends(require_permission(P_KNOWLEDGE_READ))])
def list_requests(status: Optional[str] = None):
    return {"requests": [_req(r) for r in index_manager.requests.values() if status is None or r.status == status]}


@router.post("/requests/{request_id}/approve")
def approve(request_id: str, body: Note = Note(), principal: Principal = Depends(require_permission(P_KNOWLEDGE_APPROVE))):
    req, snap = _guard(index_manager.approve, request_id, who=principal.principal_id, note=body.note)
    return {"request": _req(req), "index": snap.model_dump()}


@router.post("/requests/{request_id}/reject")
def reject(request_id: str, body: Note = Note(), principal: Principal = Depends(require_permission(P_KNOWLEDGE_APPROVE))):
    return _req(_guard(index_manager.reject, request_id, who=principal.principal_id, note=body.note))


@router.post("/sources/{source_id}/review")
def review(source_id: str, body: Note = Note(), principal: Principal = Depends(require_permission(P_KNOWLEDGE_APPROVE))):
    return _guard(lambda: index_manager.summary(index_manager.record_review(source_id, who=principal.principal_id, note=body.note)))


@router.get("/index", dependencies=[Depends(require_permission(P_KNOWLEDGE_READ))])
def index_status():
    return index_manager.index_status()


@router.post("/index/rollback")
def rollback(body: Reason, principal: Principal = Depends(require_permission(P_KNOWLEDGE_APPROVE))):
    return _guard(index_manager.rollback, who=principal.principal_id, reason=body.reason).model_dump()


@router.post("/index/refresh")
def refresh(principal: Principal = Depends(require_permission(P_KNOWLEDGE_REFRESH))):
    return _guard(index_manager.refresh, who=principal.principal_id)


@router.get("/stale", dependencies=[Depends(require_permission(P_KNOWLEDGE_READ))])
def stale():
    return index_manager.stale_report()
