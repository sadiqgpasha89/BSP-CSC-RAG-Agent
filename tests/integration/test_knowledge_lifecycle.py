"""Issue #7: governed knowledge-source lifecycle (propose, four-eyes approval, effective dates, retire, delete, rollback, failed builds)."""

import copy
import json

import pytest

from src.api.ratelimit import limiter
from src.core.audit import audit_log
from src.core.config import settings
from src.core.operators import ROLE_PERMISSIONS, issue_operator_token, operator_directory
from src.knowledge.lifecycle import ActivationError, KnowledgeIndexManager, LifecycleError, index_manager as mgr
from src.rag.bm25_engine import bm25_engine
from src.rag.hybrid_retriever import hybrid_retriever
from src.rag.vector_store import vector_store


def tariff(fee, *, doc="KB-TAR-ZEPHYR", plan="ZEPHYR_2026", valid_from=None, valid_to=None, title="Zephyr Flex Plan", **extra):
    d = {"id": doc, "title": title, "plan_code": plan, "category": "mobile_postpaid", "is_legacy": False, "monthly_fee_usd": fee,
         "data_allowance": f"Zephyr allowance {fee} dollars unlimited", "keywords": ["zephyr"], "valid_from": valid_from, "valid_to": valid_to, **extra}
    return d


def propose(docs, sid="kb:zephyr", who="ed-1", **kw):
    meta = dict(owner="Pricing team", source_type="tariff", title="Zephyr tariffs")
    return mgr.propose_version(sid, docs, who=who, reason="new Zephyr tariff", new_source=meta, **kw)


def publish(req, by="ap-1"):
    return mgr.approve(req.request_id, who=by)


def found(query="Zephyr plan monthly fee"):
    return {r.doc_id: r for r in hybrid_retriever.retrieve(query, top_k=10)}


def everywhere(doc_id):
    return {"vector": any(c.doc_id == doc_id for c in vector_store.chunks), "bm25": any(c.doc_id == doc_id for c in bm25_engine.chunks),
            "retrieval": doc_id in found()}


def test_nothing_changes_until_a_second_person_approves():
    before = mgr.index_id
    req = propose([tariff(40)])
    assert req.status == "pending" and mgr.index_id == before and "KB-TAR-ZEPHYR" not in found()
    with pytest.raises(LifecycleError) as e:
        publish(req, by="ed-1")                                   # the requester
    assert e.value.status == 403 and mgr.index_id == before and "KB-TAR-ZEPHYR" not in found()
    publish(req)
    assert "40" in found()["KB-TAR-ZEPHYR"].content and mgr.index_id != before
    types = [r.event_type for r in audit_log.query(limit=200)]
    assert {"KB_VERSION_PROPOSED", "KB_CHANGE_REQUESTED", "KB_CHANGE_DECIDED", "KB_INDEX_ACTIVATED"} <= set(types)


def test_a_new_version_replaces_the_old_one_immediately():
    publish(propose([tariff(40)]))
    publish(mgr.propose_version("kb:zephyr", [tariff(55)], who="ed-1", reason="price rise"))
    hit = found()["KB-TAR-ZEPHYR"]
    assert "55" in hit.content and "40" not in hit.content.replace("55", "")
    assert [c.source_version for c in vector_store.chunks if c.doc_id == "KB-TAR-ZEPHYR"] == [2]          # the old version is not in any tier
    assert [c.source_version for c in bm25_engine.chunks if c.doc_id == "KB-TAR-ZEPHYR"] == [2]


def test_a_future_dated_version_takes_over_on_its_start_date_and_the_old_one_stops(monkeypatch):
    publish(propose([tariff(40)]))
    publish(mgr.propose_version("kb:zephyr", [tariff(70)], who="ed-1", reason="January price", effective_from="2027-01-01"))
    assert "40" in found()["KB-TAR-ZEPHYR"].content                                                       # still the old price today
    v1 = mgr.sources["kb:zephyr"].versions[1]
    assert v1.effective_to == "2026-12-31"
    monkeypatch.setattr(settings, "knowledge_as_of", "2027-01-01")
    assert "70" in found()["KB-TAR-ZEPHYR"].content and mgr.active.kind == "refresh"                     # rebuilt by the first query that day
    assert [c.source_version for c in vector_store.chunks if c.doc_id == "KB-TAR-ZEPHYR"] == [2]
    monkeypatch.setattr(settings, "knowledge_as_of", "2026-12-20")                                         # clock back before the start: v1 again
    assert "40" in found()["KB-TAR-ZEPHYR"].content


