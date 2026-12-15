"""Sliding-window rate limits for the customer-facing routes (login and chat).

Login already locks one subscriber after repeated failures; these limits additionally stop one client from sweeping many subscriber ids
(enumeration) or hammering the chat endpoint. State is process-local until the durable shared store lands (see IMPLEMENTATION_STATUS.md); limits
are therefore per instance. Limits are disabled in development so the demo console and tests are not throttled.
"""

import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Tuple

from fastapi import HTTPException, Request, status

from src.core.audit import audit_log
from src.core.config import settings


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)

    def hit(self, bucket: str, key: str, limit: int, window_sec: float) -> int:
        """Record one request. Returns 0 if allowed, else the seconds the caller should wait."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[(bucket, key)]
            while q and now - q[0] >= window_sec:
                q.popleft()
            if len(q) >= limit:
                return max(1, int(window_sec - (now - q[0])) + 1)
            q.append(now)
            if len(self._hits) > 50_000:                       # bound memory under a key-spraying attack
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] >= window_sec][:10_000]:
                    self._hits.pop(k, None)
            return 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = SlidingWindowLimiter()


def client_key(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")           # Cloud Run / load balancers append the real client last-but-trusted hop
    return (fwd.split(",")[-1].strip() if fwd else (request.client.host if request.client else "unknown")) or "unknown"


def _enforce(bucket: str, key: str, limit: int, window: float, what: str) -> None:
    if settings.is_development or limit <= 0:
        return
    wait = limiter.hit(bucket, key, limit, window)
    if wait:
        audit_log.append("IDENTITY_CHECK", f"rl-{bucket}", what, "RATE_LIMITED", details={"bucket": bucket})
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests. Please slow down.", headers={"Retry-After": str(wait)})


def limit_login(request: Request) -> None:
    """Per client address: stops sweeping many subscriber ids / PINs from one source."""
    _enforce("login", client_key(request), settings.login_rate_per_min, 60.0, "login")


def limit_chat(request: Request) -> None:
    _enforce("chat", client_key(request), settings.chat_rate_per_min, 60.0, "chat")
