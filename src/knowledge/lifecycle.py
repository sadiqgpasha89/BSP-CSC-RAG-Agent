"""Governed knowledge-source lifecycle: registry, four-eyes change requests, off-line index builds, atomic activation, rollback, tombstones.

Every retrievable chunk comes from a registered *source* (a named set of documents with an owner, type, scope, versions and a checksum). Content only
changes through a change request that a second person approves. Approval builds a complete new index (vector, BM25, graph filter) off to the side,
validates it, and swaps it in under a short lock. If anything fails the previous index stays live. Retiring or deleting a source removes its chunks
from every tier in the same swap; deletion also clears the stored content and leaves a tombstone. Content is selected by effective dates, so a
superseded tariff stops being served when its successor takes effect, with no manual step.

Limits (see docs/KNOWLEDGE_LIFECYCLE.md): the registry is process-local, optionally persisted to one JSON file (``KNOWLEDGE_REGISTRY_PATH``), so it is
correct for a single instance only until durable shared state exists (#5); there is no retrieval or response cache in this codebase, so there is none
to invalidate (``index_version`` is the key any future cache must include).
"""

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from src.core.audit import audit_log
from src.core.config import settings
from src.core.logging import get_logger
from src.data_engineering.ingestion_pipeline import KnowledgeChunk, ingestion_pipeline
from src.rag.bm25_engine import BM25Engine, bm25_engine
from src.rag.vector_store import DenseVectorStore, vector_store

logger = get_logger(__name__)

SOURCE_TYPES = ("tariff", "policy", "faq", "sop", "device", "other")
HISTORY_LIMIT = 10


