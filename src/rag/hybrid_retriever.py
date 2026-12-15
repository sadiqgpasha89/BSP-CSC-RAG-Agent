"""4-tier hybrid RAG engine: TF-IDF vectors + BM25 + GraphRAG, fused with Reciprocal Rank Fusion (RRF), then re-scored.

What this is and is not (see docs/RAG.md):
* The "dense" tier is a TF-IDF (1-2 gram) vector space, not a learned semantic embedding model.
* The default re-scorer is a deterministic heuristic (``heuristic_rrf_lexical_v1``: RRF score plus a capped lexical-overlap boost). It is NOT a
  cross-encoder and does no query-document neural inference.
* A real cross-encoder can be plugged in (``RAG_CROSS_ENCODER_MODEL``); if it is missing or fails at call time the heuristic is used and the
  result says so. No cross-encoder has been evaluated against a labelled telecom relevance set in this repository.
Every result carries the re-scorer, dense model and index version that produced it.
"""

import hashlib
import math
from typing import Dict, List, Any, Optional, Protocol, Tuple
from pydantic import BaseModel, Field
from src.core.config import settings
from src.data_engineering.ingestion_pipeline import KnowledgeChunk
from src.knowledge.lifecycle import index_manager, today as knowledge_today
from src.rag.vector_store import vector_store
from src.rag.bm25_engine import bm25_engine
from src.rag.graph_store import graph_retriever
from src.rag.temporal_filter import temporal_filter_engine
from src.core.logging import get_logger

logger = get_logger(__name__)


HEURISTIC_NAME = "heuristic_rrf_lexical_v1"
DENSE_MODEL_NAME = "tfidf_1-2gram_1024"


class RetrievalResult(BaseModel):
    chunk_id: str
    doc_id: str
    title: str
    category: str
    content: str
    rrf_score: float
    rerank_score: float                       # in [0, 1]; a heuristic score unless ``rerank_method`` names a cross-encoder
    retrieval_sources: List[str]
    metadata: Dict[str, Any] = Field(default_factory=dict)
    rerank_method: str = "heuristic_rrf_lexical_v1"
    dense_model: str = DENSE_MODEL_NAME
    index_version: str = ""



class Reranker(Protocol):
    name: str

    def score(self, query: str, candidates: List[Tuple[KnowledgeChunk, float]]) -> List[float]:
        """One score in [0, 1] per (chunk, rrf_score) candidate, in order."""
        ...


class HeuristicReranker:
    """Deterministic re-scoring: RRF score plus a capped lexical-overlap boost. Not a neural model."""
    name = HEURISTIC_NAME

    def score(self, query: str, candidates: List[Tuple[KnowledgeChunk, float]]) -> List[float]:
        query_words = set(query.lower().split())
        out: List[float] = []
        for chunk, rrf_val in candidates:
            content_lower = chunk.content.lower()
            overlap = sum(1 for w in query_words if len(w) > 2 and w in content_lower)
            out.append(min(0.99, (rrf_val * 25.0) + min(0.35, overlap * 0.08)))
        return out


class CrossEncoderReranker:
    """Query-document cross-encoder (``sentence-transformers`` CrossEncoder). Optional dependency; loaded lazily.

    Unverified here: no model has been run in this repository's tests or evaluated on telecom data. Raw logits are squashed with a sigmoid, so
    ``RAG_RELEVANCE_THRESHOLD`` must be recalibrated before enabling it.
    """

    def __init__(self, model_id: str, max_candidates: int = 30):
        from sentence_transformers import CrossEncoder       # noqa: PLC0415  (optional dependency)
        self.model_id = model_id
        self.max_candidates = max_candidates
        self._model = CrossEncoder(model_id)
        self.name = f"cross_encoder:{model_id}"

    def score(self, query: str, candidates: List[Tuple[KnowledgeChunk, float]]) -> List[float]:
        pairs = [(query, f"{c.title}. {c.content}") for c, _ in candidates[: self.max_candidates]]
        raw = [float(x) for x in self._model.predict(pairs)]
        scores = [1.0 / (1.0 + math.exp(-x)) for x in raw]
        return scores + [0.0] * (len(candidates) - len(scores))     # candidates beyond the cap are not scored: they sort last


def build_reranker(model_id: Optional[str]) -> Reranker:
    """The configured cross-encoder, or the heuristic if none is configured or it cannot be loaded."""
    if not model_id:
        return HeuristicReranker()
    try:
        return CrossEncoderReranker(model_id)
    except Exception as exc:                                  # missing package, unknown model, offline ...
        logger.error("Cross-encoder could not be loaded; using the heuristic re-scorer", model=model_id, error=repr(exc))
        return HeuristicReranker()


