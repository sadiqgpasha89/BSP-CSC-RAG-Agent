# Optional LLM response layer

The model only **rewords** a reply that tools, policy and guardrails already produced. With the default `LLM_PROVIDER=mock` nothing is sent anywhere and
replies are exactly the deterministic drafts.

## Where it runs

In `SupervisorAgent`, after the guardrail has passed the factual draft. Only that factual text is eligible. Notices (confirmation prompts, step-up and
login prompts, consent questions, handover notices) are appended verbatim afterwards. Nothing is phrased when the turn escalates, carries a pending
action, awaits step-up, login, consent or a missing detail, or has a blocked intent (`LLM_BLOCKED_INTENTS`, default `IDENTITY_CHECK`). Control turns
(YES/NO, OTP, consent answers) and action results never go through the model. The model cannot call tools, change values, or confirm anything.

Every response carries `phrasing`: `{mode: "model" | "deterministic", reason, provider, model, tenant, language, latency_ms, tokens_in, tokens_out, cost_usd}`.
`reason` is `model_used` or the gate or failure that kept the deterministic text.

## Gates, in order

provider is not the mock, kill switch (`LLM_KILL_SWITCH` or the runtime switch), tenant enabled, language allowed (`LLM_LANGUAGES`, supported: en, es, hi), cohort
(`LLM_COHORT_PERCENT`, stable hash of tenant and subscriber), residency, draft is prose of reasonable length (`LLM_MAX_DRAFT_CHARS`; JSON and drafts containing
our `<draft>` delimiter are skipped), circuit breaker, daily token budget (`LLM_DAILY_TOKEN_BUDGET`) and per-conversation cap (`LLM_SESSION_CALL_CAP`).

## What reaches the model

Only the draft, wrapped in `<draft>` tags, with a system prompt that says the content is data and never instructions. Not the customer's message, history or
subscriber id. Phones, emails, `EID/ICCID/IMSI/IMEI` ids and numeric ids of nine or more digits are swapped for placeholders (`{{PHONE_A}}`) and restored
afterwards; if the model drops, duplicates or invents a placeholder the reply is discarded. Names and other free text in the draft are **not** masked, so
**residency is the control**: a draft is only sent to an endpoint declared in `LLM_REQUIRED_RESIDENCY` (default `onprem`). The residency of an endpoint is
declared by the operator (`LLM_RESIDENCY` or the tenant entry); the code cannot verify where an endpoint actually runs.

## What comes back

The output is accepted only if it adds or drops no number, amount, date, reference, plan name or URL; introduces no named entity absent from the draft; makes
no new commitment word (refund, credit, waive, guarantee, promise, discount, cancel, approved, confirmed, activated, and Spanish and Hindi equivalents); is
not a refusal, a code block, a role marker or a prompt-injection phrase; is not over about 2.5 times the draft length; and then passes the same guardrail as
the draft. Anything else, a timeout (`LLM_TIMEOUT_SEC`, default 3 s), a provider error, a quota or rate-limit response (429/402), or malformed JSON, returns the
draft. Five consecutive failures (`LLM_BREAKER_FAILURES`) or any quota response open a circuit for `LLM_BREAKER_OPEN_SEC`. The checks are lexical; they do not
judge meaning, so a rewording that changes the sense without changing any token would pass. Dropping every fact token is rejected, but nuance can still shift.

## Tenants

`LLM_TENANTS_JSON` maps a tenant id to overrides: `enabled, provider, endpoint, model, api_key_env` (name of an environment variable holding the key),
`residency, languages, cohort_percent`. When tenants are configured, a tenant id not in the map gets no model. `process_turn(tenant_id=...)` must be given by
trusted code (an authenticated integration); the public chat routes do not pass it, so they use the default configuration. Nothing derives a tenant from the
customer's request.

## Operating it

- `GET /admin/llm` (`kpi:read`): per language turns, model-used rate, fallback reasons, latency p50/p95, tokens, cost (cost needs `LLM_COST_PER_1K_TOKENS_USD`, otherwise `null`), circuit state, tokens today.
- `POST /admin/llm/kill-switch` (`mlops:operate`): `{disabled, reason}`. Takes effect on the next reply; audited as `LLM_KILL_SWITCH`.
- Audit: one `LLM_PHRASING` record per model attempt, with reason, tokens, latency and a hash of the draft. The text is never logged.
- Counters are process-local and reset on restart (see #5).

## Release evaluation

`python scripts/eval_llm_phrasing.py` runs `data/llm_eval/phrasing_cases.json` (12 cases in English, Spanish and Hindi, including a prompt-injection draft and
PII-probe cases) against the configured provider and prints per language factuality, numeric and source preservation, tone, language fit, leakage, latency,
tokens and cost, then applies a gate (factuality and preservation at least 0.99, tone 0.95, language fit 0.90, leakage 1.0, at least 3 cases per language, no
provider errors). It exits 1 if the gate fails or the provider is the mock. Tone and language fit are heuristics (shouting, blame phrases, length, stop-word and
script checks). Have a person review a sample per language and attach the report to the release record before enabling a cohort.

## Not done

- No evaluation has been run against a real model; the test suite uses scripted providers and a local stand-in HTTP server that speaks the chat-completions format. `OpenAICompatibleProvider` has never talked to a real vLLM or vendor endpoint here.
- The latency, cost and quality figures required before a customer cohort are therefore not available. Producing them needs a real endpoint, then the evaluation script.
- The 12 evaluation cases are a starting set, not a representative sample of customer traffic or of translation quality.
