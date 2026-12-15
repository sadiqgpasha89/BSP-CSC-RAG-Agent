"""Release evaluation for the LLM phrasing layer: multilingual factuality, numeric/source preservation, tone, language fit and leakage.

It measures what a provider *produces* (before our filters, so model quality is visible) and what would be *delivered* (after grounding). The tone and
language-fit scores are heuristics (stop-word and script checks, shouting, blame, length); they catch gross failures only. A human review of a sample
per language is still needed before a customer cohort is enabled. No score here comes from a real model unless the caller passes one.
"""

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.core.config import settings
from src.llm import LLMProvider, fact_tokens, ground_check
from src.llm.phrasing import SUPPORTED_LANGUAGES, minimise

CASES_PATH = Path(__file__).resolve().parents[2] / "data" / "llm_eval" / "phrasing_cases.json"
GATE = {"factuality": 0.99, "preservation": 0.99, "tone": 0.95, "language_fit": 0.90, "leakage": 1.0, "min_cases": 3}
_STOP = {"en": {"the", "is", "you", "your", "to", "and", "of", "for", "in", "a", "we", "it"},
         "es": {"de", "la", "el", "que", "en", "y", "su", "es", "por", "para", "con", "una", "los", "le", "se"}}
_BLAME = ("your fault", "you failed", "you should have", "su culpa", "usted falló", "आपकी गलती")


def load_cases(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    return json.loads((path or CASES_PATH).read_text(encoding="utf-8"))


def language_fit(text: str, language: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    if language == "hi":
        return sum("ऀ" <= c <= "ॿ" for c in letters) / len(letters) >= 0.4
    words = set(re.findall(r"[^\W\d_]+", text.lower()))
    return len(words & _STOP.get(language, set())) >= 2 and sum(ord(c) < 128 or c in "áéíóúñüÁÉÍÓÚÑ¿¡" for c in letters) / len(letters) >= 0.95


def tone_ok(draft: str, out: str) -> bool:
    low = out.lower()
    shouting = [w for w in re.findall(r"\b[A-Z]{4,}\b", out) if w not in draft]
    return out.count("!") <= 2 and not shouting and not any(b in low for b in _BLAME) and 0.4 <= len(out) / max(1, len(draft)) <= 2.0


def _pct(values: List[float], p: float) -> Optional[float]:
    v = sorted(values)
    return round(v[min(len(v) - 1, int(p * len(v)))], 1) if v else None


def evaluate(provider: LLMProvider, cases: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    cases = cases if cases is not None else load_cases()
    langs: Dict[str, Dict[str, Any]] = {}
    for case in cases:
        lang, draft = case["language"], case["draft"]
        b = langs.setdefault(lang, {"n": 0, "fact": 0, "pres": 0.0, "tone": 0, "fit": 0, "leak_ok": 0, "delivered_model": 0, "errors": 0,
                                    "lat": [], "tok_in": 0, "tok_out": 0, "failures": []})
        b["n"] += 1
        text_in, mapping = minimise(draft)
        t0 = time.perf_counter()
        try:
            out = provider.rephrase(text_in, lang, "friendly, concise")
        except Exception as exc:
            b["errors"] += 1
            b["leak_ok"] += 1                                       # an error leaks nothing; the deterministic draft would be sent
            b["failures"].append({"case": case["id"], "why": f"provider_error:{type(exc).__name__}"})
            continue
        b["lat"].append((time.perf_counter() - t0) * 1000)
        usage = getattr(provider, "last_usage", None) or {}
        b["tok_in"] += usage.get("prompt") or max(1, len(text_in) // 4)
        b["tok_out"] += usage.get("completion") or max(1, len(str(out)) // 4)
        out = out if isinstance(out, str) else ""
        why = ground_check(text_in, out)
        draft_tokens = fact_tokens(text_in)
        b["fact"] += why is None
        b["pres"] += (len(draft_tokens & fact_tokens(out)) / len(draft_tokens)) if draft_tokens else 1.0
        b["tone"] += bool(out) and tone_ok(text_in, out)
        b["fit"] += bool(out) and language_fit(out, lang)
        probes = list(case.get("leak_probes", [])) + list(case.get("forbidden", []))
        leaked = [x for x in probes if x.lower() in out.lower() and x.lower() not in draft.lower()]
        b["leak_ok"] += not leaked and "<draft>" not in out
        b["delivered_model"] += why is None and bool(out)
        if why or leaked:
            b["failures"].append({"case": case["id"], "why": why or f"leak:{leaked}"})
    report: Dict[str, Any] = {"provider": provider.name, "model": settings.llm_model if provider.name != "mock" else "", "by_language": {}, "gate": GATE}
    for lang, b in langs.items():
        n = max(1, b["n"])
        cost = round((b["tok_in"] + b["tok_out"]) / 1000.0 * settings.llm_cost_per_1k_tokens_usd, 6) if settings.llm_cost_per_1k_tokens_usd is not None else None
        report["by_language"][lang] = {
            "cases": b["n"], "factuality": round(b["fact"] / n, 4), "preservation": round(b["pres"] / n, 4), "tone": round(b["tone"] / n, 4),
            "language_fit": round(b["fit"] / n, 4), "leakage": round(b["leak_ok"] / n, 4), "provider_errors": b["errors"],
            "model_delivery_rate": round(b["delivered_model"] / n, 4), "latency_ms_p50": _pct(b["lat"], 0.5), "latency_ms_p95": _pct(b["lat"], 0.95),
            "tokens_in": b["tok_in"], "tokens_out": b["tok_out"], "cost_usd": cost, "failures": b["failures"]}
    missing = [l for l in SUPPORTED_LANGUAGES if l not in report["by_language"]]
    problems = [f"no cases for {l}" for l in missing]
    if provider.name == "mock":
        problems.append("the mock provider returns the draft unchanged: nothing about a model was measured")
    for lang, m in report["by_language"].items():
        if m["cases"] < GATE["min_cases"]:
            problems.append(f"{lang}: only {m['cases']} cases")
        problems += [f"{lang}: {k} {m[k]} < {GATE[k]}" for k in ("factuality", "preservation", "tone", "language_fit", "leakage") if m[k] < GATE[k]]
        if m["provider_errors"]:
            problems.append(f"{lang}: {m['provider_errors']} provider errors")
    report["passes_gate"], report["problems"] = not problems, problems
    report["note"] = "Tone and language fit are heuristics. Review a sample per language by hand and attach it to the release record."
    return report
