"""Enterprise Configuration for Telco Agentic RAG & ML/NLP System."""

from pathlib import Path
from typing import List, Optional

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Repository root (…/src/core/config.py -> repo root). Anchoring every on-disk path here makes
# the service independent of the process working directory.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Sentinel used only for local development; startup fails fast outside development if it is not overridden.
INSECURE_DEV_SECRET = "dev-only-insecure-secret-change-me"

DEV_ENVIRONMENTS = {"development", "dev", "test", "local"}


class Settings(BaseSettings):
    """Global system configuration including Hybrid Cloud (OpenStack + GCP) parameters."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # General Environment
    environment: str = "development"
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8000
    secret_key: str = INSECURE_DEV_SECRET
    data_dir: str = str(PROJECT_ROOT / "data")

    # API hardening
    cors_allowed_origins: str = "http://localhost:8000,http://127.0.0.1:8000"
    admin_api_key: Optional[str] = None  # Break-glass credential (X-API-Key): narrow role, every use audited. Named operators use signed bearer tokens
    operator_token_secret: Optional[str] = None   # signing key for operator tokens (defaults to a domain-separated derivation of SECRET_KEY)
    break_glass_enabled: bool = True              # turn off once named operator tokens are in use
    break_glass_expires_at: Optional[float] = None  # unix time after which the shared key stops working (rotate, then extend deliberately)
    max_message_chars: int = 2000

    # LLM phrasing layer (decisions never come from the model). "mock" = deterministic drafts unchanged.
    llm_provider: str = "mock"  # mock | openai_compatible
    llm_endpoint: str = "http://openstack-vllm.internal:8000/v1"
    llm_model: str = "telco-care-8b"
    llm_api_key: Optional[str] = None
    # Response-phrasing layer (docs/LLM_RESPONSE_LAYER.md). The default provider is "mock", so nothing below has any effect until a provider is chosen.
    llm_kill_switch: bool = False               # true = never call a model (also togglable at runtime by an operator)
    llm_timeout_sec: float = 3.0                # whole-call deadline; on expiry the deterministic reply is sent
    llm_max_output_tokens: int = 400
    llm_max_draft_chars: int = 1500             # longer drafts are not sent
    llm_daily_token_budget: int = 2_000_000     # model calls stop (deterministic fallback) once reached; resets each day
    llm_session_call_cap: int = 20              # model-phrased replies per conversation
    llm_cost_per_1k_tokens_usd: Optional[float] = None   # unset = cost is not reported (tokens always are)
    llm_cohort_percent: int = 100               # share of subscribers (stable hash) whose replies may be phrased by the model
    llm_languages: str = ""                     # comma-separated codes allowed to use the model; empty = every supported language
    llm_residency: str = "onprem"               # where the configured endpoint runs (declared by the operator, not verified by this code)
    llm_required_residency: str = "onprem"      # replies containing customer data are only sent to an endpoint declared in this residency
    llm_tenants_json: str = ""                  # JSON object: tenant id -> overrides (enabled, provider, endpoint, model, api_key_env, residency, languages, cohort_percent)
    llm_breaker_failures: int = 5               # consecutive provider failures that open the circuit
    llm_breaker_open_sec: int = 60
    llm_blocked_intents: str = "IDENTITY_CHECK"

    # Hybrid Cloud: OpenStack (On-Premises Private Cloud)
    openstack_enabled: bool = True
    openstack_auth_url: str = "http://openstack-keystone.internal:5000/v3"
    openstack_vllm_endpoint: str = "http://openstack-vllm.internal:8000/v1"
    openstack_opensearch_endpoint: str = "http://openstack-opensearch.internal:9200"
    openstack_redis_endpoint: str = "redis://openstack-redis.internal:6379/0"
    openstack_baseline_cost_per_1k_tokens: float = 0.00012  # Amortized bare-metal GPU cost

    # Hybrid Cloud: Google Cloud Platform (Public Cloud Elastic Burst & Lakehouse)
    gcp_enabled: bool = True
    gcp_project_id: str = "telco-agentic-prod"
    gcp_region: str = "us-central1"
    gcp_vertex_ai_model: str = "gemini-1.5-flash"
    gcp_bigquery_dataset: str = "telco_lakehouse"
    gcp_pubsub_topic: str = "telco-telemetry-events"
    gcp_vertex_input_cost_per_1k: float = 0.00125
    gcp_vertex_output_cost_per_1k: float = 0.00375
    gcp_gke_burst_cost_per_1k: float = 0.00085

    # Thresholds & Limits (Strictly adhering to Architecture Spec)
    intent_confidence_threshold: float = 0.82  # tau_intent
    rag_relevance_threshold: float = 0.70      # tau_rag (calibrated for the heuristic re-scorer; recalibrate before enabling a cross-encoder)
    knowledge_registry_path: str = ""          # JSON file for the knowledge-source registry; empty = in-memory only (lost on restart; single instance, see #5)
    knowledge_review_interval_days: int = 90   # a source not reviewed within this period is reported stale
    knowledge_expiry_warning_days: int = 30
    knowledge_as_of: Optional[str] = None      # YYYY-MM-DD; freezes the knowledge clock. Tests only: never set in a real deployment
    rag_cross_encoder_model: Optional[str] = None   # e.g. a sentence-transformers CrossEncoder id; unset = deterministic heuristic re-scorer
    churn_risk_threshold: float = 0.75         # delta_churn
    frustration_velocity_threshold: float = -0.5  # d(sentiment)/dt below this triggers proactive handoff
    max_agent_steps: int = 6                   # Deterministic loop cutoff (N <= 6)
    max_refund_autonomous: float = 0.0         # Plan §12: no unsupervised refunds. Credits are *proposed* for human approval.
    max_refund_supervisor_required: float = 100.0  # Hard ceiling: > $100 is never executable without a human specialist
    max_retention_offer_autonomous_usd: float = 50.0  # Catalogue-approved retention offers above this need supervisor approval

    # Drift Detection Thresholds
    drift_psi_threshold: float = 0.20          # PSI >= 0.2 triggers drift alert
    drift_ks_p_value_threshold: float = 0.05   # p-value < 0.05 indicates statistical drift
    rag_similarity_drift_threshold: float = 0.85 # Retrieval similarity drop below 85% baseline

    # Security & Compliance
    cpni_enclave_enabled: bool = True
    # Per-client request limits per minute outside development (0 disables). Process-local until shared state lands.
    login_rate_per_min: int = 10
    chat_rate_per_min: int = 120
    # Optional override of the assurance level granted to a session with no verified token (e.g. "basic_pin").
    default_auth_level_override: Optional[str] = None

    # Conversation, confirmation & step-up (all server-enforced; see docs/TSD.md)
    sandbox_mode: bool = True                  # Enterprise adapters are labelled mock/sandbox implementations
    policy_file: str = str(PROJECT_ROOT / "config" / "policies.json")
    confirmation_ttl_sec: int = 300            # A pending consequential action expires after this long
    stepup_otp_ttl_sec: int = 300
    stepup_max_attempts: int = 3
    stepup_elevation_ttl_sec: int = 900        # How long a successful step-up keeps MFA-level scopes in a conversation
    conversation_ttl_sec: int = 3600
    workflow_ttl_sec: int = 1800
    max_delegation_depth: int = 2              # Orchestrator -> agent -> (at most) one more agent
    max_turn_budget_sec: float = 20.0          # Wall-clock budget for one orchestrated turn
    tool_timeout_sec: float = 5.0
    tool_max_retries: int = 2                  # Bounded retries, read-only tools only
    payment_duplicate_window_sec: int = 120

    # Language & channels
    default_language: str = "en"
    supported_languages: str = "en,es,hi"
    whatsapp_verify_token: Optional[str] = None
    whatsapp_app_secret: Optional[str] = None

    @property
    def is_development(self) -> bool:
        return self.environment.strip().lower() in DEV_ENVIRONMENTS

    @property
    def cors_origins(self) -> List[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def default_auth_level(self) -> str:
        """Auth level granted to a session that presents no verified token.

        Development keeps the demo console usable (it has no login flow). Every other environment
        fails closed: a request without a valid, subscriber-bound signed session token is ``unauthenticated`` and holds
        no scopes. Only the login flow can establish ``basic_pin``; only a verified step-up can raise it to MFA.
        """
        if self.default_auth_level_override:
            return self.default_auth_level_override
        return "authenticated_mfa" if self.is_development else "unauthenticated"

    @property
    def languages(self) -> List[str]:
        return [l.strip().lower() for l in self.supported_languages.split(",") if l.strip()]

    @model_validator(mode="after")
    def _enforce_production_secrets(self) -> "Settings":
        if not self.is_development:
            if self.secret_key == INSECURE_DEV_SECRET or len(self.secret_key) < 32:
                raise ValueError(
                    "SECRET_KEY must be overridden with a random value of >= 32 characters when ENVIRONMENT is not development."
                )
            if not self.admin_api_key:
                raise ValueError("ADMIN_API_KEY must be set when ENVIRONMENT is not development.")
        return self


settings = Settings()
