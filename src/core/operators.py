"""Named operator identity, roles and revocation for every privileged route.

Operators authenticate with a signed bearer token naming exactly one principal (``sub``), one role and an organisation. The actor recorded in
audit trails, approvals and policy changes is always taken from that validated principal, never from a request body.

Token source: an enterprise identity provider (OIDC) maps its subject/groups to ``sub``/``role`` and either issues these tokens through a
token-exchange service or is verified by a different ``OperatorVerifier`` registered with ``set_verifier`` (the interface is deliberately
small: ``verify(token) -> Principal | None``). This repository ships the local HMAC verifier used in tests and sandbox deployments; no real
identity provider has been connected or tested here (see docs/OPERATOR_IDENTITY.md).

Revocation is per principal (or per token id) and takes effect on the next request without rotating anyone else's credentials. State is
process-local until durable shared state exists (issue #5): a restart forgets revocations, so keep token lifetimes short.
"""

import base64
import hashlib
import hmac
import json
import threading
import time
import uuid
from typing import Dict, FrozenSet, Optional, Protocol

from pydantic import BaseModel

from src.core.audit import audit_log
from src.core.config import settings

TOKEN_PREFIX = "op1"
MAX_TOKEN_TTL_SEC = 12 * 3600

# ------------------------------------------------------------------------------------------ roles and permissions
P_QUEUE_READ, P_QUEUE_WORK, P_QUEUE_RESOLVE = "queue:read", "queue:work", "queue:resolve"
P_APPROVAL_READ, P_APPROVAL_DECIDE = "approval:read", "approval:decide"
P_POLICY_READ, P_POLICY_WRITE = "policy:read", "policy:write"
P_AUDIT_READ, P_KPI_READ = "audit:read", "kpi:read"
P_NETWORK_OPERATE, P_MLOPS_OPERATE, P_OUTAGE_NOTIFY = "network:operate", "mlops:operate", "outage:notify"
P_SUBSCRIBERS_READ, P_OPERATORS_MANAGE, P_CHANNEL_INTEGRATE = "subscribers:read", "operators:manage", "channel:integrate"
P_KNOWLEDGE_READ, P_KNOWLEDGE_PROPOSE, P_KNOWLEDGE_APPROVE, P_KNOWLEDGE_REFRESH = "knowledge:read", "knowledge:propose", "knowledge:approve", "knowledge:refresh"

ROLE_PERMISSIONS: Dict[str, FrozenSet[str]] = {
    # takes over conversations; cannot decide approvals, change policy or read the audit trail
    "care_agent": frozenset({P_QUEUE_READ, P_QUEUE_WORK, P_QUEUE_RESOLVE}),
    # approves human-approval actions (SIM/eSIM/port, over-limit offers/credits); cannot change policy
    "supervisor": frozenset({P_QUEUE_READ, P_QUEUE_WORK, P_QUEUE_RESOLVE, P_APPROVAL_READ, P_APPROVAL_DECIDE, P_POLICY_READ, P_KPI_READ, P_OUTAGE_NOTIFY}),
    # edits policy and agent permissions; cannot approve customer actions
    "policy_admin": frozenset({P_POLICY_READ, P_POLICY_WRITE, P_KPI_READ, P_AUDIT_READ}),
    # read-only: audit, approvals, policy, KPIs. Cannot execute anything
    "auditor": frozenset({P_AUDIT_READ, P_APPROVAL_READ, P_POLICY_READ, P_KPI_READ, P_QUEUE_READ, P_KNOWLEDGE_READ}),
    # runs the platform (network, MLOps, operator access); cannot approve customer actions or edit policy
    "platform_admin": frozenset({P_NETWORK_OPERATE, P_MLOPS_OPERATE, P_OUTAGE_NOTIFY, P_SUBSCRIBERS_READ, P_OPERATORS_MANAGE, P_KPI_READ, P_QUEUE_READ,
                                 P_AUDIT_READ, P_POLICY_READ, P_KNOWLEDGE_READ, P_KNOWLEDGE_REFRESH}),
    # proposes knowledge-source versions, retirements and deletions; cannot approve them (four-eyes) or change the live index
    "knowledge_editor": frozenset({P_KNOWLEDGE_READ, P_KNOWLEDGE_PROPOSE}),
    # approves/rejects knowledge changes, rolls the index back, records reviews and triggers refresh; cannot propose (a second person must)
    "knowledge_approver": frozenset({P_KNOWLEDGE_READ, P_KNOWLEDGE_APPROVE, P_KNOWLEDGE_REFRESH, P_AUDIT_READ}),
    # server-to-server (telephony, contact-centre desktop back end)
    "integration": frozenset({P_CHANNEL_INTEGRATE}),
    # emergency shared key: no approvals, no policy changes, no customer data lists; every use is audited
    "break_glass": frozenset({P_QUEUE_READ, P_QUEUE_WORK, P_NETWORK_OPERATE, P_MLOPS_OPERATE, P_AUDIT_READ, P_OPERATORS_MANAGE, P_CHANNEL_INTEGRATE,
                              P_POLICY_READ, P_KPI_READ}),
}
ROLE_PERMISSIONS["developer"] = frozenset(p for perms in ROLE_PERMISSIONS.values() for p in perms)     # development console only; never issued elsewhere
ROLES = tuple(r for r in ROLE_PERMISSIONS if r != "developer")