def test_a_version_cannot_start_before_an_approved_later_version():
    publish(propose([tariff(40)]))
    publish(mgr.propose_version("kb:zephyr", [tariff(70)], who="ed-1", reason="January price", effective_from="2027-01-01"))
    req = mgr.propose_version("kb:zephyr", [tariff(60)], who="ed-1", reason="earlier start", effective_from="2026-12-20")
    before = mgr.index_id
    with pytest.raises(LifecycleError) as e:
        publish(req)
    assert e.value.status == 409 and "overlap" in str(e.value) and mgr.index_id == before
    assert mgr.sources["kb:zephyr"].versions[3].state == "failed_validation" and mgr.requests[req.request_id].status == "failed"


def test_expired_documents_are_not_retrievable_and_are_reported():
    publish(propose([tariff(40, valid_from="2025-01-01", valid_to="2026-06-30")]))
    assert "KB-TAR-ZEPHYR" not in found()
    assert any("contains_expired_documents" in s["issues"] for s in mgr.stale_report()["sources"] if s["source_id"] == "kb:zephyr")


def test_two_sources_cannot_serve_overlapping_windows_for_the_same_plan():
    publish(propose([tariff(40, valid_from="2026-01-01", valid_to="2026-12-31")]))
    before = mgr.index_id
    clash = mgr.propose_version("kb:zephyr2", [tariff(45, doc="KB-TAR-ZEPHYR-B", valid_from="2026-06-01", valid_to="2027-06-30")], who="ed-1", reason="second source",
                                new_source=dict(owner="Pricing team", source_type="tariff"))
    with pytest.raises(ActivationError, match="Overlapping effective dates"):
        publish(clash)
    assert mgr.index_id == before and "KB-TAR-ZEPHYR-B" not in found()


def test_duplicate_submissions_are_rejected():
    publish(propose([tariff(40)]))
    with pytest.raises(LifecycleError, match="identical to the active version") as e:
        mgr.propose_version("kb:zephyr", [tariff(40)], who="ed-1", reason="same again")
    assert e.value.status == 409
    first = mgr.propose_version("kb:zephyr", [tariff(41)], who="ed-1", reason="tweak")
    mgr.reject(first.request_id, who="ap-1", note="no")
    again = mgr.propose_version("kb:zephyr", [tariff(41)], who="ed-1", reason="tweak again")      # a rejected submission can be resubmitted
    assert again.status == "pending"
    with pytest.raises(LifecycleError, match="awaiting a decision"):
        mgr.propose_version("kb:zephyr", [tariff(42)], who="ed-1", reason="parallel change")


def test_the_same_document_id_in_two_sources_fails_and_leaves_the_index_alone():
    base = mgr.index_id
    existing = json.loads(open("data/knowledge_base/faq_policies.json").read())[0]["id"]
    req = mgr.propose_version("kb:dup", [tariff(40, doc=existing)], who="ed-1", reason="dup id", new_source=dict(owner="Care", source_type="faq"))
    with pytest.raises(ActivationError, match="Duplicate document ids"):
        publish(req)
    assert mgr.index_id == base and mgr.last_activation_error
    assert any(r.event_type == "KB_INDEX_ACTIVATION_FAILED" for r in audit_log.query(limit=100))


def test_a_build_that_fails_validation_keeps_the_previous_index_serving():
    publish(propose([tariff(40)]))
    live, chunks = mgr.index_id, len(vector_store.chunks)
    broken = [{"id": "KB-DEV-EMPTY", "device_model": "Empty", "led_diagnostics": {}}]                    # parses, but yields no chunks
    req = mgr.propose_version("kb:zephyr", broken, who="ed-1", reason="bad upload")
    with pytest.raises(ActivationError, match="produced no chunks"):
        publish(req)
    assert mgr.index_id == live and len(vector_store.chunks) == chunks == len(bm25_engine.chunks)
    assert "40" in found()["KB-TAR-ZEPHYR"].content and mgr.sources["kb:zephyr"].active_version == 1
    assert mgr.sources["kb:zephyr"].versions[2].state == "failed_validation"


