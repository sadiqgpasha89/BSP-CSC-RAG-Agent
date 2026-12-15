# Knowledge-source lifecycle: operator guide and runbook

Everything the agent can quote comes from a registered **source** (a named set of documents). Content changes only through a **change request** that a
second person approves. Approval builds a complete new index off to the side, validates it and swaps it in. If anything fails, the old index keeps serving.

## Roles (`docs/OPERATOR_IDENTITY.md`)

| Role | May |
|---|---|
| `knowledge_editor` | read; propose a new source, a new version, a retirement or a deletion |
| `knowledge_approver` | read; approve or reject requests; roll the index back; record a review; trigger refresh. Cannot propose |
| `platform_admin` | read; trigger refresh (the scheduler's identity) |
| `auditor` | read |

The person who raised a request can never approve it, whatever role they hold. Identity is the bearer token; a name in a request body is ignored.

## API (`/api/v1/admin/knowledge`)

| Call | Permission | Purpose |
|---|---|---|
| `POST /sources` | propose | New source: `source_id`, `owner`, `source_type` (tariff, policy, faq, sop, device, other), `uri`, `jurisdiction`, `product_scope`, `language`, `review_interval_days`, `documents`, optional `effective_from`/`effective_to`, `reason` |
| `POST /sources/{id}/versions` | propose | New version of the whole document set, optional effective dates, `reason` |
| `POST /sources/{id}/retire`, `/delete` | propose | Request withdrawal (`reason` required) |
| `GET /requests?status=pending` | read | Open requests |
| `POST /requests/{id}/approve` or `/reject` | approve | Decide. Approval builds, validates and activates in one step |
| `POST /sources/{id}/review` | approve | Record that the source was checked and is still correct |
| `GET /sources`, `/sources/{id}`, `/index`, `/stale` | read | Registry, active index and history, tombstones, stale report |
| `POST /index/rollback` | approve | Return to the previous index |
| `POST /index/refresh` | refresh | Move the index to what is effective today; emit stale-source alerts |

There is no operator web page yet; the API is the interface.

## Behaviour you can rely on

- **Updating a tariff or policy.** The new version is served from its `effective_from` (default: the day it is approved). The previous version's window is
  closed the day before, so it is never served outside its period. A future start date is validated on approval as the index will look on that day and takes
  effect on the first query that day (or at the next refresh).
- **Overlaps.** A version cannot start before an already-approved later one. Two different documents for the same non-legacy plan cannot be valid on the same
  day. The same document id cannot be in two active sources. Each is refused at approval and the index is untouched.
- **Document validity.** A document's own `valid_from`/`valid_to` is checked at query time; expired or not-yet-valid documents are not retrieved.
  Grandfathered (legacy) terms are exempt: they apply to those subscribers by contract and are isolated by the plan filter.
- **Duplicates.** Resubmitting the active content (same checksum) is rejected; so is a second identical pending version, and a second open change to one source.
- **Retire.** Removed from every tier at once; the content stays in the registry for the record and is never served. A retired source takes no new versions.
- **Delete.** Removed from every tier at once, the stored content is cleared, and a tombstone (document ids, plan codes, checksums, who requested, who
  approved, reason, which index removed it) is kept. A deleted source id cannot be reused and its document ids cannot return in any other source.
- **Graph tier.** A plan whose tariff source is retired, deleted or not yet effective is not served by GraphRAG either.
- **Failed builds.** Any chunking error, empty result, duplicate, overlap, resurrection of deleted content, or failed smoke test (each source must be findable by
  its own title in the new BM25 and vector indexes) leaves the previous index live, marks the version `failed_validation`, the request `failed`, and writes
  `KB_INDEX_ACTIVATION_FAILED`. `/health` shows `knowledge_last_activation_error`.
- **Atomic swap.** Tiers are built off to the side; retrieval holds a lock while reading all tiers and the swap takes the same lock, so a query sees one index.
- **Rollback.** Returns to the previous index. Versions it undoes are marked `rolled_back` and are not re-published by a refresh. It drops any source
  retired or deleted since, so withdrawn content never comes back. The last 10 activations are kept.
- **Caches.** This codebase has no retrieval or answer cache, so there is nothing to invalidate. Every result carries `index_version`; a cache added later
  must include it in its key.

## Audit events

`KB_VERSION_PROPOSED`, `KB_CHANGE_REQUESTED`, `KB_CHANGE_DECIDED` (APPROVED, REJECTED, SELF_APPROVAL_DENIED), `KB_INDEX_ACTIVATED`,
`KB_INDEX_ACTIVATION_FAILED`, `KB_SOURCE_REVIEWED`, `KB_STALE_SOURCES`. Each names the actor, source, version and reason.

## Refresh schedule and alerts

Call `POST /index/refresh` daily (cron, Cloud Scheduler) with a `platform_admin` token. It activates anything that has become effective and writes
`KB_STALE_SOURCES` when a source is **never_reviewed**, **review_overdue** (past `review_interval_days`, default 90), **expires_soon** (within
`KNOWLEDGE_EXPIRY_WARNING_DAYS`, default 30), **contains_expired_documents**, or has **no_owner**. Alert on that audit event, or poll `GET /stale` or
`/health` (`knowledge_stale_sources`). The baseline files loaded at startup are registered with owner `unassigned` and show up here until someone owns them.

## Procedures

**Publish a price change.** Editor: `POST /sources/{id}/versions` with the full new document list, `effective_from`, and a reason that cites the approved price
book. Approver (a different person): compare, then `POST /requests/{id}/approve`. Confirm `/index` shows the new `index_id` and kind `publish`.

**Withdraw something that must not be quoted.** Editor: `POST /sources/{id}/delete`. Approver: approve. Check `/index` tombstones and that a query for it
returns nothing. Use *retire* instead if the content must be kept for evidence.

**A bad publish.** Approver: `POST /index/rollback` with the reason. Then fix and propose a new version; rolled-back versions are not reused.

**An approval returns 409.** Read the message (overlap, duplicate id, empty build...). The live index was not touched. Fix the submission and propose again.

## Limits

- The registry is held in process memory. Set `KNOWLEDGE_REGISTRY_PATH` to persist it to one JSON file (written atomically and reloaded at startup). That is
  correct for one instance only; several instances would each hold their own copy until durable shared state exists (#5). Without it, every approved
  change is lost on restart and the files in `data/knowledge_base` come back.
- Source URIs and checksums record where content came from; nothing fetches the original or checks it automatically.
- `KNOWLEDGE_AS_OF` freezes the knowledge clock for tests. Never set it in a deployment; `/health` reports `knowledge_clock_overridden`.