class HybridRetriever:
    """TF-IDF vectors, BM25, GraphRAG, RRF fusion and a pluggable re-scorer (heuristic by default)."""

    def __init__(self, k_rrf: int = 60, reranker: Optional[Reranker] = None):
        self.k_rrf = k_rrf
        self.reranker: Reranker = reranker or build_reranker(settings.rag_cross_encoder_model)
        self._heuristic = HeuristicReranker()
        self.reranker_failures = 0
        self._ver_key: Optional[Tuple[int, int]] = None
        self._ver: str = ""
        # Dynamic weights can be updated via MLOps self-healing loop
        self.dense_weight: float = 1.0
        self.bm25_weight: float = 1.0
        self.graph_weight: float = 1.0

    @property
    def index_version(self) -> str:
        """Stable id of the indexed corpus: changes whenever any chunk id or text changes (so a result can be traced to the index that served it)."""
        key = (id(vector_store.chunks), len(vector_store.chunks))
        if key != self._ver_key:
            h = hashlib.sha256()
            for c in sorted(vector_store.chunks, key=lambda x: x.chunk_id):
                h.update(c.chunk_id.encode()); h.update(b"\0"); h.update(c.content.encode()); h.update(b"\0")
            self._ver, self._ver_key = h.hexdigest()[:12], key
        return self._ver

    def set_reranker(self, reranker: Optional[Reranker]) -> None:
        self.reranker = reranker or HeuristicReranker()

    def set_dynamic_weights(self, dense_w: float, bm25_w: float, graph_w: float) -> None:
        """Dynamically rebalance retrieval source contributions during concept or vocabulary drift."""
        self.dense_weight = dense_w
        self.bm25_weight = bm25_w
        self.graph_weight = graph_w
        logger.info("Hybrid retriever weights rebalanced", dense=dense_w, bm25=bm25_w, graph=graph_w)

    def retrieve(
        self,
        query: str,
        subscriber_plan_code: Optional[str] = None,
        top_k: int = 5,
        metadata_filters: Optional[Dict[str, Any]] = None,
    ) -> List[RetrievalResult]:
        """Execute 4-tier hybrid retrieval with temporal contract isolation. ``metadata_filters`` (language, jurisdiction, product_scope ...) narrow further."""
        index_manager.ensure_current()
        # 1. Temporal Metadata Filtering: contract/plan isolation plus the document's own validity window as of the knowledge clock
        filters = dict(temporal_filter_engine.build_filters(subscriber_plan_code=subscriber_plan_code, query=query) or {})
        filters.update(metadata_filters or {})
        filters["as_of"] = knowledge_today().isoformat()

        # 2. Tier retrievals, read against one consistent index (an activation swaps all tiers under the same lock)
        with index_manager.read_lock():
            dense_results = vector_store.search(query=query, top_k=15, metadata_filters=filters)
            bm25_results = bm25_engine.search(query=query, top_k=15, metadata_filters=filters)
            graph_results = graph_retriever.search_relational_context(query=query, top_k=5, metadata_filters=filters)

        # 3. Reciprocal Rank Fusion (RRF)
        # RRF(d) = sum( weight_m / (k + rank_m(d)) )
        rrf_scores: Dict[str, float] = {}
        chunk_map: Dict[str, KnowledgeChunk] = {}
        sources_map: Dict[str, List[str]] = {}

        # Dense
        for rank, (chunk, _) in enumerate(dense_results, start=1):
            cid = chunk.chunk_id
            chunk_map[cid] = chunk
            sources_map.setdefault(cid, []).append("dense_vector")
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (self.dense_weight / (self.k_rrf + rank))

        # BM25
        for rank, (chunk, _) in enumerate(bm25_results, start=1):
            cid = chunk.chunk_id
            chunk_map[cid] = chunk
            if "bm25_lexical" not in sources_map.setdefault(cid, []):
                sources_map[cid].append("bm25_lexical")
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (self.bm25_weight / (self.k_rrf + rank))

        # GraphRAG
        for rank, (chunk, _) in enumerate(graph_results, start=1):
            cid = chunk.chunk_id
            chunk_map[cid] = chunk
            if "graph_rag" not in sources_map.setdefault(cid, []):
                sources_map[cid].append("graph_rag")
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (self.graph_weight / (self.k_rrf + rank))

        if not chunk_map:
            logger.warning("No chunks retrieved across any hybrid tier", query=query)
            return []

        # 4. Re-score. The default is a deterministic heuristic, not a neural model; a configured cross-encoder that fails falls back to it.
        ids = list(rrf_scores)
        candidates = [(chunk_map[cid], rrf_scores[cid]) for cid in ids]
        method = self.reranker.name
        try:
            scores = self.reranker.score(query, candidates)
            if len(scores) != len(candidates) or any(not isinstance(x, (int, float)) or x != x for x in scores):
                raise ValueError("re-scorer returned a malformed result")
        except Exception as exc:
            self.reranker_failures += 1
            logger.error("Re-scorer failed; using the heuristic", reranker=method, error=repr(exc))
            scores, method = self._heuristic.score(query, candidates), f"{HEURISTIC_NAME}(fallback_from:{method})"
        version = self.index_version
        reranked: List[RetrievalResult] = []
        for cid, rerank_val in zip(ids, scores):
            chunk = chunk_map[cid]
            reranked.append(
                RetrievalResult(
                    chunk_id=chunk.chunk_id,
                    doc_id=chunk.doc_id,
                    title=chunk.title,
                    category=chunk.category,
                    content=chunk.content,
                    rrf_score=round(rrf_scores[cid], 6),
                    rerank_score=round(max(0.0, min(1.0, float(rerank_val))), 4),
                    retrieval_sources=sources_map[cid],
                    metadata=chunk.raw_metadata,
                    rerank_method=method,
                    index_version=version,
                )
            )

        reranked.sort(key=lambda r: r.rerank_score, reverse=True)
        top_results = reranked[:top_k]

        logger.debug("Hybrid retrieval completed", top_count=len(top_results), top_score=top_results[0].rerank_score if top_results else 0.0)
        return top_results


hybrid_retriever = HybridRetriever()
