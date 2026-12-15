# Operator identity, roles and emergency access

> **Status.** Named operators, roles, revocation, separation of duties and audit attribution are implemented and tested. **No enterprise
> identity provider has been connected or tested.** The token verifier is a small interface (`OperatorVerifier`); the shipped
> `LocalTokenVerifier` checks HMAC-signed tokens and is meant for sandbox and for a token-exchange service that sits behind your IdP.

## Who is acting

Every privileged route reads `Authorization: Bearer <operator token>` (preferred) or, for emergencies only, `X-API-Key`. The token names one
principal, one role, an organisation and the assurance the issuer asserts (`aal`). The server derives the actor from it. **Request bodies carry no
operator or actor field**: a name sent there is ignored and never recorded.

| Role | May | May not |
|---|---|---|
| `care_agent` | see the handover queue, claim, reply, resolve | approve, change policy, read audit |
| `supervisor` | all of care_agent; approve/reject human-approval actions; read policy, KPIs; send outage notices | change policy |
| `policy_admin` | change policy and agent permissions; read policy, KPIs, audit | approve customer actions |
| `auditor` | read audit (and verify the chain), approvals, policy, KPIs, queue | execute anything |
| `platform_admin` | network and MLOps operations, subscriber list, revoke/reinstate operators, read audit/policy, read knowledge sources, trigger knowledge refresh | approve customer actions, change policy |
| `knowledge_editor` | read and propose knowledge sources, versions, retirements, deletions | approve them, change the live index |
| `knowledge_approver` | approve/reject knowledge changes, roll the index back, record reviews, trigger refresh | propose changes |
| `integration` | channel integrations (voice, contact-centre back ends) | everything else |
| `break_glass` (shared `ADMIN_API_KEY`) | queue, network/MLOps, audit read, operator revocation, channels | approvals, policy changes |

Permissions are in `src/core/operators.py` (`ROLE_PERMISSIONS`). Development with no `ADMIN_API_KEY` keeps the demo console open as `dev-operator`.

## Separation of duties

* Role separation as above: the people who change policy cannot approve actions and the other way round; auditors cannot execute.
* Four eyes on high-risk actions (SIM, eSIM, number port): an operator who claimed the customer's handover in that session cannot approve that
  customer's high-risk action. Another supervisor must. The attempt is audited (`BLOCKED_SELF_APPROVAL`).

## Audit

Approvals, rejections and policy changes record `principal_id`, `role`, `org`, `assurance`, `via` and token id, plus for approvals the action id,
argument hash and summary. Each mutating operator call also writes `OPERATOR_ACCESS / AUTHORIZED` and refusals `FORBIDDEN`. Review: query
`/admin/audit?event_type=OPERATOR_ACCESS` and `POLICY_CHANGE`, and verify the chain with `/admin/audit/verify`.

## Revocation

`POST /admin/operators/{principal_id}/revoke` (platform_admin) blocks that person at the next request, including tokens they already hold and
any issued later, and nobody else's credentials change. `.../reinstate` undoes it. Revocation lives in process memory: a restart forgets it,
so keep token lifetimes short (capped at 12 h) until durable shared state exists (issue #5).

## Emergency access (break glass)

`ADMIN_API_KEY` remains as a narrow credential: no approvals or policy changes; every request is audited (`BREAK_GLASS_USED` with client address).
Set `BREAK_GLASS_ENABLED=false` once named tokens are in use, or `BREAK_GLASS_EXPIRES_AT=<unix time>` so the key stops working on a date. Rotate the secret after each use.

## Identity provider setup (to do per deployment)

1. Create an application in the IdP; require MFA for operator sign-in.
2. Map IdP groups to the roles above (one role per person; a person needing two roles is a design smell for the duties split).
3. Put a token-exchange service between the IdP and this API that mints `op1` tokens (`scripts/issue_operator_token.py` shows the format) with the person's
   stable id as `sub` and the IdP's authentication-context claim as `aal`, **or** implement `OperatorVerifier` for your IdP's JWTs and register it with
   `operator_directory.set_verifier(...)`. Verify signature, issuer, audience, expiry and `nbf`; refuse unknown roles.
4. Set `OPERATOR_TOKEN_SECRET` (random, >= 32 characters) separately from `SECRET_KEY`.
