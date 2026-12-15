"""Issue a signed operator token (sandbox / bootstrap). Production deployments mint these from the identity provider's token exchange.

    OPERATOR_TOKEN_SECRET=... python scripts/issue_operator_token.py --sub alice@example.com --role supervisor --org acme --ttl 3600

The role is one of: care_agent, supervisor, policy_admin, auditor, platform_admin, integration. The token is printed once; it is not stored.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.operators import ROLES, issue_operator_token  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--sub", required=True)
ap.add_argument("--role", required=True, choices=[r for r in ROLES if r != "break_glass"])
ap.add_argument("--org", default="default")
ap.add_argument("--aal", default="mfa", help="authentication assurance asserted by the issuer")
ap.add_argument("--ttl", type=int, default=8 * 3600)
a = ap.parse_args()
print(issue_operator_token(a.sub, a.role, org=a.org, assurance=a.aal, ttl_sec=a.ttl))
