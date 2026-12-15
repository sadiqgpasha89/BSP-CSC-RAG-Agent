"""Shared FastAPI dependencies (operator authentication)."""

import hmac
from typing import Optional

from fastapi import Header, HTTPException, status

from src.core.config import settings
from src.core.security import security_service


def require_operator(x_api_key: Optional[str] = Header(default=None)) -> None:
    """Gate privileged / state-changing endpoints (OSS resets, HITL resolution, self-healing, PII-bearing queues).

    * Development: open, so the demo console works without credentials.
    * Any other environment: ``X-API-Key`` must match ``ADMIN_API_KEY`` (constant-time comparison). Settings
      validation guarantees the key is configured outside development, so the check can never fail open.
    """
    if settings.is_development and not settings.admin_api_key:
        return
    expected = settings.admin_api_key or ""
    if not x_api_key or not expected or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Operator credentials required")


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
