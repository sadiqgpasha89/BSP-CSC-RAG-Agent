"""Optional LLM phrasing of an already-approved reply: policy gates, minimisation, deadline, budgets, circuit breaker, grounding, observability.

Called from the live chat path *after* tools, policy, guardrails and the deterministic draft exist. The model only receives that draft (never the
customer's message, history or identifiers) with phones, emails and long numeric ids replaced by placeholders; it cannot call tools, and anything it returns
that adds or drops a fact, adds a commitment, looks like an injection, a refusal or a malformed payload is thrown away and the draft is sent unchanged.
Every reply records whether the model or the deterministic draft was used, and why.
"""

import concurrent.futures
import hashlib
import json
import os
import re
import threading
import time
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from src.core.audit import audit_log
from src.core.config import settings
from src.core.logging import get_logger
from src.llm import (LLMProvider, MockProvider, OpenAICompatibleProvider, ProviderQuotaError, ground_check)

logger = get_logger(__name__)

SUPPORTED_LANGUAGES = ("en", "es", "hi")
_PII = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("EID", re.compile(r"\b(?:EID|ICCID|IMSI|IMEI)[-: ]?\d{8,}\b", re.I)),
    ("PHONE", re.compile(r"\+\d[\d\s().-]{7,}\d|\(\d{3}\)\s?\d{3}[-\s]\d{4}|\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b")),
    ("NUMBER", re.compile(r"\b\d{9,}\b")),
]
_PLACEHOLDER = re.compile(r"\{\{[A-Z]+_[A-Z]+\}\}")
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="llm-phrase")


class TenantLLMConfig(BaseModel):
    tenant_id: str = "default"
    enabled: bool = True
    provider: str = "mock"
    endpoint: str = ""
    model: str = ""
    api_key: Optional[str] = None
    residency: str = "onprem"
    languages: List[str] = Field(default_factory=list)       # empty = all supported
    cohort_percent: int = 100
    tone: str = "friendly, concise"


class PhrasingResult(BaseModel):
    text: str
    mode: str                         # "model" | "deterministic"
    reason: str                       # why: "model_used" or the gate / failure that kept the deterministic draft
    provider: str = "none"
    model: str = ""
    tenant: str = "default"
    language: str = "en"
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Optional[float] = None


def tenant_config(tenant_id: Optional[str]) -> TenantLLMConfig:
    """Global settings, overridden by the tenant's entry in ``LLM_TENANTS_JSON``. A secret is read from the environment variable the entry names."""
    tid = tenant_id or "default"
    base = dict(tenant_id=tid, provider=settings.llm_provider, endpoint=settings.llm_endpoint, model=settings.llm_model, api_key=settings.llm_api_key,
                residency=settings.llm_residency, languages=[x.strip() for x in settings.llm_languages.split(",") if x.strip()],
                cohort_percent=settings.llm_cohort_percent)
    if settings.llm_tenants_json:
        try:
            override = (json.loads(settings.llm_tenants_json) or {}).get(tid)
        except ValueError:
            logger.error("LLM_TENANTS_JSON is not valid JSON; tenant overrides ignored")
            override = None
        if override is not None:
            if not isinstance(override, dict):
                return TenantLLMConfig(tenant_id=tid, enabled=False)
            env = override.pop("api_key_env", None)
            if env:
                override["api_key"] = os.environ.get(env)
            base.update({k: v for k, v in override.items() if k in TenantLLMConfig.model_fields})
        elif tid != "default":
            return TenantLLMConfig(tenant_id=tid, enabled=False, provider="mock")        # an unknown tenant never inherits a model
    return TenantLLMConfig(**base)


def build_provider(cfg: TenantLLMConfig) -> LLMProvider:
    if cfg.provider == "openai_compatible":
        return OpenAICompatibleProvider(cfg.endpoint, cfg.model, cfg.api_key, settings.llm_timeout_sec, settings.llm_max_output_tokens)
    return MockProvider()