def test_malformed_submissions_are_rejected_before_any_approval():
    for docs in ([], [{"title": "no id"}], [{"id": "A"}, {"id": "A"}], [tariff(1, valid_from="2026-12-31", valid_to="2026-01-01")], "nope"):
        with pytest.raises(LifecycleError):
            propose(docs)
    with pytest.raises(LifecycleError, match="reason"):
        mgr.propose_version("kb:x", [tariff(1)], who="ed-1", reason="", new_source=dict(owner="Care"))
    with pytest.raises(LifecycleError, match="owner"):
        mgr.propose_version("kb:x", [tariff(1)], who="ed-1", reason="valid reason", new_source=dict(owner=" "))
    assert "kb:x" not in mgr.sources and "kb:zephyr" not in mgr.sources


def test_deleting_a_source_removes_it_from_every_tier_and_leaves_a_tombstone():
    publish(propose([tariff(40)]))
    assert all(everywhere("KB-TAR-ZEPHYR").values()) and "ZEPHYR_2026" not in mgr.blocked_plan_codes
    req = mgr.propose_delete("kb:zephyr", who="ed-1", reason="withdrawn by regulator")
    assert all(everywhere("KB-TAR-ZEPHYR").values())                                                       # nothing happens until approved
    publish(req)
    assert not any(everywhere("KB-TAR-ZEPHYR").values())
    assert "ZEPHYR_2026" in mgr.blocked_plan_codes                                                         # the graph tier will not serve the plan
    ts = mgr.tombstones[-1]
    assert ts.source_id == "kb:zephyr" and ts.doc_ids == ["KB-TAR-ZEPHYR"] and ts.approved_by == "ap-1" and ts.deleted_by == "ed-1"
    assert all(v.documents == [] and v.state == "deleted" for v in mgr.sources["kb:zephyr"].versions.values())
    assert any(r.event_type == "KB_CHANGE_DECIDED" and r.details.get("source_id") == "kb:zephyr" and r.correlation_id == req.request_id for r in audit_log.query(limit=200))
    with pytest.raises(LifecycleError, match="may not be reused"):
        propose([tariff(40)])


def test_graph_tier_stops_serving_a_deleted_plan():
    from src.rag.graph_store import graph_retriever
    q = "What does PLAN:5G_ULTRA_MAX_2026 include?"
    assert graph_retriever.search_relational_context(q, top_k=5)
    tariff_src = next(s for s in mgr.sources.values() if any("5G_ULTRA_MAX_2026" in v.plan_codes for v in s.versions.values()))
    publish(mgr.propose_delete(tariff_src.source_id, who="ed-1", reason="withdrawn plan"))
    assert graph_retriever.search_relational_context(q, top_k=5) == []
    assert not any(r.category == "graph_topology" and "5G_ULTRA_MAX_2026" in r.content for r in hybrid_retriever.retrieve(q, top_k=10))


def test_retiring_a_source_removes_it_but_keeps_its_content_for_audit():
    publish(propose([tariff(40)]))
    publish(mgr.propose_retire("kb:zephyr", who="ed-1", reason="plan closed to new sales"))
    assert not any(everywhere("KB-TAR-ZEPHYR").values()) and mgr.sources["kb:zephyr"].status == "retired"
    assert mgr.sources["kb:zephyr"].versions[1].documents                                                  # still there for the record, never served
    with pytest.raises(LifecycleError, match="cannot receive new versions"):
        mgr.propose_version("kb:zephyr", [tariff(50)], who="ed-1", reason="reopen")


def test_rollback_returns_to_the_previous_index_and_marks_the_undone_version():
    publish(propose([tariff(40)]))
    publish(mgr.propose_version("kb:zephyr", [tariff(99)], who="ed-1", reason="mistaken price"))
    assert "99" in found()["KB-TAR-ZEPHYR"].content
    snap = mgr.rollback(who="ap-2", reason="price was wrong")
    assert snap.kind == "rollback" and "40" in found()["KB-TAR-ZEPHYR"].content and "99" not in found()["KB-TAR-ZEPHYR"].content
    assert mgr.sources["kb:zephyr"].versions[2].state == "rolled_back"
    mgr.refresh()                                                                                          # a scheduled refresh must not re-publish it
    assert "40" in found()["KB-TAR-ZEPHYR"].content


def test_rollback_never_resurrects_a_deleted_source():
    publish(propose([tariff(40)]))
    publish(mgr.propose_delete("kb:zephyr", who="ed-1", reason="withdrawn by regulator"))
    mgr.rollback(who="ap-2", reason="undo last change")
    assert not any(everywhere("KB-TAR-ZEPHYR").values())