class Principal(BaseModel):
    principal_id: str
    role: str
    org: str = "default"
    assurance: str = "unknown"          # as asserted by the issuer (for example "mfa", "password", "break_glass", "development")
    via: str = "token"                  # token | break_glass | development
    token_id: Optional[str] = None

    def can(self, permission: str) -> bool:
        return permission in ROLE_PERMISSIONS.get(self.role, frozenset())

    def audit_details(self) -> Dict[str, str]:
        """What every privileged decision records about who made it."""
        return {"principal_id": self.principal_id, "role": self.role, "org": self.org, "assurance": self.assurance, "via": self.via,
                **({"token_id": self.token_id} if self.token_id else {})}


class OperatorVerifier(Protocol):
    def verify(self, token: str) -> Optional[Principal]: ...


# ------------------------------------------------------------------------------------------ local signed tokens
def _key() -> bytes:
    base = (settings.operator_token_secret or settings.secret_key).encode("utf-8")
    return hmac.new(base, b"bsp-operator-token-v1", hashlib.sha256).digest()      # domain-separated from customer session tokens


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_operator_token(principal_id: str, role: str, *, org: str = "default", assurance: str = "mfa", ttl_sec: int = 8 * 3600,
                         now: Optional[float] = None) -> str:
    if role not in ROLES:
        raise ValueError(f"Unknown operator role '{role}'")
    if not principal_id or len(principal_id) > 64 or not all(c.isalnum() or c in "-_.@" for c in principal_id):
        raise ValueError("principal_id must be 1-64 characters of letters, digits and -_.@")
    ttl = max(60, min(int(ttl_sec), MAX_TOKEN_TTL_SEC))
    iat = int(now if now is not None else time.time())
    claims = {"sub": principal_id, "role": role, "org": org, "aal": assurance, "jti": uuid.uuid4().hex[:16], "iat": iat, "exp": iat + ttl}
    body = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(_key(), f"{TOKEN_PREFIX}.{body}".encode("ascii"), hashlib.sha256).hexdigest()
    return f"{TOKEN_PREFIX}.{body}.{sig}"


class LocalTokenVerifier:
    def verify(self, token: str) -> Optional[Principal]:
        try:
            prefix, body, sig = token.split(".")
            if prefix != TOKEN_PREFIX or not hmac.compare_digest(sig, hmac.new(_key(), f"{prefix}.{body}".encode("ascii"), hashlib.sha256).hexdigest()):
                return None
            c = json.loads(_unb64(body))
            now = time.time()
            if c["exp"] <= now or c["iat"] > now + 60 or c["role"] not in ROLES:
                return None
            return Principal(principal_id=str(c["sub"]), role=c["role"], org=str(c.get("org", "default")), assurance=str(c.get("aal", "unknown")),
                             via="token", token_id=str(c.get("jti")))
        except Exception:
            return None


class OperatorDirectory:
    """Verifier registry plus revocation. One instance per process."""

    def __init__(self) -> None:
        self._verifier: OperatorVerifier = LocalTokenVerifier()
        self._lock = threading.RLock()
        self._revoked_principals: Dict[str, float] = {}
        self._revoked_tokens: set = set()

    def set_verifier(self, verifier: OperatorVerifier) -> None:
        self._verifier = verifier

    def authenticate(self, token: str) -> Optional[Principal]:
        p = self._verifier.verify(token)
        if p is None:
            return None
        with self._lock:
            if p.principal_id in self._revoked_principals or (p.token_id and p.token_id in self._revoked_tokens):
                return None
        return p

    def revoke(self, principal_id: str, *, by: Principal, reason: str = "") -> None:
        with self._lock:
            self._revoked_principals[principal_id] = time.time()
        audit_log.append("OPERATOR_ADMIN", f"revoke-{principal_id}", "operator:revoke", "REVOKED", actor=by.principal_id,
                         details={**by.audit_details(), "target": principal_id, "reason": reason[:200]})

    def reinstate(self, principal_id: str, *, by: Principal) -> bool:
        with self._lock:
            had = self._revoked_principals.pop(principal_id, None) is not None
        audit_log.append("OPERATOR_ADMIN", f"reinstate-{principal_id}", "operator:reinstate", "REINSTATED" if had else "NOT_REVOKED", actor=by.principal_id,
                         details={**by.audit_details(), "target": principal_id})
        return had

    def is_revoked(self, principal_id: str) -> bool:
        with self._lock:
            return principal_id in self._revoked_principals

    def reset(self) -> None:
        with self._lock:
            self._revoked_principals.clear()
            self._revoked_tokens.clear()
            self._verifier = LocalTokenVerifier()


operator_directory = OperatorDirectory()