class LifecycleError(Exception):
    """A rejected request. ``status`` is the HTTP status the API maps it to."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


class ActivationError(LifecycleError):
    """The candidate index failed validation. The previous index is still live."""

    def __init__(self, message: str):
        super().__init__(message, 409)


def today() -> date:
    """The knowledge clock. ``KNOWLEDGE_AS_OF`` freezes it for tests; it is reported on /health when set."""
    return date.fromisoformat(settings.knowledge_as_of) if settings.knowledge_as_of else date.today()


def _iso(value: Optional[str], field: str) -> Optional[str]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise LifecycleError(f"{field} must be an ISO date (YYYY-MM-DD)")


def checksum_of(documents: List[Dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(documents, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------------------ models
class SourceVersion(BaseModel):
    version: int
    documents: List[Dict[str, Any]]
    checksum: str
    effective_from: Optional[str] = None
    effective_to: Optional[str] = None
    state: str = "pending"          # pending | approved | rejected | failed_validation | superseded | rolled_back | retired | deleted
    reason: str = ""
    proposed_by: str = ""
    proposed_at: float = 0.0
    approved_by: Optional[str] = None
    approved_at: Optional[float] = None
    last_reviewed: Optional[str] = None
    plan_codes: List[str] = Field(default_factory=list)
    doc_ids: List[str] = Field(default_factory=list)


class Source(BaseModel):
    source_id: str
    title: str
    owner: str
    source_type: str = "other"
    uri: str = ""                    # where the authoritative original lives (file path, URL, document-management id)
    jurisdiction: str = "default"
    product_scope: List[str] = Field(default_factory=list)
    language: str = "en"
    review_interval_days: int = 90
    status: str = "active"          # active | retired | deleted
    versions: Dict[int, SourceVersion] = Field(default_factory=dict)
    active_version: Optional[int] = None


class ChangeRequest(BaseModel):
    request_id: str
    kind: str                        # publish | retire | delete
    source_id: str
    version: Optional[int] = None
    requested_by: str
    reason: str
    requested_at: float
    status: str = "pending"          # pending | approved | rejected | failed
    decided_by: Optional[str] = None
    decided_at: Optional[float] = None
    decision_note: str = ""


class Tombstone(BaseModel):
    source_id: str
    title: str
    doc_ids: List[str]
    plan_codes: List[str]
    checksums: List[str]
    deleted_by: str
    approved_by: str
    reason: str
    deleted_at: float
    removed_in_index: int


class IndexSnapshot(BaseModel):
    number: int
    index_id: str
    selection: Dict[str, int]
    kind: str                        # bootstrap | publish | retire | delete | rollback | refresh | restore
    activated_at: float
    activated_by: str
    chunk_count: int
    built_for: str                   # the knowledge-clock date it was built for
    next_boundary: Optional[str] = None


# ------------------------------------------------------------------------------------------------ manager
class KnowledgeIndexManager:
    def __init__(self, directory: Optional[Path] = None, registry_path: Optional[str] = None):
        self.directory = Path(directory) if directory else Path(settings.data_dir) / "knowledge_base"
        self.registry_path = registry_path if registry_path is not None else settings.knowledge_registry_path
        self._mutex = threading.RLock()          # serialises administrative changes
        self._swap = threading.RLock()           # held by retrieval while reading the tiers and by activation only for the swap
        self.sources: Dict[str, Source] = {}
        self.requests: Dict[str, ChangeRequest] = {}
        self.tombstones: List[Tombstone] = []
        self.history: List[IndexSnapshot] = []
        self.active: Optional[IndexSnapshot] = None
        self.blocked_plan_codes: FrozenSet[str] = frozenset()
        self.last_activation_error: Optional[str] = None
        self._dirty = False
        self._number = 0
        self._ensure_failed_on: Optional[str] = None
        if self.registry_path and Path(self.registry_path).exists():
            self._load()
            self._activate(self._select(today()), "restore", "system", "registry restored from file")
        else:
            self._bootstrap()

    # ---------------------------------------------------------------- baseline and persistence
    def _bootstrap(self) -> None:
        self.sources, self.requests, self.tombstones, self.history, self.active = {}, {}, [], [], None
        self._number, self._dirty, self.last_activation_error, self._ensure_failed_on = 0, False, None, None
        self.blocked_plan_codes = frozenset()
        if self.directory.exists():
            for path in sorted(self.directory.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.error("Baseline knowledge file unreadable; not registered", file=path.name, error=repr(exc))
                    continue
                docs = data if isinstance(data, list) else [data]
                stem = path.stem.lower()
                kind = next((k for k, w in (("tariff", "tariff"), ("faq", "faq"), ("sop", "troubleshoot"), ("device", "device")) if w in stem), "other")
                self.sources[f"kb:{path.stem}"] = Source(
                    source_id=f"kb:{path.stem}", title=path.name, owner="unassigned", source_type=kind, uri=f"data/knowledge_base/{path.name}",
                    review_interval_days=settings.knowledge_review_interval_days,
                    versions={1: self._new_version(1, docs, None, None, "bootstrap", "baseline file loaded at startup", state="approved", approver="bootstrap")},
                    active_version=1)
        self._activate(self._select(today()), "bootstrap", "system", "baseline knowledge files")

    def reset_to_baseline(self) -> None:
        """Test and recovery helper: discard every change and rebuild from the files. Does not touch the persisted registry file."""
        with self._mutex:
            if not self._dirty and self.active and self.active.kind == "bootstrap":
                return
            path, self.registry_path = self.registry_path, ""
            try:
                self._bootstrap()
            finally:
                self.registry_path = path
            self._dirty = False

    def _persist(self) -> None:
        if not self.registry_path:
            return
        state = {"sources": {k: json.loads(v.model_dump_json()) for k, v in self.sources.items()},
                 "requests": [json.loads(r.model_dump_json()) for r in self.requests.values()],
                 "tombstones": [json.loads(t.model_dump_json()) for t in self.tombstones],
                 "history": [json.loads(h.model_dump_json()) for h in self.history], "number": self._number}
        tmp = f"{self.registry_path}.{os.getpid()}.tmp"
        Path(self.registry_path).parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.registry_path)          # atomic: a crash leaves the old file or the new one, never half of one

    def _load(self) -> None:
        state = json.loads(Path(self.registry_path).read_text(encoding="utf-8"))
        self.sources = {k: Source.model_validate(v) for k, v in state["sources"].items()}
        self.requests = {r["request_id"]: ChangeRequest.model_validate(r) for r in state["requests"]}
        self.tombstones = [Tombstone.model_validate(t) for t in state["tombstones"]]
        self.history = [IndexSnapshot.model_validate(h) for h in state["history"]]
        self._number = state.get("number", len(self.history))

    # ---------------------------------------------------------------- selection and building
    @staticmethod
    def _new_version(version: int, docs: List[Dict[str, Any]], eff_from: Optional[str], eff_to: Optional[str], who: str, reason: str,
                     state: str = "pending", approver: Optional[str] = None) -> SourceVersion:
        return SourceVersion(version=version, documents=docs, checksum=checksum_of(docs), effective_from=eff_from, effective_to=eff_to, state=state,
                             reason=reason, proposed_by=who, proposed_at=time.time(), approved_by=approver, approved_at=time.time() if approver else None,
                             plan_codes=sorted({d["plan_code"] for d in docs if d.get("plan_code")}), doc_ids=[str(d.get("id", "")) for d in docs])

    @staticmethod
    def _in_window(v: SourceVersion, on: date) -> bool:
        return (v.effective_from is None or v.effective_from <= on.isoformat()) and (v.effective_to is None or on.isoformat() <= v.effective_to)

    def _select(self, on: date) -> Dict[str, int]:
        """The version of each active source that is approved and effective on ``on`` (latest start wins)."""
        chosen: Dict[str, int] = {}
        for sid, src in self.sources.items():
            if src.status != "active":
                continue
            ok = [v for v in src.versions.values() if v.state == "approved" and self._in_window(v, on)]
            if ok:
                chosen[sid] = max(ok, key=lambda v: (v.effective_from or "", v.version)).version
        return chosen

    def _next_boundary(self, on: date) -> Optional[str]:
        marks: List[str] = []
        for src in self.sources.values():
            if src.status != "active":
                continue
            for v in src.versions.values():
                if v.state != "approved":
                    continue
                if v.effective_from and v.effective_from > on.isoformat():
                    marks.append(v.effective_from)
                if v.effective_to and v.effective_to >= on.isoformat():
                    marks.append((date.fromisoformat(v.effective_to) + timedelta(days=1)).isoformat())
        return min(marks) if marks else None

    def _build_chunks(self, selection: Dict[str, int]) -> List[KnowledgeChunk]:
        chunks: List[KnowledgeChunk] = []
        for sid in sorted(selection):
            src, ver = self.sources[sid], self.sources[sid].versions[selection[sid]]
            try:
                made = ingestion_pipeline.chunk_documents(ver.documents, sid)
            except Exception as exc:
                raise ActivationError(f"Source {sid} v{ver.version} could not be chunked: {exc!r}")
            if not made:
                raise ActivationError(f"Source {sid} v{ver.version} produced no chunks")
            for c in made:
                meta = {**c.raw_metadata}
                meta.setdefault("language", src.language)
                meta.setdefault("jurisdiction", src.jurisdiction)
                if src.product_scope:
                    meta.setdefault("product_scope", list(src.product_scope))
                chunks.append(c.model_copy(update={"source_id": sid, "source_version": ver.version, "raw_metadata": meta}))
        return chunks

    def _validate(self, chunks: List[KnowledgeChunk], selection: Dict[str, int], vec: DenseVectorStore, bm: BM25Engine) -> None:
        if not chunks:
            raise ActivationError("The candidate index would be empty")
        ids = [c.chunk_id for c in chunks]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ActivationError(f"Duplicate chunk ids across sources (the same document id is in more than one active source): {dup[:5]}")
        owners: Dict[str, Set[str]] = {}
        for c in chunks:
            owners.setdefault(c.doc_id, set()).add(c.source_id or "")
        shared = sorted(d for d, o in owners.items() if len(o) > 1)
        if shared:
            raise ActivationError(f"Duplicate document ids: the same document id is in more than one active source: {shared[:5]}")
        # two different documents for the same (non-legacy) plan must not be valid on the same day
        by_plan: Dict[str, List[KnowledgeChunk]] = {}
        for c in chunks:
            if c.plan_code and not c.is_legacy:
                by_plan.setdefault(c.plan_code, []).append(c)
        for plan, group in by_plan.items():
            for i, a in enumerate(group):
                for b in group[i + 1:]:
                    if a.doc_id != b.doc_id and (a.valid_from or "") <= (b.valid_to or "9999-12-31") and (b.valid_from or "") <= (a.valid_to or "9999-12-31"):
                        raise ActivationError(f"Overlapping effective dates for plan {plan}: {a.doc_id} and {b.doc_id}")
        tomb_docs = {d for t in self.tombstones for d in t.doc_ids}
        resurrect = sorted(tomb_docs & {c.doc_id for c in chunks})
        if resurrect:
            raise ActivationError(f"Deleted documents may not return: {resurrect[:5]}")
        # smoke test the freshly built tiers: each source must be findable by its own first title
        for sid in selection:
            first = next(c for c in chunks if c.source_id == sid)
            hits = {c.chunk_id for c, _ in bm.search(first.title, top_k=len(chunks))} | {c.chunk_id for c, _ in vec.search(first.title, top_k=len(chunks))}
            if first.chunk_id not in hits:
                raise ActivationError(f"Smoke test failed: {first.chunk_id} is not retrievable from the candidate index")

    def _activate(self, selection: Dict[str, int], kind: str, actor: str, reason: str, *, validate_only: bool = False) -> Optional[IndexSnapshot]:
        """Build off-line, validate, then swap. On any failure nothing live changes."""
        on = today()
        chunks = self._build_chunks(selection)
        vec, bm = DenseVectorStore(chunks), BM25Engine(chunks=chunks)
        self._validate(chunks, selection, vec, bm)
        if validate_only:
            return None
        live_codes = {c.plan_code for c in chunks if c.plan_code}
        known = {pc for s in self.sources.values() for v in s.versions.values() for pc in v.plan_codes} | {pc for t in self.tombstones for pc in t.plan_codes}
        blocked = frozenset(known - live_codes)
        self._number += 1
        snap = IndexSnapshot(number=self._number, index_id=f"idx-{self._number}-{hashlib.sha256(json.dumps(sorted(selection.items())).encode()).hexdigest()[:8]}",
                             selection=dict(selection), kind=kind, activated_at=time.time(), activated_by=actor, chunk_count=len(chunks),
                             built_for=on.isoformat(), next_boundary=self._next_boundary(on))
        with self._swap:                       # the only moment retrieval is blocked: pointer swaps, no building
            vector_store.swap_from(vec)
            bm25_engine.swap_from(bm)
            self.blocked_plan_codes = blocked
            self.active = snap
        for sid, src in self.sources.items():
            src.active_version = selection.get(sid)
        self.history = (self.history + [snap])[-HISTORY_LIMIT:]
        self.last_activation_error = None
        self._persist()
        audit_log.append("KB_INDEX_ACTIVATED", snap.index_id, kind, "OK", actor=actor,
                         details={"index_id": snap.index_id, "selection": selection, "chunks": len(chunks), "reason": reason})
        return snap

    def _try_activate(self, selection: Dict[str, int], kind: str, actor: str, reason: str) -> IndexSnapshot:
        try:
            snap = self._activate(selection, kind, actor, reason)
            assert snap is not None
            return snap
        except LifecycleError as exc:
            self.last_activation_error = str(exc)
            audit_log.append("KB_INDEX_ACTIVATION_FAILED", f"kb-{uuid.uuid4().hex[:8]}", kind, "FAILED", actor=actor,
                             details={"error": str(exc), "kept_index": self.active.index_id if self.active else None, "reason": reason})
            raise

    @contextmanager
    def read_lock(self) -> Iterator[None]:
        """Retrieval holds this while it reads the tiers, so a query never sees half of an old and half of a new index."""
        with self._swap:
            yield

    # ---------------------------------------------------------------- reads
    @property
    def index_id(self) -> str:
        return self.active.index_id if self.active else ""

    def get(self, source_id: str) -> Source:
        if source_id not in self.sources:
            raise LifecycleError("Unknown source", 404)
        return self.sources[source_id]

    def summary(self, src: Source) -> Dict[str, Any]:
        return {"source_id": src.source_id, "title": src.title, "owner": src.owner, "source_type": src.source_type, "uri": src.uri,
                "jurisdiction": src.jurisdiction, "product_scope": src.product_scope, "language": src.language, "status": src.status,
                "active_version": src.active_version, "review_interval_days": src.review_interval_days,
                "versions": [{k: v for k, v in ver.model_dump().items() if k != "documents"} | {"document_count": len(ver.documents)}
                             for ver in sorted(src.versions.values(), key=lambda x: x.version)]}

    def index_status(self) -> Dict[str, Any]:
        return {"active": self.active.model_dump() if self.active else None, "history": [h.model_dump() for h in self.history],
                "blocked_plan_codes": sorted(self.blocked_plan_codes), "last_activation_error": self.last_activation_error,
                "tombstones": [t.model_dump() for t in self.tombstones], "clock": today().isoformat(), "clock_overridden": bool(settings.knowledge_as_of)}

    # ---------------------------------------------------------------- proposals (knowledge:propose)
    def _validate_documents(self, docs: Any) -> List[Dict[str, Any]]:
        if not isinstance(docs, list) or not docs or not all(isinstance(d, dict) for d in docs):
            raise LifecycleError("documents must be a non-empty list of objects")
        ids = [d.get("id") for d in docs]
        if any(not isinstance(i, str) or not i.strip() for i in ids):
            raise LifecycleError("every document needs a non-empty string 'id'")
        if len(set(ids)) != len(ids):
            raise LifecycleError("duplicate document ids within the submission")
        for d in docs:
            _iso(d.get("valid_from"), "valid_from")
            _iso(d.get("valid_to"), "valid_to")
            if d.get("valid_from") and d.get("valid_to") and d["valid_from"] > d["valid_to"]:
                raise LifecycleError(f"document {d['id']}: valid_from is after valid_to")
        return docs

    def _open_requests(self, source_id: str) -> List[ChangeRequest]:
        return [r for r in self.requests.values() if r.source_id == source_id and r.status == "pending"]

    def _new_request(self, kind: str, source_id: str, version: Optional[int], who: str, reason: str) -> ChangeRequest:
        if not reason or len(reason.strip()) < 5:
            raise LifecycleError("a reason of at least 5 characters is required")
        req = ChangeRequest(request_id=f"kbr-{uuid.uuid4().hex[:10]}", kind=kind, source_id=source_id, version=version, requested_by=who,
                            reason=reason.strip(), requested_at=time.time())
        self.requests[req.request_id] = req
        self._dirty = True
        audit_log.append("KB_CHANGE_REQUESTED", req.request_id, kind, "PENDING", actor=who, details={"source_id": source_id, "version": version, "reason": reason})
        self._persist()
        return req

    @staticmethod
    def _check_reason(reason: str) -> None:
        if not reason or len(reason.strip()) < 5:
            raise LifecycleError("a reason of at least 5 characters is required")

    def propose_version(self, source_id: str, documents: Any, *, who: str, reason: str, effective_from: Optional[str] = None, effective_to: Optional[str] = None,
                        new_source: Optional[Dict[str, Any]] = None) -> ChangeRequest:
        with self._mutex:
            self._check_reason(reason)
            docs = self._validate_documents(documents)
            eff_from, eff_to = _iso(effective_from, "effective_from"), _iso(effective_to, "effective_to")
            if eff_from and eff_to and eff_from > eff_to:
                raise LifecycleError("effective_from is after effective_to")
            if new_source is not None:
                if any(source_id == t.source_id for t in self.tombstones):
                    raise LifecycleError("source id was deleted and may not be reused", 409)
                if source_id in self.sources:
                    raise LifecycleError("source already exists", 409)
                if new_source.get("source_type", "other") not in SOURCE_TYPES:
                    raise LifecycleError(f"source_type must be one of {SOURCE_TYPES}")
                if not new_source.get("owner", "").strip():
                    raise LifecycleError("an owner is required")
                src = Source(source_id=source_id, title=new_source.get("title") or source_id, owner=new_source["owner"].strip(), source_type=new_source.get("source_type", "other"),
                             uri=new_source.get("uri", ""), jurisdiction=new_source.get("jurisdiction", "default"), product_scope=list(new_source.get("product_scope", [])),
                             language=new_source.get("language", "en"), status="active",
                             review_interval_days=int(new_source.get("review_interval_days", settings.knowledge_review_interval_days)))
                ver = self._new_version(1, docs, eff_from, eff_to, who, reason)
                src.versions[1] = ver
                self.sources[source_id] = src
            else:
                src = self.get(source_id)
                if src.status != "active":
                    raise LifecycleError(f"source is {src.status}; it cannot receive new versions", 409)
                if self._open_requests(source_id):
                    raise LifecycleError("another change to this source is awaiting a decision", 409)
                current = src.versions.get(src.active_version) if src.active_version else None
                new_sum = checksum_of(docs)
                if current and current.checksum == new_sum and eff_from in (None, current.effective_from) and eff_to == current.effective_to:
                    raise LifecycleError("identical to the active version (same checksum): nothing to publish", 409)
                if any(v.state == "pending" and v.checksum == new_sum for v in src.versions.values()):
                    raise LifecycleError("an identical version is already awaiting approval", 409)
                ver = self._new_version(max(src.versions) + 1, docs, eff_from, eff_to, who, reason)
                src.versions[ver.version] = ver
            audit_log.append("KB_VERSION_PROPOSED", f"{source_id}:v{ver.version}", "propose", "PENDING", actor=who,
                             details={"source_id": source_id, "version": ver.version, "checksum": ver.checksum, "documents": ver.doc_ids,
                                      "effective_from": eff_from, "effective_to": eff_to})
            return self._new_request("publish", source_id, ver.version, who, reason)

    def propose_retire(self, source_id: str, *, who: str, reason: str) -> ChangeRequest:
        with self._mutex:
            self._check_reason(reason)
            src = self.get(source_id)
            if src.status != "active":
                raise LifecycleError(f"source is already {src.status}", 409)
            if self._open_requests(source_id):
                raise LifecycleError("another change to this source is awaiting a decision", 409)
            return self._new_request("retire", source_id, None, who, reason)

    def propose_delete(self, source_id: str, *, who: str, reason: str) -> ChangeRequest:
        with self._mutex:
            self._check_reason(reason)
            src = self.get(source_id)
            if src.status == "deleted":
                raise LifecycleError("source is already deleted", 409)
            if self._open_requests(source_id):
                raise LifecycleError("another change to this source is awaiting a decision", 409)
            return self._new_request("delete", source_id, None, who, reason)

    # ---------------------------------------------------------------- decisions (knowledge:approve)
    def reject(self, request_id: str, *, who: str, note: str) -> ChangeRequest:
        with self._mutex:
            req = self._pending(request_id)
            req.status, req.decided_by, req.decided_at, req.decision_note = "rejected", who, time.time(), note
            if req.kind == "publish" and req.version in self.sources[req.source_id].versions:
                v = self.sources[req.source_id].versions[req.version]
                v.state = "rejected"
                if len(self.sources[req.source_id].versions) == 1:       # a rejected first version of a new source leaves nothing behind
                    del self.sources[req.source_id]
            audit_log.append("KB_CHANGE_DECIDED", request_id, req.kind, "REJECTED", actor=who, details={"source_id": req.source_id, "note": note})
            self._dirty = True
            self._persist()
            return req

    def _pending(self, request_id: str) -> ChangeRequest:
        req = self.requests.get(request_id)
        if not req:
            raise LifecycleError("Unknown change request", 404)
        if req.status != "pending":
            raise LifecycleError(f"request is already {req.status}", 409)
        return req

    def approve(self, request_id: str, *, who: str, note: str = "") -> Tuple[ChangeRequest, IndexSnapshot]:
        with self._mutex:
            req = self._pending(request_id)
            if who == req.requested_by:
                audit_log.append("KB_CHANGE_DECIDED", request_id, req.kind, "SELF_APPROVAL_DENIED", actor=who, details={"source_id": req.source_id})
                raise LifecycleError("the person who requested a change cannot approve it", 403)
            src = self.sources[req.source_id]
            saved = (src.status, {n: (v.state, v.effective_from, v.effective_to, v.approved_by, v.approved_at, v.documents) for n, v in src.versions.items()},
                     len(self.tombstones))
            try:
                if req.kind == "publish":
                    snap = self._approve_publish(req, src, who)
                elif req.kind == "retire":
                    src.status = "retired"
                    for v in src.versions.values():
                        if v.state == "approved":
                            v.state = "retired"
                    snap = self._try_activate(self._select(today()), "retire", who, req.reason)
                else:
                    snap = self._approve_delete(req, src, who)
            except LifecycleError as exc:
                src.status = saved[0]
                for n, (st, ef, et, ab, aa, docs) in saved[1].items():
                    v = src.versions[n]
                    v.state, v.effective_from, v.effective_to, v.approved_by, v.approved_at, v.documents = st, ef, et, ab, aa, docs
                del self.tombstones[saved[2]:]
                if req.kind == "publish" and req.version in src.versions:
                    src.versions[req.version].state = "failed_validation"
                req.status, req.decided_by, req.decided_at, req.decision_note = "failed", who, time.time(), str(exc)
                self._dirty = True
                self._persist()
                raise
            req.status, req.decided_by, req.decided_at, req.decision_note = "approved", who, time.time(), note
            audit_log.append("KB_CHANGE_DECIDED", request_id, req.kind, "APPROVED", actor=who,
                             details={"source_id": req.source_id, "version": req.version, "requested_by": req.requested_by, "index_id": snap.index_id})
            self._dirty = True
            self._persist()
            return req, snap

    def _approve_publish(self, req: ChangeRequest, src: Source, who: str) -> IndexSnapshot:
        ver = src.versions[req.version]
        start = ver.effective_from or today().isoformat()
        ver.effective_from = start
        # the version this one replaces stops being valid the day before it starts; a version that already started later is a conflict
        for other in src.versions.values():
            if other is ver or other.state != "approved":
                continue
            if other.effective_from and other.effective_from > start:
                raise LifecycleError(f"effective dates overlap approved version {other.version} (it starts {other.effective_from}); choose a later start", 409)
            if other.effective_to is None or other.effective_to >= start:
                other.effective_to = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
        ver.state, ver.approved_by, ver.approved_at, ver.last_reviewed = "approved", who, time.time(), today().isoformat()
        # validate the index as it will look on the day this version starts, not only today
        later = date.fromisoformat(start)
        if later > today():
            self._activate(self._select(later), "publish", who, req.reason, validate_only=True)
        return self._try_activate(self._select(today()), "publish", who, req.reason)

    def _approve_delete(self, req: ChangeRequest, src: Source, who: str) -> IndexSnapshot:
        docs = [d for v in src.versions.values() for d in v.doc_ids]
        self.tombstones.append(Tombstone(source_id=src.source_id, title=src.title, doc_ids=sorted(set(docs)),
                                         plan_codes=sorted({pc for v in src.versions.values() for pc in v.plan_codes}),
                                         checksums=[v.checksum for v in src.versions.values()], deleted_by=req.requested_by, approved_by=who,
                                         reason=req.reason, deleted_at=time.time(), removed_in_index=self._number + 1))
        src.status = "deleted"
        for v in src.versions.values():
            v.state, v.documents = "deleted", []                    # the withdrawn content itself is not kept
        return self._try_activate(self._select(today()), "delete", who, req.reason)

    # ---------------------------------------------------------------- rollback, review, refresh
    def rollback(self, *, who: str, reason: str) -> IndexSnapshot:
        with self._mutex:
            if len(self.history) < 2:
                raise LifecycleError("there is no earlier index to return to", 409)
            if not reason or len(reason.strip()) < 5:
                raise LifecycleError("a reason of at least 5 characters is required")
            current, target = self.history[-1], self.history[-2]
            # withdrawn content never returns: sources retired or deleted since are dropped from the old selection
            selection = {sid: n for sid, n in target.selection.items()
                         if sid in self.sources and self.sources[sid].status == "active" and self.sources[sid].versions[n].state in ("approved", "rolled_back")}
            undone = {sid: n for sid, n in current.selection.items() if selection.get(sid) != n and sid in self.sources and self.sources[sid].status == "active"}
            for sid, n in undone.items():
                self.sources[sid].versions[n].state = "rolled_back"
            for sid, n in selection.items():
                v = self.sources[sid].versions[n]
                v.state, v.effective_to = "approved", None          # reopen the window the newer version had closed
            try:
                snap = self._try_activate(selection, "rollback", who, reason)
            except LifecycleError:
                for sid, n in undone.items():
                    self.sources[sid].versions[n].state = "approved"
                raise
            self._dirty = True
            self._persist()
            return snap

    def record_review(self, source_id: str, *, who: str, note: str = "") -> Source:
        with self._mutex:
            src = self.get(source_id)
            if src.status != "active" or src.active_version is None:
                raise LifecycleError("only an active source can be reviewed", 409)
            src.versions[src.active_version].last_reviewed = today().isoformat()
            audit_log.append("KB_SOURCE_REVIEWED", source_id, "review", "OK", actor=who, details={"version": src.active_version, "note": note})
            self._dirty = True
            self._persist()
            return src

    def stale_report(self) -> Dict[str, Any]:
        on, soon = today(), today() + timedelta(days=settings.knowledge_expiry_warning_days)
        items: List[Dict[str, Any]] = []
        for src in self.sources.values():
            if src.status != "active":
                continue
            ver = src.versions.get(src.active_version) if src.active_version else None
            if not ver:
                continue
            issues = []
            if not ver.last_reviewed:
                issues.append("never_reviewed")
            elif date.fromisoformat(ver.last_reviewed) + timedelta(days=src.review_interval_days) < on:
                issues.append("review_overdue")
            ends = [e for e in [ver.effective_to] + [d.get("valid_to") for d in ver.documents] if e]
            if any(e < on.isoformat() for e in ends):
                issues.append("contains_expired_documents")
            elif any(e <= soon.isoformat() for e in ends):
                issues.append("expires_soon")
            if src.owner in ("", "unassigned"):
                issues.append("no_owner")
            if issues:
                items.append({"source_id": src.source_id, "owner": src.owner, "version": ver.version, "issues": issues, "last_reviewed": ver.last_reviewed})
        return {"as_of": on.isoformat(), "count": len(items), "sources": items}

    def _sync(self, actor: str, kind: str, reason: str) -> bool:
        """Bring the live index to what is effective today. Rebuilds only when the selection actually differs."""
        iso = today().isoformat()
        snap = self.active
        if snap is None or self._select(today()) != snap.selection:
            self._try_activate(self._select(today()), kind, actor, reason)
            return True
        snap.built_for, snap.next_boundary = iso, self._next_boundary(today())
        return False

    def refresh(self, *, who: str = "scheduler") -> Dict[str, Any]:
        """Run on a schedule (daily): move the live index to whatever is effective today, and report stale or expiring sources."""
        with self._mutex:
            changed = self._sync(who, "refresh", "scheduled refresh")
            report = self.stale_report()
            if report["count"]:
                audit_log.append("KB_STALE_SOURCES", f"kb-{uuid.uuid4().hex[:8]}", "refresh", "ALERT", actor=who,
                                 details={"count": report["count"], "sources": [{"source_id": s["source_id"], "issues": s["issues"]} for s in report["sources"]]})
            return {"index_changed": changed, "index_id": self.index_id, "stale": report}

    def ensure_current(self) -> None:
        """Cheap check on every retrieval: when the date moved past an effective boundary, rebuild. Failures keep the old index and are not retried today."""
        snap = self.active
        iso = today().isoformat()
        if snap is None or (snap.built_for == iso and not (snap.next_boundary and iso >= snap.next_boundary)):
            return
        if self._ensure_failed_on == iso or not self._mutex.acquire(blocking=False):
            return                                   # failed today already (audited, visible on /health), or someone else is changing the index
        try:
            self._sync("system", "refresh", "effective date reached")
        except LifecycleError:
            self._ensure_failed_on = iso
        finally:
            self._mutex.release()


index_manager = KnowledgeIndexManager()