def test_language_and_product_filters_narrow_retrieval():
    es = {"id": "KB-FAQ-ES-1", "title": "Zephyr roaming FAQ ES", "category": "faq", "question": "Zephyr roaming", "answer": "Zephyr roaming en España", "language": "es",
          "keywords": ["zephyr"]}
    en = {"id": "KB-FAQ-EN-1", "title": "Zephyr roaming FAQ EN", "category": "faq", "question": "Zephyr roaming", "answer": "Zephyr roaming in Spain", "language": "en",
          "keywords": ["zephyr"]}
    publish(mgr.propose_version("kb:zfaq", [es, en], who="ed-1", reason="bilingual FAQ",
                                new_source=dict(owner="Care", source_type="faq", product_scope=["prepaid"], jurisdiction="ES")))
    ids = lambda **f: {r.doc_id for r in hybrid_retriever.retrieve("Zephyr roaming", top_k=10, metadata_filters=f)}
    assert {"KB-FAQ-ES-1", "KB-FAQ-EN-1"} <= ids()
    assert "KB-FAQ-EN-1" not in ids(language="es") and "KB-FAQ-ES-1" in ids(language="es")
    assert {"KB-FAQ-ES-1", "KB-FAQ-EN-1"} <= ids(product_scope="prepaid", jurisdiction="ES")
    assert "KB-FAQ-ES-1" not in ids(product_scope="postpaid")


def test_grandfathered_terms_are_still_served_to_grandfathered_subscribers():
    rs = hybrid_retriever.retrieve("tethering hotspot limit", subscriber_plan_code="FREEDOM_UNLIMITED_2018", top_k=5)
    assert any(r.doc_id == "KB-TAR-LEGACY-2018-001" for r in rs)                                           # valid_to 2019 is history, the contract is not
    assert all(r.doc_id != "KB-TAR-LEGACY-2018-001" for r in hybrid_retriever.retrieve("tethering hotspot limit", top_k=10))


def test_stale_review_alerts_and_refresh_schedule(monkeypatch):
    publish(propose([tariff(40)]))
    rep = mgr.stale_report()
    assert "kb:zephyr" not in {s["source_id"] for s in rep["sources"]}                                    # approval counts as a review
    assert {"no_owner", "never_reviewed"} <= set(next(s for s in rep["sources"] if s["source_id"] == "kb:faq_policies")["issues"])
    monkeypatch.setattr(settings, "knowledge_as_of", "2027-06-01")
    out = mgr.refresh(who="scheduler")
    assert "review_overdue" in next(s for s in out["stale"]["sources"] if s["source_id"] == "kb:zephyr")["issues"]
    assert any(r.event_type == "KB_STALE_SOURCES" for r in audit_log.query(limit=200))
    mgr.record_review("kb:zephyr", who="ap-1")
    assert "kb:zephyr" not in {s["source_id"] for s in mgr.stale_report()["sources"] if "review_overdue" in s["issues"]}


def test_registry_survives_a_restart_when_persistence_is_configured(tmp_path):
    path = str(tmp_path / "registry.json")
    a = KnowledgeIndexManager(registry_path=path)
    a.propose_version("kb:zephyr", [tariff(40)], who="ed-1", reason="new tariff", new_source=dict(owner="Pricing", source_type="tariff"))
    a.approve(next(iter(a.requests)), who="ap-1")
    a.propose_version("kb:zephyr", [tariff(60)], who="ed-1", reason="price rise")
    pending = [r.request_id for r in a.requests.values() if r.status == "pending"]
    b = KnowledgeIndexManager(registry_path=path)                                                          # a new process reads the file
    try:
        assert b.sources["kb:zephyr"].active_version == 1 and "KB-TAR-ZEPHYR" in {c.doc_id for c in vector_store.chunks}
        assert [r.request_id for r in b.requests.values() if r.status == "pending"] == pending
        b.approve(pending[0], who="ap-9")
        assert "60" in found()["KB-TAR-ZEPHYR"].content
    finally:
        mgr.reset_to_baseline()
        mgr._dirty = True
        mgr.reset_to_baseline()


