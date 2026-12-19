from typing import Annotated, Any

from pydantic import AnyHttpUrl, EmailStr, PostgresDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode


class AsyncPostgresDsn(PostgresDsn):
    allowed_schemes = {"postgres+asyncpg", "postgresql+asyncpg"}


class Settings(BaseSettings):
    API_V1_STR: str = "/api/v1"
    API_V2_STR: str = "/api/v2"
    API_V3_STR: str = "/api/v3"

    # HS256 signing secret for our own (email/password) access tokens.
    # MUST be set; no insecure default.
    LOCAL_JWT_SECRET: str

    # Clerk JWT verification (RS256). The public key is base64-encoded PEM,
    # CLERK_ISSUER is the full issuer URL (e.g. https://your-app.clerk.accounts.dev),
    # and CLERK_AUTHORIZED_PARTIES is the allow-list of acceptable `azp` values
    # (your frontend origins). Accepts either a JSON array or a comma-separated
    # string from the environment.
    CLERK_JWT_PUBLIC_KEY: str
    CLERK_ISSUER: str
    # Backend API secret used to retrieve Clerk user profiles when a local
    # UUID-only user needs an email address for billing.
    CLERK_SECRET_KEY: str | None = None
    # NoDecode tells pydantic-settings not to JSON-parse this field's raw env
    # value, so our `mode="before"` validator below sees the original string
    # and can accept either a JSON array or a comma-separated list.
    CLERK_AUTHORIZED_PARTIES: Annotated[list[str], NoDecode] = []

    @field_validator("CLERK_AUTHORIZED_PARTIES", "BACKEND_CORS_ORIGINS", mode="before")
    def split_authorized_parties(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("["):
                import json

                return json.loads(v)
            return [item.strip() for item in v.split(",") if item.strip()]
        return v

    @field_validator("LOCAL_JWT_SECRET", "CLERK_JWT_PUBLIC_KEY", "CLERK_ISSUER")
    def _require_non_empty(cls, v: str, info) -> str:
        # Fail-fast on empty strings. Without this, pydantic happily loads
        # `FOO=` from .env as the empty string and the auth code blows up
        # later in obscure ways (broken JWT signature checks, invalid
        # base64, etc.).
        if not v or not v.strip():
            raise ValueError(f"{info.field_name} must be set to a non-empty value.")
        return v

    # used for encryption with Fernet
    ENCRYPTION_KEY: str

    # 60 minutes * 24 hours * 8 days = 8 days
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8
    SERVER_NAME: str = "localhost"
    SERVER_HOST: AnyHttpUrl = AnyHttpUrl("http://localhost")
    # Extra CORS origins (JSON array or comma-separated) added to the built-in
    # allow-list in main.py. Credentials are allowed, so "*" is rejected: it
    # would let any website make authenticated requests with the session cookie.
    BACKEND_CORS_ORIGINS: Annotated[list[str], NoDecode] = []

    @field_validator("BACKEND_CORS_ORIGINS")
    def _reject_wildcard_cors(cls, v: list[str]) -> list[str]:
        if any(origin.strip() == "*" for origin in v):
            raise ValueError(
                "BACKEND_CORS_ORIGINS must list explicit origins; '*' is not allowed"
            )
        return [origin.strip().rstrip("/") for origin in v]

    PROFILE_QUERY_MODE: bool = False

    PROJECT_NAME: str

    POSTGRES_SERVER: str
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_DB: str
    SQLALCHEMY_DATABASE_URI: PostgresDsn | None = None
    SQLALCHEMY_DATABASE_URI_ASYNC: AsyncPostgresDsn | None = None

    @field_validator("SQLALCHEMY_DATABASE_URI", mode="before")
    def assemble_db_connection(cls, v: str | None, info: dict[str, Any]) -> Any:
        if isinstance(v, str):
            return v
        return PostgresDsn.build(
            scheme="postgresql",
            username=info.data.get("POSTGRES_USER"),
            password=info.data.get("POSTGRES_PASSWORD"),
            host=info.data.get("POSTGRES_SERVER"),
            path=f"{info.data.get('POSTGRES_DB') or ''}",
        )

    @field_validator("SQLALCHEMY_DATABASE_URI_ASYNC", mode="before")
    def assemble_async_db_connection(cls, v: str | None, info: dict[str, Any]) -> Any:
        if isinstance(v, str):
            return v
        return AsyncPostgresDsn.build(
            scheme="postgresql+asyncpg",
            username=info.data.get("POSTGRES_USER"),
            password=info.data.get("POSTGRES_PASSWORD"),
            host=info.data.get("POSTGRES_SERVER"),
            path=f"{info.data.get('POSTGRES_DB') or ''}",
        )

    FIRST_SUPERUSER: EmailStr
    FIRST_SUPERUSER_PASSWORD: str
    USERS_OPEN_REGISTRATION: bool = False

    # Investment feature switch. When on, investments are available to users
    # on any paid tier (see require_investments_access) and to superusers.
    INVESTMENTS_ENABLED: bool = False

    # Portfolio snapshot worker
    PORTFOLIO_SNAPSHOT_INTERVAL_SECONDS: int = 3600
    PORTFOLIO_SNAPSHOT_PRICE_MAX_AGE_MINUTES: int = 60
    PORTFOLIO_SNAPSHOT_TIMEZONE: str = "America/Mexico_City"

    SEED_DATABASE: bool = False

    # Recurring detection (POST /recurring/detect). Free users get one scan
    # that finds suggestions; paid tiers scan without limit.
    RECURRING_DETECTION_AI_ENABLED: bool = True
    # Unset falls back to OPENROUTER_MODEL.
    RECURRING_DETECTION_MODEL: str | None = None
    RECURRING_DETECTION_AI_TIMEOUT_SECONDS: int = 20
    RECURRING_DETECTION_MIN_CONFIDENCE: float = 0.35
    RECURRING_DETECT_RATE_LIMIT_PER_HOUR: int = 10
    PLACE_CLASSIFIER_MODEL: str | None = None
    PLACE_CLASSIFY_RATE_LIMIT_PER_HOUR: int = 60
    PLACE_CLASSIFY_ALL_RATE_LIMIT_PER_HOUR: int = 10
    RECURRING_ACCEPT_RATE_LIMIT_PER_HOUR: int = 60

    DOCS_USER: str = "user"
    DOCS_PASSWORD: str = "password"

    OPENAI_API_KEY: str

    # OpenRouter Settings (for WhatsApp AI parsing)
    OPENROUTER_API_KEY: str
    OPENROUTER_MODEL: str = "openai/gpt-5.6-luna"
    OPENROUTER_FALLBACK_MODELS: str | None = (
        None  # Comma-separated list of fallback models
    )
    OPENROUTER_SITE_URL: str | None = None
    OPENROUTER_APP_NAME: str | None = None

    # Chat agent
    CHAT_ENABLED: bool = True
    CHAT_MAX_TOOL_ROUNDS: int = 8
    # Per-turn ceilings so one request can't run up an unbounded model bill.
    # Once a turn has used its tool rounds or CHAT_MAX_TOKENS_PER_TURN tokens
    # (summed over every model call), its next call must answer without tools,
    # so it goes over the token budget by at most that call.
    # CHAT_MAX_OUTPUT_TOKENS caps any single response.
    CHAT_MAX_TOKENS_PER_TURN: int = 200_000
    CHAT_MAX_OUTPUT_TOKENS: int = 8_192
    # Per-user request limits for POST /chat. 0 disables a window.
    CHAT_RATE_LIMIT_PER_MINUTE: int = 10
    CHAT_RATE_LIMIT_PER_DAY: int = 300
    CHAT_CONVERSATION_TTL_SECONDS: int = 60 * 60 * 24 * 7
    CHAT_MODEL: str | None = "openai/gpt-5.6-luna"
    # Smarter model for the Premium tier; unset falls back to CHAT_MODEL.
    CHAT_PREMIUM_MODEL: str | None = None
    TAVILY_API_KEY: str | None = None
    CHAT_WEB_SEARCH_MAX_RESULTS: int = 5
    # Chat observability: persist turns/llm-calls/tool-calls to Postgres.
    CHAT_OBSERVABILITY_ENABLED: bool = True
    # In-progress billing reservations older than this stop consuming quota.
    CHAT_TURN_RESERVATION_TTL_SECONDS: int = 900

    # MCP server (remote tools for external LLM clients, see plans/README.md)
    MCP_ENABLED: bool = False
    # Public URL of the MCP endpoint, e.g. https://api.toston.app/mcp.
    # Used as the OAuth protected-resource identifier and the required token
    # audience. Required when MCP_ENABLED.
    MCP_PUBLIC_URL: str | None = None
    # Per-user tool-call limits for /mcp. 0 disables a window.
    MCP_RATE_LIMIT_PER_MINUTE: int = 60
    MCP_RATE_LIMIT_PER_DAY: int = 2_000
    # When True, only users whose tier is paid may use MCP (decision D3).
    MCP_REQUIRES_PAID: bool = False
    # Max incomes+expenses in one bulk_create/bulk_delete call over MCP.
    # schemas/bulk.py has no cap of its own.
    MCP_BULK_MAX_ITEMS: int = 100
    # Per-client-IP cap on Clerk Backend API introspections of opaque tokens,
    # which run before any user is known. 0 disables it.
    MCP_INTROSPECT_PER_IP_PER_MINUTE: int = 120
    # Personal access tokens (tsk_...) for MCP clients that can't do OAuth.
    API_TOKENS_MAX_PER_USER: int = 10
    # How long MCP audit rows (mcp_tool_call) are kept.
    MCP_AUDIT_RETENTION_DAYS: int = 90

    @field_validator("MCP_PUBLIC_URL")
    @classmethod
    def _normalize_mcp_public_url(cls, v: str | None) -> str | None:
        # Token audiences are compared without a trailing slash.
        if v is None or not v.strip():
            return None
        return v.strip().rstrip("/")

    @model_validator(mode="after")
    def _mcp_requires_public_url(self):
        if self.MCP_ENABLED and not self.MCP_PUBLIC_URL:
            raise ValueError("MCP_ENABLED requires MCP_PUBLIC_URL")
        return self

    # Feedback
    TELEGRAM_BOT_TOKEN: str
    TELEGRAM_OWNER_ID: str

    # WhatsApp Integration Settings
    WHATSAPP_ENABLED: bool = False
    WHATSAPP_ACCESS_TOKEN: str
    WHATSAPP_PHONE_NUMBER_ID: str | None = None
    WHATSAPP_VERIFY_TOKEN: str | None = None
    # Meta App Secret, used to verify the X-Hub-Signature-256 header on webhook
    # calls. Webhooks are rejected while this is unset.
    WHATSAPP_APP_SECRET: str | None = None
    WHATSAPP_API_VERSION: str = "v22.0"

    REDIS_URL: str
    REDIS_TOKEN: str
    # Namespace for every Redis key, so environments sharing one Redis never
    # read each other's data. Unset: no prefix in production (keeps existing
    # keys), ENVIRONMENT elsewhere. Set it to override, "" to disable.
    REDIS_KEY_PREFIX: str | None = None

    # Cloudflare R2 for user data exports. Separate from the backup AWS_* bucket.
    R2_ACCESS_KEY_ID: str | None = None
    R2_SECRET_ACCESS_KEY: str | None = None
    R2_ENDPOINT: str | None = None
    R2_BUCKET_NAME: str | None = None
    R2_PATH: str | None = None
    R2_REGION: str = "auto"
    EXPORT_RETENTION_DAYS: int = 30
    EXPORT_PRESIGN_EXPIRES_SECONDS: int = 300
    EXPORT_STALE_HEARTBEAT_SECONDS: int = 900

    # Axiom Logging Settings
    AXIOM_DATASET: str = "cleverbill"
    AXIOM_WHATSAPP_DATASET: str | None = None
    AXIOM_WORKERS_DATASET: str | None = None
    AXIOM_API_TOKEN: str | None = None
    AXIOM_ENABLED: bool | None = None
    AXIOM_SAMPLE_RATE: float = 0.05  # Sample 5% of successful requests
    AXIOM_SLOW_REQUEST_THRESHOLD_MS: int = 2000  # Consider requests >2s as slow

    DEPLOYMENT_ID: str | None = None  # For tracking deployments
    # Unset means production so a forgotten variable fails closed. Use
    # "development", "staging" or "test" elsewhere.
    ENVIRONMENT: str = "production"
    REGION: str | None = None  # e.g., "us-east-1", "eu-west-1"

    # ---------- Polar.sh subscriptions ----------
    POLAR_ACCESS_TOKEN: str | None = None
    POLAR_WEBHOOK_SECRET: str | None = None
    POLAR_ORGANIZATION_ID: str | None = None
    # "sandbox" targets api.sandbox.polar.sh; "production" targets api.polar.sh.
    POLAR_SERVER: str = "sandbox"
    # Public URL of the web app (e.g. https://app.cleverbill.ing), for links
    # the assistant gives users, such as the data export page.
    WEB_APP_URL: AnyHttpUrl | None = None
    # Public base URL of this backend, used to build Polar success_url for
    # checkout. Falls back to SERVER_HOST when not set.
    POLAR_SUCCESS_URL_BASE: AnyHttpUrl | None = None
    # Polar product ids per paying tier. Optional in sandbox; production
    # startup requires two non-empty, unique ids.
    POLAR_PRODUCT_TIER1_ID: str | None = None
    POLAR_PRODUCT_TIER2_ID: str | None = None
    POLAR_WEBHOOK_MAX_BYTES: int = 262_144
    # Paid access lapses this long after `current_period_end` unless a renewal
    # webhook moved the period forward, so missed webhooks can't grant access
    # forever.
    SUBSCRIPTION_RENEWAL_GRACE_HOURS: int = 72
    # Master switch. None/unset = auto-enable when POLAR_ACCESS_TOKEN is set.
    # Explicit false always disables (even if a token is present). Explicit true
    # (or auto-enable) requires access token + webhook secret + org id.
    SUBSCRIPTIONS_ENABLED: bool | None = None
    # Used only when SUBSCRIPTIONS_ENABLED is False. Sandbox/dev default is
    # tier2 (Premium model, investments) locally; production (ENVIRONMENT or
    # POLAR_SERVER) always forces free (see validators).
    SUBSCRIPTIONS_DEV_DEFAULT_TIER: str = "tier2"

    @field_validator("POLAR_SERVER")
    def _polar_server_value(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if v not in ("sandbox", "production"):
            raise ValueError("POLAR_SERVER must be 'sandbox' or 'production'")
        return v

    @field_validator("SUBSCRIPTIONS_DEV_DEFAULT_TIER")
    def _dev_default_tier_value(cls, v: str, info: dict[str, Any]) -> str:
        v = (v or "").strip().lower()
        if v not in ("free", "tier1", "tier2"):
            v = "tier2"
        # Fail closed in production: never grant a paid tier when Polar is off.
        if info.data.get("POLAR_SERVER") == "production":
            return "free"
        return v

    @field_validator("SUBSCRIPTIONS_ENABLED", mode="before")
    def _subscriptions_enabled_requires_creds(
        cls, v: Any, info: dict[str, Any]
    ) -> bool:
        has_token = bool((info.data.get("POLAR_ACCESS_TOKEN") or "").strip())

        if v is None or (isinstance(v, str) and not v.strip()):
            enabled = has_token
        elif v is False or (
            isinstance(v, str) and v.strip().lower() in ("false", "0", "no", "off")
        ):
            enabled = False
        elif v is True or (
            isinstance(v, str) and v.strip().lower() in ("true", "1", "yes", "on")
        ):
            enabled = True
        else:
            enabled = has_token

        if enabled:
            missing = [
                name
                for name in (
                    "POLAR_ACCESS_TOKEN",
                    "POLAR_WEBHOOK_SECRET",
                    "POLAR_ORGANIZATION_ID",
                )
                if not (info.data.get(name) or "").strip()
            ]
            if missing:
                raise ValueError(
                    "SUBSCRIPTIONS_ENABLED=true requires: " + ", ".join(missing)
                )
        return enabled

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.strip().lower() in ("production", "prod")

    @property
    def redis_key_namespace(self) -> str:
        if self.REDIS_KEY_PREFIX is not None:
            return self.REDIS_KEY_PREFIX.strip().strip(":")
        if self.is_production:
            return ""
        return self.ENVIRONMENT.strip().lower()

    @model_validator(mode="after")
    def _validate_production_polar(self) -> "Settings":
        if self.is_production:
            if not self.SUBSCRIPTIONS_ENABLED:
                # Fail closed: never hand every user a paid tier in production,
                # even when POLAR_SERVER was left at its sandbox default.
                self.SUBSCRIPTIONS_DEV_DEFAULT_TIER = "free"
            elif self.POLAR_SERVER != "production":
                raise ValueError(
                    "ENVIRONMENT=production with subscriptions enabled requires "
                    "POLAR_SERVER=production; sandbox test cards would unlock "
                    "paid tiers"
                )
        if not self.SUBSCRIPTIONS_ENABLED or self.POLAR_SERVER != "production":
            return self

        product_ids = [
            (self.POLAR_PRODUCT_TIER1_ID or "").strip(),
            (self.POLAR_PRODUCT_TIER2_ID or "").strip(),
        ]
        if not all(product_ids):
            raise ValueError(
                "Production subscriptions require all POLAR_PRODUCT_TIER*_ID values"
            )
        if len(set(product_ids)) != len(product_ids):
            raise ValueError("Production Polar product ids must be unique")

        success_base = str(self.POLAR_SUCCESS_URL_BASE or self.SERVER_HOST)
        if not success_base.lower().startswith("https://"):
            raise ValueError("Production Polar checkout success URL must use HTTPS")
        return self

    @field_validator("WHATSAPP_ENABLED", mode="before")
    def get_whatsapp_enabled(cls, v: bool, info: dict[str, Any]) -> bool:
        return bool(
            info.data.get("WHATSAPP_ACCESS_TOKEN")
            and info.data.get("WHATSAPP_PHONE_NUMBER_ID")
            and bool(info.data.get("WHATSAPP_VERIFY_TOKEN"))
        )

    @field_validator("AXIOM_ENABLED", mode="before")
    def get_axiom_enabled(cls, v: Any, info: dict[str, Any]) -> bool:
        has_token = bool(info.data.get("AXIOM_API_TOKEN"))
        if v is None or v == "":
            return has_token
        if isinstance(v, str):
            v = v.strip().lower() not in {"0", "false", "no", "off"}
        return bool(v) and has_token

    class Config:
        case_sensitive = True


settings = Settings()
