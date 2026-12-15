# Retrieval: what each tier is, and what has not been measured

## Tiers (as built)

| Tier | Implementation | Not |
|---|---|---|
| Vector | TF-IDF, 1-2 grams, 1024 features, exact cosine (`src/rag/vector_store.py`) | a learned semantic embedding model, or an ANN index |
| Lexical | BM25 | |
| Graph | networkx traversal over the network topology | |
| Fusion | Reciprocal Rank Fusion, tier weights adjustable per intent | |
| Re-scorer | `heuristic_rrf_lexical_v1`: `min(0.99, rrf * 25 + min(0.35, 0.08 * query-word overlap))` | a cross-encoder or any neural model |

Every `RetrievalResult` carries `rerank_method`, `dense_model` and `index_version` (a 12-character hash of all chunk ids and text, so it changes
whenever the knowledge base changes). Each turn writes a `RAG_RETRIEVAL` audit record with the re-scorer, index version, top score, threshold and
the document and chunk ids used, so an answer can be traced to the index and method that produced it.

## Abstention

`rerank_score` is compared with `RAG_RELEVANCE_THRESHOLD` (default 0.70). Below it the agent answers that it has no verified information rather than
answering from weak evidence. The 0.70 default was chosen for the heuristic score; it has not been calibrated against labelled questions.

## Plugging in a cross-encoder

Set `RAG_CROSS_ENCODER_MODEL` to a `sentence-transformers` CrossEncoder id and install `sentence-transformers`. Behaviour:

- Scores are the sigmoid of the model output, in [0, 1]. At most 30 candidates are scored; the rest sort last.
- If the package or model cannot be loaded, or a call raises or returns malformed scores, the heuristic is used and the result's `rerank_method` reads
  `heuristic_rrf_lexical_v1(fallback_from:cross_encoder:<id>)`. `HybridRetriever.reranker_failures` counts these.
- **Recalibrate `RAG_RELEVANCE_THRESHOLD` before enabling it.** Sigmoid logits are not on the same scale as the heuristic.
- Tests exercise the wrapper with a stubbed model only. No real cross-encoder has been run or evaluated in this repository.

## Open: a measured relevance claim

Issue #8 also asks for a labelled relevance set and a before/after comparison. That needs questions and judgements written by someone who knows the
approved telecom content, so it is not included. Until it exists, no precision, recall or answer-quality figure should be quoted for retrieval.
