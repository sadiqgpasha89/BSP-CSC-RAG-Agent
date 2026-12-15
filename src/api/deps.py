"""Shared FastAPI dependencies (operator authentication)."""

import hmac
import time
import uuid
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request, status

from src.core.audit import audit_log
from src.core.config import settings
from src.core.operators import Principal, operator_directory
from src.core.security import security_service


def current_principal(request: Request, authorization: Optional[str] = Header(default=None), x_api_key: Optional[str] = Header(default=None)) -> Principal:
    """Authenticate the operator behind this request.

    * ``Authorization: Bearer <operator token>``: a named principal with one role (preferred; revocable per person).
    * ``X-API-Key``: the shared break-glass credential. Narrow ``break_glass`` role, can be disabled or expire, every use audited.
    * Development with no ``ADMIN_API_KEY`` configured: open as ``dev-operator`` so the demo console works.
    """
    token = _bearer(authorization)
    if token:
        p = operator_directory.authenticate(token)
        if p is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Operator credentials required", headers={"WWW-Authenticate": "Bearer"})
        return p
    if settings.is_development and not settings.admin_api_key:
        return Principal(principal_id="dev-operator", role="developer", assurance="development", via="development")
    expected = settings.admin_api_key or ""
    if (x_api_key and expected and hmac.compare_digest(x_api_key, expected) and settings.break_glass_enabled
            and (settings.break_glass_expires_at is None or time.time() < settings.break_glass_expires_at)):
        p = Principal(principal_id="break-glass", role="break_glass", assurance="shared_secret", via="break_glass")
        audit_log.append("OPERATOR_ACCESS", f"bg-{uuid.uuid4().hex[:8]}", f"{request.method} {request.url.path}", "BREAK_GLASS_USED", actor=p.principal_id,
                         details={**p.audit_details(), "client": request.client.host if request.client else "unknown"})
        return p
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Operator credentials required")


def require_permission(permission: str):
    """Dependency factory: the caller must be an authenticated operator whose role holds ``permission``. Returns the principal."""
    def dependency(request: Request, principal: Principal = Depends(current_principal)) -> Principal:
        if not principal.can(permission):
            audit_log.append("OPERATOR_ACCESS", f"deny-{uuid.uuid4().hex[:8]}", f"{request.method} {request.url.path}", "FORBIDDEN", actor=principal.principal_id,
                             details={**principal.audit_details(), "required": permission})
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Role '{principal.role}' may not perform this operation")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            audit_log.append("OPERATOR_ACCESS", f"op-{uuid.uuid4().hex[:8]}", f"{request.method} {request.url.path}", "AUTHORIZED", actor=principal.principal_id,
                             details={**principal.audit_details(), "permission": permission})
        return principal
    return dependency


def require_operator(principal: Principal = Depends(current_principal)) -> Principal:
    """Any authenticated operator (no particular permission). Prefer ``require_permission``."""
    return principal


def _bearer(authorization: Optional[str]) -> Optional[str]:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    return None


def authenticate_customer(subscriber_id: str, session_token: Optional[str] = None, authorization: Optional[str] = None) -> Optional[str]:
    """Bind a customer-facing request to a verified identity and return the token to use (None in development).

    Outside development a request must carry a valid, unexpired, correctly signed session token (``Authorization: Bearer`` or the
    ``session_token`` field) issued by the login flow, and the token's subscriber must be the one the request names. The body's
    ``subscriber_id`` is a claim, never proof: a missing/invalid/expired/future-dated token is 401 and a token for another subscriber
    is 403, with the same generic text whether or not the subscriber exists (no account enumeration).
    """
    token = _bearer(authorization) or session_token
    if settings.is_development:
        return token
    verified = security_service.verify_session_token(token) if token else None
    if not verified:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Customer sign-in required", headers={"WWW-Authenticate": "Bearer"})
    from src.data_engineering.synthetic_data_generator import data_generator   # local import: the data layer is optional for operator-only routes
    claimed = data_generator.get_subscriber(subscriber_id)
    if (claimed["subscriber_id"] if claimed else subscriber_id) != verified[0]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Token does not belong to this subscriber")
    return token