# ------------------------------------------------------------------------------------------------ runtime control and metrics
class LLMControl:
    """Kill switch, daily token budget, per-session cap, circuit breaker and the counters behind /admin/llm."""

    def __init__(self):
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.runtime_disabled: Optional[Dict[str, Any]] = None
            self.day, self.tokens_today = date.today().isoformat(), 0
            self.session_calls: Dict[str, int] = {}
            self.failures, self.open_until = 0, 0.0
            self.stats: Dict[str, Dict[str, Any]] = {}

    def _bucket(self, language: str) -> Dict[str, Any]:
        return self.stats.setdefault(language, {"turns": 0, "model": 0, "reasons": {}, "latency": [], "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "cost_known": True})

    def kill_switch_on(self) -> bool:
        return bool(settings.llm_kill_switch or self.runtime_disabled)

    def set_runtime_disabled(self, disabled: bool, who: str, reason: str) -> Dict[str, Any]:
        with self._lock:
            self.runtime_disabled = {"by": who, "reason": reason, "at": time.time()} if disabled else None
        audit_log.append("LLM_KILL_SWITCH", f"llm-{int(time.time())}", "disable" if disabled else "enable", "OK", actor=who, details={"reason": reason})
        return self.status()

    def breaker_open(self) -> bool:
        return time.time() < self.open_until

    def budget_ok(self, session_id: str) -> Optional[str]:
        with self._lock:
            if date.today().isoformat() != self.day:
                self.day, self.tokens_today, self.session_calls = date.today().isoformat(), 0, {}
            if self.tokens_today >= settings.llm_daily_token_budget:
                return "budget_exhausted"
            if self.session_calls.get(session_id, 0) >= settings.llm_session_call_cap:
                return "session_cap"
        return None

    def record_call(self, session_id: str, tokens: int, ok: bool, quota: bool = False) -> None:
        with self._lock:
            self.tokens_today += tokens
            self.session_calls[session_id] = self.session_calls.get(session_id, 0) + 1
            if ok:
                self.failures = 0
            else:
                self.failures += 1
                if quota or self.failures >= settings.llm_breaker_failures:
                    self.open_until = time.time() + settings.llm_breaker_open_sec

    def record(self, r: PhrasingResult) -> None:
        with self._lock:
            b = self._bucket(r.language)
            b["turns"] += 1
            b["model"] += r.mode == "model"
            b["reasons"][r.reason] = b["reasons"].get(r.reason, 0) + 1
            if r.mode == "model" or r.latency_ms:
                b["latency"].append(r.latency_ms)
                del b["latency"][:-2000]
            b["tokens_in"] += r.tokens_in
            b["tokens_out"] += r.tokens_out
            if r.cost_usd is None and (r.tokens_in or r.tokens_out):
                b["cost_known"] = False
            b["cost_usd"] += r.cost_usd or 0.0

    def status(self) -> Dict[str, Any]:
        with self._lock:
            by_lang = {}
            for lang, b in self.stats.items():
                lat = sorted(b["latency"])
                pct = lambda p: round(lat[min(len(lat) - 1, int(p * len(lat)))], 1) if lat else None
                by_lang[lang] = {"turns": b["turns"], "model_used": b["model"], "model_rate": round(b["model"] / b["turns"], 4) if b["turns"] else 0.0,
                                 "deterministic_reasons": {k: v for k, v in sorted(b["reasons"].items()) if k != "model_used"},
                                 "latency_ms_p50": pct(0.5), "latency_ms_p95": pct(0.95), "tokens_in": b["tokens_in"], "tokens_out": b["tokens_out"],
                                 "cost_usd": round(b["cost_usd"], 6) if b["cost_known"] else None}
            return {"provider": settings.llm_provider, "kill_switch": self.kill_switch_on(), "runtime_disabled": self.runtime_disabled,
                    "circuit_open": self.breaker_open(), "consecutive_failures": self.failures, "tokens_today": self.tokens_today,
                    "daily_token_budget": settings.llm_daily_token_budget, "by_language": by_lang}


llm_control = LLMControl()


# ------------------------------------------------------------------------------------------------ minimisation
def minimise(draft: str) -> Tuple[str, Dict[str, str]]:
    """Replace phones, emails and long numeric ids with placeholders. The map stays here; only the placeholder text reaches the model."""
    mapping: Dict[str, str] = {}
    seen: Dict[str, str] = {}
    counters: Dict[str, int] = {}
    text = draft
    for label, rx in _PII:
        def sub(m, label=label):
            raw = m.group(0)
            if raw in seen:
                return seen[raw]
            counters[label] = counters.get(label, 0) + 1
            ph = "{{" + label + "_" + chr(64 + counters[label]) + "}}"
            seen[raw], mapping[ph] = ph, raw
            return ph
        text = rx.sub(sub, text)
    return text, mapping


def _restore(text: str, mapping: Dict[str, str]) -> Optional[str]:
    found = _PLACEHOLDER.findall(text)
    if sorted(found) != sorted(mapping) or len(set(found)) != len(found):
        return None                                            # a placeholder was dropped, duplicated or invented
    for ph, raw in mapping.items():
        text = text.replace(ph, raw)
    return text


def _cohort(subscriber_id: str, tenant: str) -> int:
    return int(hashlib.sha256(f"{tenant}:{subscriber_id}".encode()).hexdigest()[:8], 16) % 100


# ------------------------------------------------------------------------------------------------ entry point
def phrase_reply(draft: str, *, language: str, subscriber_id: str, session_id: str, tenant_id: Optional[str] = None,
                 extra_check: Optional[Callable[[str], Optional[str]]] = None, provider: Optional[LLMProvider] = None) -> PhrasingResult:
    """Return the model's wording of ``draft`` when every gate allows it and the output is grounded; otherwise the draft itself. Never raises."""
    cfg = tenant_config(tenant_id)
    base = dict(language=language, tenant=cfg.tenant_id, provider=cfg.provider, model=cfg.model)

    def done(reason: str, text: str = draft, mode: str = "deterministic", **kw) -> PhrasingResult:
        res = PhrasingResult(text=text, mode=mode, reason=reason, **{**base, **kw})
        llm_control.record(res)
        if mode == "model" or reason not in ("provider_mock", "kill_switch", "tenant_disabled", "language_not_enabled", "cohort_excluded", "not_applicable"):
            audit_log.append("LLM_PHRASING", f"llm-{session_id}", mode, reason.upper(), session_id=session_id,
                             details={"tenant": cfg.tenant_id, "provider": cfg.provider, "model": cfg.model, "language": language, "reason": reason,
                                      "latency_ms": res.latency_ms, "tokens_in": res.tokens_in, "tokens_out": res.tokens_out,
                                      "draft_sha256": hashlib.sha256(draft.encode()).hexdigest()[:16]})       # a hash, never the text
        return res

    try:
        p = provider or build_provider(cfg)
        if isinstance(p, MockProvider):
            return done("provider_mock", provider="mock")
        if llm_control.kill_switch_on():
            return done("kill_switch")
        if not cfg.enabled:
            return done("tenant_disabled")
        allowed = cfg.languages or list(SUPPORTED_LANGUAGES)
        if language not in allowed:
            return done("language_not_enabled")
        if _cohort(subscriber_id, cfg.tenant_id) >= max(0, min(100, cfg.cohort_percent)):
            return done("cohort_excluded")
        if cfg.residency != settings.llm_required_residency:
            return done("residency_blocked")                   # this endpoint is not allowed to see customer data
        if len(draft) > settings.llm_max_draft_chars:
            return done("draft_too_long")
        if "{" in draft or draft.count('"') > 6 or re.search(r"</?\s*draft\s*>", draft, re.I):
            return done("structured_draft")                    # raw JSON / code is not prose to reword; a draft containing our delimiter could break out of it
        if llm_control.breaker_open():
            return done("circuit_open")
        blocked = llm_control.budget_ok(session_id)
        if blocked:
            return done(blocked)

        text_in, mapping = minimise(draft)
        started = time.perf_counter()
        fut = _EXECUTOR.submit(p.rephrase, text_in, language, cfg.tone)
        try:
            raw = fut.result(timeout=settings.llm_timeout_sec)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            llm_control.record_call(session_id, 0, ok=False)
            return done("timeout", latency_ms=round((time.perf_counter() - started) * 1000, 1))
        except ProviderQuotaError:
            llm_control.record_call(session_id, 0, ok=False, quota=True)
            return done("quota", latency_ms=round((time.perf_counter() - started) * 1000, 1))
        except Exception as exc:
            llm_control.record_call(session_id, 0, ok=False)
            logger.warning("LLM provider call failed", provider=cfg.provider, error=repr(exc))
            return done("provider_error", latency_ms=round((time.perf_counter() - started) * 1000, 1))
        latency = round((time.perf_counter() - started) * 1000, 1)
        usage = getattr(p, "last_usage", None) or {}
        t_in = usage.get("prompt") or max(1, len(text_in) // 4)
        t_out = usage.get("completion") or (max(1, len(raw) // 4) if isinstance(raw, str) else 0)
        cost = round((t_in + t_out) / 1000.0 * settings.llm_cost_per_1k_tokens_usd, 6) if settings.llm_cost_per_1k_tokens_usd is not None else None
        usage_kw = dict(latency_ms=latency, tokens_in=t_in, tokens_out=t_out, cost_usd=cost)
        llm_control.record_call(session_id, t_in + t_out, ok=True)

        if not isinstance(raw, str):
            return done("malformed_output", **usage_kw)
        reason = ground_check(text_in, raw)
        if reason:
            return done(reason, **usage_kw)
        restored = _restore(raw.strip(), mapping)
        if restored is None:
            return done("placeholder_mismatch", **usage_kw)
        if extra_check:
            why = extra_check(restored)
            if why:
                return done(f"post_check:{why}", **usage_kw)
        return done("model_used", text=restored, mode="model", **usage_kw)
    except Exception as exc:                                    # nothing here may ever take the reply down
        logger.error("LLM phrasing layer error; using deterministic reply", error=repr(exc))
        return PhrasingResult(text=draft, mode="deterministic", reason="internal_error", language=language)
