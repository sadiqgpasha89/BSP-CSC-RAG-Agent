"""Run the phrasing release evaluation against the configured provider. Exit code 1 if the gate fails (or the provider is the mock).

    LLM_PROVIDER=openai_compatible LLM_ENDPOINT=... LLM_MODEL=... python scripts/eval_llm_phrasing.py > report.json
"""
import json
import sys

from src.llm import get_provider
from src.llmops.phrasing_eval import evaluate

if __name__ == "__main__":
    provider = get_provider()
    report = evaluate(provider)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if provider.name == "mock":
        print("The mock provider returns the draft unchanged; configure a real provider to evaluate a model.", file=sys.stderr)
        sys.exit(1)
    sys.exit(0 if report["passes_gate"] else 1)
