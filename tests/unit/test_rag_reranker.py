"""Issue #8: the default re-scorer is honestly a heuristic; a real cross-encoder is pluggable, changes ranking and fails safe."""

import sys
import types

import pytest

from src.agents.supervisor import supervisor_agent
from src.core.audit import audit_log
from src.core.config import settings
from src.rag.hybrid_retriever import (HEURISTIC_NAME, CrossEncoderReranker, HeuristicReranker, HybridRetriever, build_reranker, hybrid_retriever)
from src.rag.vector_store import vector_store

Q = "How do I activate international roaming and what does it cost?"


def test_results_name_the_heuristic_and_the_tfidf_dense_model_and_index_version():
    res = hybrid_retriever.retrieve(Q, top_k=3)
    assert res and all(r.rerank_method == HEURISTIC_NAME and r.dense_model.startswith("tfidf") for r in res)
    assert all(len(r.index_version) == 12 for r in res) and len({r.index_version for r in res}) == 1
    assert "cross" not in HEURISTIC_NAME and "neural" not in HEURISTIC_NAME


def test_no_code_doc_or_ui_still_claims_a_neural_cross_encoder_by_default():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[2]
    for rel in ("src/frontend/static/js/app.js", "src/api/routes/rag.py", "docs/index.html"):
        text = (root / rel).read_text().lower()
        assert "cross-encoder neural" not in text and "neural reranking" not in text, rel


class ReverseReranker:
    """A stand-in model that prefers exactly the opposite ordering to the heuristic."""
    name = "cross_encoder:test-reverse"

    def score(self, query, candidates):
        base = HeuristicReranker().score(query, candidates)
        return [1.0 - b for b in base]


def test_a_configured_reranker_changes_the_ranking_and_is_named():
    r = HybridRetriever()
    base = [x.chunk_id for x in r.retrieve(Q, top_k=8)]
    r.set_reranker(ReverseReranker())
    out = r.retrieve(Q, top_k=8)
    assert [x.chunk_id for x in out] != base and all(x.rerank_method == "cross_encoder:test-reverse" for x in out)
    assert all(0.0 <= x.rerank_score <= 1.0 for x in out)


class Broken:
    name = "cross_encoder:broken"

    def score(self, query, candidates):
        raise RuntimeError("model server down")


class Malformed:
    name = "cross_encoder:malformed"

    def score(self, query, candidates):
        return [float("nan")] * len(candidates)


@pytest.mark.parametrize("bad", [Broken(), Malformed()])
def test_reranker_failure_falls_back_to_the_heuristic_and_says_so(bad):
    r = HybridRetriever()
    expected = [x.chunk_id for x in r.retrieve(Q, top_k=8)]
    r.set_reranker(bad)
    out = r.retrieve(Q, top_k=8)
    assert [x.chunk_id for x in out] == expected
    assert all(x.rerank_method.startswith(f"{HEURISTIC_NAME}(fallback_from:{bad.name})") for x in out)
    assert r.reranker_failures == 1


def test_cross_encoder_wrapper_contract_with_a_stubbed_model(monkeypatch):
    """The real model is not run here; this pins how the wrapper calls it and maps scores to [0, 1]."""
    calls = {}

    class FakeCE:
        def __init__(self, model_id):
            calls["id"] = model_id

        def predict(self, pairs):
            calls["pairs"] = pairs
            return [(-5.0 if i else 5.0) for i, _ in enumerate(pairs)]

    monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(CrossEncoder=FakeCE))
    ce = CrossEncoderReranker("acme/telecom-ce-v1")
    chunks = vector_store.chunks[:3]
    scores = ce.score("roaming", [(c, 0.01) for c in chunks])
    assert calls["id"] == "acme/telecom-ce-v1" and len(calls["pairs"]) == 3 and calls["pairs"][0][0] == "roaming"
    assert scores[0] > 0.99 and scores[1] < 0.01 and ce.name == "cross_encoder:acme/telecom-ce-v1"


def test_missing_cross_encoder_package_degrades_to_the_heuristic(monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)           # import raises ImportError
    assert isinstance(build_reranker("acme/whatever"), HeuristicReranker)
    assert isinstance(build_reranker(None), HeuristicReranker)


def test_index_version_changes_when_the_corpus_changes(monkeypatch):
    before = hybrid_retriever.index_version
    changed = [c.model_copy(update={"content": c.content + " (revised tariff)"}) if i == 0 else c for i, c in enumerate(vector_store.chunks)]
    monkeypatch.setattr(vector_store, "chunks", changed)
    assert hybrid_retriever.index_version != before


def test_unanswerable_question_is_not_answered_from_weak_evidence():
    res = supervisor_agent.process_turn("What is the airspeed velocity of an unladen swallow?", "SUB-773019", session_id="rag-abstain")
    assert "couldn't find verified information" in res.final_response.lower() or res.escalated_to_human
    assert res.sources == []


def test_every_turn_records_the_retrieval_provenance_in_the_audit_trail():
    supervisor_agent.process_turn("What is the data roaming policy for international travel?", "SUB-773019", session_id="rag-audit")
    rec = audit_log.query(event_type="RAG_RETRIEVAL", session_id="rag-audit")[-1]
    assert rec.details["reranker"] == HEURISTIC_NAME and rec.details["index_version"] == hybrid_retriever.index_version
    assert rec.details["threshold"] == settings.rag_relevance_threshold and isinstance(rec.details["docs"], list)