def test_a_reader_never_sees_the_tiers_from_two_different_index_versions():
    import threading
    publish(propose([tariff(40)]))
    stop, bad = threading.Event(), []

    def reader():
        while not stop.is_set():
            with mgr.read_lock():
                v = {c.source_version for c in vector_store.chunks if c.doc_id == "KB-TAR-ZEPHYR"}
                b = {c.source_version for c in bm25_engine.chunks if c.doc_id == "KB-TAR-ZEPHYR"}
            if v != b or len(v) != 1:
                bad.append((v, b))

    t = threading.Thread(target=reader)
    t.start()
    try:
        for fee in range(41, 47):
            publish(mgr.propose_version("kb:zephyr", [tariff(fee)], who="ed-1", reason="price change"))
    finally:
        stop.set()
        t.join()
    assert bad == []


# ------------------------------------------------------------------------------------------------ operator API
@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "admin_api_key", "break-glass-shared-secret")
    operator_directory.reset()
    limiter.reset()
    yield
    operator_directory.reset()


def h(principal, role):
    return {"Authorization": f"Bearer {issue_operator_token(principal, role)}"}


def test_roles_separate_proposing_from_approving():
    assert "knowledge:propose" in ROLE_PERMISSIONS["knowledge_editor"] and "knowledge:approve" not in ROLE_PERMISSIONS["knowledge_editor"]
    assert "knowledge:approve" in ROLE_PERMISSIONS["knowledge_approver"] and "knowledge:propose" not in ROLE_PERMISSIONS["knowledge_approver"]
    assert not any(p.startswith("knowledge:") for p in ROLE_PERMISSIONS["care_agent"] | ROLE_PERMISSIONS["supervisor"] | ROLE_PERMISSIONS["break_glass"])


def test_end_to_end_over_the_api(test_client, prod):
    body = {"source_id": "kb:zephyr", "owner": "Pricing team", "source_type": "tariff", "documents": [tariff(40)], "reason": "launch Zephyr"}
    assert test_client.post("/api/v1/admin/knowledge/sources", json=body).status_code == 401
    assert test_client.post("/api/v1/admin/knowledge/sources", json=body, headers=h("c-1", "care_agent")).status_code == 403
    assert test_client.post("/api/v1/admin/knowledge/sources", json=body, headers=h("ap-1", "knowledge_approver")).status_code == 403
    r = test_client.post("/api/v1/admin/knowledge/sources", json={**body, "requested_by": "someone-else"}, headers=h("ed-1", "knowledge_editor"))
    assert r.status_code == 202 and r.json()["requested_by"] == "ed-1"                                    # identity is the token, not the body
    rid = r.json()["request_id"]
    assert test_client.post(f"/api/v1/admin/knowledge/requests/{rid}/approve", headers=h("ed-1", "knowledge_editor")).status_code == 403
    assert test_client.get("/api/v1/admin/knowledge/requests", headers=h("aud-1", "auditor")).status_code == 200
    assert test_client.post(f"/api/v1/admin/knowledge/requests/{rid}/approve", headers=h("aud-1", "auditor")).status_code == 403
    ok = test_client.post(f"/api/v1/admin/knowledge/requests/{rid}/approve", json={"note": "checked against price book"}, headers=h("ap-1", "knowledge_approver"))
    assert ok.status_code == 200 and ok.json()["index"]["kind"] == "publish" and "KB-TAR-ZEPHYR" in found()
    assert test_client.post(f"/api/v1/admin/knowledge/requests/{rid}/approve", headers=h("ap-2", "knowledge_approver")).status_code == 409
    d = test_client.post("/api/v1/admin/knowledge/sources/kb:zephyr/delete", json={"reason": "withdrawn"}, headers=h("ed-1", "knowledge_editor")).json()
    selfie = test_client.post(f"/api/v1/admin/knowledge/requests/{d['request_id']}/approve", headers=h("ed-1", "knowledge_approver"))
    assert selfie.status_code == 403                                                                       # same person under another role is still the requester
    assert test_client.post(f"/api/v1/admin/knowledge/requests/{d['request_id']}/approve", headers=h("ap-1", "knowledge_approver")).status_code == 200
    assert "KB-TAR-ZEPHYR" not in found()
    assert test_client.get("/api/v1/admin/knowledge/index", headers=h("aud-1", "auditor")).json()["tombstones"][-1]["source_id"] == "kb:zephyr"
    assert test_client.post("/api/v1/admin/knowledge/index/refresh", headers=h("pa-1", "platform_admin")).status_code == 200
    assert test_client.post("/api/v1/admin/knowledge/index/rollback", json={"reason": "undo"}, headers=h("ed-1", "knowledge_editor")).status_code == 403
    health = test_client.get("/api/v1/health").json()
    assert health["knowledge_index"] == mgr.index_id and "knowledge_stale_sources" in health
