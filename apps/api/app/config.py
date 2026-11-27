"""Typed runtime configuration for the LILOs API."""

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, ClassVar

from cryptography.fernet import Fernet
from pydantic import Field, HttpUrl, PostgresDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class EnvironmentName(StrEnum):
    """Supported application environments."""

    LOCAL = "local"
    TEST = "test"
    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"


class LogLevel(StrEnum):
    """Supported application log levels."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class Settings(BaseSettings):
    """Validated settings loaded from environment variables and an optional `.env` file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        env_prefix="LILOS_",
        extra="ignore",
        frozen=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )

    environment: EnvironmentName = Field(
        default=EnvironmentName.LOCAL,
        validation_alias="LILOS_ENV",
    )
    log_level: LogLevel = LogLevel.INFO
    api_title: Annotated[str, Field(min_length=1, max_length=100)] = "LILOs Platform API"
    api_version: Annotated[
        str,
        Field(min_length=1, max_length=32, pattern=r"^[0-9A-Za-z][0-9A-Za-z.+-]*$"),
    ] = "0.1.0"
    release: Annotated[str, Field(min_length=1, max_length=64)] = "development"
    trace_sample_rate: Annotated[float, Field(ge=0, le=1)] = 0.1
    telemetry_export_endpoint: HttpUrl | None = None
    database_url: PostgresDsn | None = None
    migration_database_url: PostgresDsn | None = None
    test_database_url: PostgresDsn | None = None
    database_connect_timeout_seconds: Annotated[float, Field(gt=0, le=30)] = 5.0
    database_pool_size: Annotated[int, Field(ge=1, le=10)] = 2
    database_max_overflow: Annotated[int, Field(ge=0, le=10)] = 0
    # Worker and scheduler connections only. They have no request deadline or health
    # check, so every database wait is bounded. The statement timeout sits well above
    # any single query a job runs; it does not limit how long a job or crawl may take.
    background_database_connect_timeout_seconds: Annotated[float, Field(gt=0, le=60)] = 10.0
    background_database_statement_timeout_seconds: Annotated[float, Field(ge=1, le=600)] = 120.0
    background_database_command_timeout_seconds: Annotated[float, Field(ge=2, le=900)] = 150.0
    background_database_pool_recycle_seconds: Annotated[int, Field(ge=60, le=86_400)] = 900
    background_database_keepalive_idle_seconds: Annotated[int, Field(ge=5, le=600)] = 30
    background_database_keepalive_interval_seconds: Annotated[int, Field(ge=1, le=120)] = 10
    background_database_keepalive_count: Annotated[int, Field(ge=1, le=20)] = 3
    # A polling loop that records no progress for this long makes the process exit.
    worker_watchdog_stall_seconds: Annotated[float, Field(ge=60, le=3_600)] = 300.0
    scheduler_watchdog_stall_seconds: Annotated[float, Field(ge=60, le=3_600)] = 180.0
    internal_admin_routes_enabled: bool = False
    provider_writes_enabled: bool = False
    google_provider_mode: Annotated[str, Field(pattern=r"^(live|fixture)$")] = "live"
    staging_supabase_project_ref: Annotated[str, Field(pattern=r"^[a-z0-9]{20}$")] | None = None
    production_supabase_project_ref: Annotated[str, Field(pattern=r"^[a-z0-9]{20}$")] | None = None
    staging_github_repository: (
        Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")] | None
    ) = None
    staging_github_installation_id: Annotated[str, Field(pattern=r"^[1-9][0-9]*$")] | None = None
    staging_github_path_prefix: str = ""
    staging_github_base_branch: str = "main"
    staging_live_google_organization_ids: str = ""
    staging_forbidden_secret_sha256: str = ""

    web_origins: Annotated[str, Field(max_length=2_048)] = ""
    supabase_auth_issuer: HttpUrl | None = None
    supabase_auth_audience: Annotated[str, Field(min_length=1, max_length=128)] = "authenticated"
    supabase_auth_jwks_url: HttpUrl | None = None
    supabase_auth_allowed_algorithms: str = "ES256,RS256"
    supabase_auth_jwks_cache_seconds: Annotated[int, Field(ge=60, le=86_400)] = 900
    supabase_auth_jwks_stale_seconds: Annotated[int, Field(ge=60, le=86_400)] = 3_600
    supabase_auth_clock_skew_seconds: Annotated[int, Field(ge=0, le=300)] = 60
    supabase_auth_max_token_bytes: Annotated[int, Field(ge=1_024, le=65_536)] = 16_384

    # Supabase Storage (private buckets, e.g. gbp-media). The service-role key is server-only:
    # it is never returned by an API and objects are only ever exposed as short-lived signed URLs.
    supabase_url: HttpUrl | None = None
    supabase_service_role_key: (
        Annotated[SecretStr, Field(min_length=20, max_length=4_096)] | None
    ) = None

    google_oauth_client_id: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    google_oauth_client_secret: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    google_oauth_redirect_uri: HttpUrl | None = None
    console_origin: HttpUrl | None = None
    google_pagespeed_api_key: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    google_drive_service_account_json: (
        Annotated[str, Field(min_length=2, max_length=50_000)] | None
    ) = None

    # Optional external SEO enrichment provider. LILOs remains operational
    # without it; when configured it can enrich deterministic crawl/GSC data.
    dataforseo_login: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    dataforseo_password: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    dataforseo_base_url: Annotated[str, Field(min_length=1, max_length=512)] = (
        "https://api.dataforseo.com/v3"
    )

    secret_encryption_key: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    secret_encryption_key_version: Annotated[int, Field(ge=1)] = 1

    # GitHub App (normal production publishing). The private key is the PEM
    # string configured in the secret manager; it is never committed and never
    # returned by any API. Installation access tokens are minted server-side
    # from the installation id and never persisted.
    github_app_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    github_app_client_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    github_app_slug: Annotated[
        str,
        Field(
            min_length=1,
            max_length=100,
            pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
        ),
    ] = "lilos-growth-operations"
    github_app_private_key: Annotated[str, Field(min_length=1, max_length=20_000)] | None = None
    github_app_installation_redirect_uri: HttpUrl | None = None

    # ── AI Gateway ──────────────────────────────────────────────────────
    ai_provider: Annotated[str, Field(min_length=1, max_length=64)] = "deterministic"
    ai_hermes_base_url: Annotated[
        str | None,
        Field(min_length=1, max_length=512, validation_alias="LILOS_HERMES_BASE_URL"),
    ] = None
    ai_hermes_api_key: Annotated[
        str | None,
        Field(min_length=8, max_length=512, validation_alias="LILOS_HERMES_API_KEY"),
    ] = None
    ai_hermes_model: Annotated[
        str,
        Field(min_length=1, max_length=128, validation_alias="LILOS_HERMES_MODEL"),
    ] = "hermes-agent"
    ai_hermes_timeout_seconds: Annotated[
        float,
        Field(gt=0, le=600, validation_alias="LILOS_HERMES_TIMEOUT_SECONDS"),
    ] = 120.0
    hermes_tool_api_key: Annotated[
        str | None,
        Field(min_length=32, max_length=512, validation_alias="LILOS_HERMES_TOOL_API_KEY"),
    ] = None
    hermes_runtime_release: Annotated[
        str | None,
        Field(min_length=1, max_length=128, validation_alias="LILOS_HERMES_RUNTIME_RELEASE"),
    ] = None
    hermes_agent_event_limit: Annotated[int, Field(ge=25, le=2_000)] = 500
    hermes_agent_event_retention_days: Annotated[int, Field(ge=1, le=365)] = 30
    hermes_agent_session_retention_days: Annotated[int, Field(ge=1, le=365)] = 30
    worker_concurrency: Annotated[int, Field(ge=1, le=8)] = 3
    ai_openrouter_api_key: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=255,
            validation_alias="LILOS_OPENROUTER_API_KEY",
        ),
    ] = None
    ai_openrouter_base_url: Annotated[
        str,
        Field(min_length=1, max_length=512, validation_alias="LILOS_OPENROUTER_BASE_URL"),
    ] = "https://openrouter.ai/api/v1"
    ai_default_model: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    ai_task_model_overrides: Annotated[str, Field(max_length=4_096)] = ""
    # JSON map of task_key → provider key, overriding ``ai_provider`` per task.
    # Exists because the two providers are not interchangeable: see
    # DIRECT_GENERATION_TASK_KEYS in apps.api.app.ai.factory.
    ai_task_provider_overrides: Annotated[str, Field(max_length=4_096)] = ""
    # Default HTTP timeout, used only when a request carries no maximum_latency_ms.
    ai_timeout_seconds: Annotated[float, Field(gt=0, le=300)] = 60.0
    # Ceiling on any per-request maximum_latency_ms.
    ai_max_timeout_seconds: Annotated[float, Field(gt=0, le=600)] = 300.0
    ai_max_output_tokens: Annotated[int, Field(ge=1, le=32_768)] = 2_000
    # The configured content model reasons before it answers, and reasoning counts
    # against max_tokens. A budget too small cuts the JSON off mid-object. These leave
    # headroom for the thinking plus the full answer (a 1,400+ word article as JSON).
    ai_content_max_output_tokens: Annotated[int, Field(ge=2_000, le=32_768)] = 16_000
    ai_plan_max_output_tokens: Annotated[int, Field(ge=2_000, le=32_768)] = 8_000
    ai_maximum_cost_microunits: Annotated[int, Field(ge=0, le=10_000_000)] = 200_000
    service_name: ClassVar[str] = "lilos-api"

    @model_validator(mode="after")
    def reject_unsafe_internal_admin_routes(self) -> "Settings":
        """Allow temporary bootstrap routes only in explicitly enabled local or test runtimes."""
        if self.internal_admin_routes_enabled and self.environment not in {
            EnvironmentName.LOCAL,
            EnvironmentName.TEST,
        }:
            raise ValueError(
                "Internal administrative routes may be enabled only in local or test environments"
            )
        return self

    @model_validator(mode="after")
    def validate_background_database_timeouts(self) -> "Settings":
        """Each limit must fire before the one that backs it up."""
        # A dead pooled connection can use up a command timeout on its pre-ping and then
        # a connect timeout on its replacement before the loop sees an error.
        longest_database_wait = (
            self.background_database_command_timeout_seconds
            + self.background_database_connect_timeout_seconds
        )
        if not (
            self.background_database_statement_timeout_seconds
            < self.background_database_command_timeout_seconds
            and longest_database_wait
            < min(self.worker_watchdog_stall_seconds, self.scheduler_watchdog_stall_seconds)
        ):
            raise ValueError(
                "Background database timeouts must satisfy statement timeout < command "
                "timeout, and command plus connect timeout < worker and scheduler "
                "watchdog stall thresholds"
            )
        return self

    @model_validator(mode="after")
    def validate_environment_isolation(self) -> "Settings":
        if (
            self.environment is EnvironmentName.PRODUCTION
            and self.google_provider_mode == "fixture"
        ):
            raise ValueError("Production refuses fixture providers")
        if self.environment is EnvironmentName.STAGING:
            from apps.api.app.staging.isolation import require_supabase_database

            project = self.staging_supabase_project_ref
            if (
                not project
                or not self.production_supabase_project_ref
                or project == self.production_supabase_project_ref
            ):
                raise ValueError("Staging requires distinct approved Supabase project identities")
            for value in (self.database_url, self.migration_database_url):
                if value is not None:
                    require_supabase_database(str(value), project)
            if self.database_url is None:
                raise ValueError("Staging database is required")
            origin = f"https://{project}.supabase.co/auth/v1"
            if (
                str(self.supabase_auth_issuer).rstrip("/") != origin
                or str(self.supabase_auth_jwks_url) != f"{origin}/.well-known/jwks.json"
            ):
                raise ValueError("Staging Auth must use the approved staging project")
            if self.secret_encryption_key is None:
                raise ValueError("Staging requires an independent encryption key")
            import hashlib
            import re
            from uuid import UUID

            forbidden = self.staging_forbidden_secret_sha256.split(",")
            if not forbidden or any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in forbidden):
                raise ValueError(
                    "Staging requires production secret fingerprints for reuse rejection"
                )
            for secret in (
                self.secret_encryption_key,
                self.google_oauth_client_secret,
                self.github_app_private_key,
                self.ai_hermes_api_key,
                self.hermes_tool_api_key,
                self.ai_openrouter_api_key,
            ):
                if secret and hashlib.sha256(secret.encode()).hexdigest() in forbidden:
                    raise ValueError("Staging refuses production secret reuse")
            for item in self.staging_live_google_organization_ids.split(","):
                if item:
                    UUID(item)

            if self.provider_writes_enabled and not all(
                (
                    self.staging_github_repository,
                    self.staging_github_installation_id,
                    self.staging_github_path_prefix,
                )
            ):
                raise ValueError(
                    "Staging writes require a fixed GitHub repository/installation/path"
                )
            if (
                self.staging_github_repository
                and self.staging_github_repository.lower() == "lilosg/lilos-growth"
            ):
                raise ValueError("Production canary repository cannot be a staging target")
            prefix = self.staging_github_path_prefix
            if prefix and (
                not prefix.endswith("/")
                or prefix.startswith("/")
                or any(part in {".", "..", ""} for part in prefix[:-1].split("/"))
                or "%" in prefix
                or "\\" in prefix
            ):
                raise ValueError("Staging path must be a normalized directory prefix")
        return self

    @field_validator("console_origin")
    @classmethod
    def validate_console_origin(cls, value: HttpUrl | None) -> HttpUrl | None:
        if value is not None and (
            value.scheme != "https"
            or value.path not in (None, "", "/")
            or value.query
            or value.fragment
            or value.username
            or value.password
        ):
            raise ValueError("LILOS_CONSOLE_ORIGIN must be a bare HTTPS origin")
        return value

    @field_validator("web_origins")
    @classmethod
    def validate_web_origins(cls, value: str) -> str:
        origins = tuple(item.strip() for item in value.split(",") if item.strip())
        for origin in origins:
            parsed = HttpUrl(origin)
            if parsed.path not in (None, "", "/") or parsed.query or parsed.fragment:
                raise ValueError("LILOS_WEB_ORIGINS entries must be bare origins, not URLs")
        return ",".join(dict.fromkeys(origins))

    @field_validator("supabase_auth_allowed_algorithms")
    @classmethod
    def validate_auth_algorithms(cls, value: str) -> str:
        algorithms = tuple(item.strip() for item in value.split(",") if item.strip())
        if not algorithms or set(algorithms) - {"ES256", "RS256"}:
            raise ValueError("Supabase authentication algorithms must be ES256 and/or RS256")
        return ",".join(dict.fromkeys(algorithms))

    @model_validator(mode="after")
    def validate_authentication_configuration(self) -> "Settings":
        if self.supabase_auth_jwks_stale_seconds < self.supabase_auth_jwks_cache_seconds:
            raise ValueError("JWKS stale allowance must not be shorter than its fresh cache")
        for value, name in (
            (self.supabase_auth_issuer, "SUPABASE_AUTH_ISSUER"),
            (self.supabase_auth_jwks_url, "SUPABASE_AUTH_JWKS_URL"),
        ):
            if value is not None and value.scheme != "https":
                raise ValueError(f"{name} must use HTTPS")
        return self

    @model_validator(mode="after")
    def validate_production_web_origins(self) -> "Settings":
        if self.environment is EnvironmentName.PRODUCTION:
            for origin in self.allowed_web_origins():
                if not origin.startswith("https://"):
                    raise ValueError("LILOS_WEB_ORIGINS entries must use HTTPS in production")
        return self

    @model_validator(mode="after")
    def validate_production_observability(self) -> "Settings":
        if self.environment is EnvironmentName.PRODUCTION:
            if self.release == "development":
                raise ValueError("production requires an immutable release identifier")
            if self.telemetry_export_endpoint is None:
                raise ValueError("production requires a telemetry export endpoint")
        return self

    @field_validator("secret_encryption_key")
    @classmethod
    def validate_secret_encryption_key(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            Fernet(value.encode("utf-8"))
        except ValueError as exc:
            raise ValueError(
                "LILOS_SECRET_ENCRYPTION_KEY must be a base64 urlsafe 32-byte Fernet key"
            ) from exc
        return value

    def reject_production_secret(self, value: str) -> None:
        """Reject known production credentials without logging their values."""
        if self.environment is EnvironmentName.STAGING:
            import hashlib

            if hashlib.sha256(
                value.encode()
            ).hexdigest() in self.staging_forbidden_secret_sha256.split(","):
                raise ValueError("Staging refuses production secret reuse")

    def application_database_url(self) -> str | None:
        """Return the application URL using SQLAlchemy's asyncpg dialect."""
        return _normalize_postgresql_url(self.database_url)

    def alembic_database_url(self) -> str | None:
        """Return the migration URL, falling back to the application URL."""
        return _normalize_postgresql_url(self.migration_database_url or self.database_url)

    def integration_test_database_url(self) -> str | None:
        """Return the isolated PostgreSQL URL reserved for integration tests."""
        return _normalize_postgresql_url(self.test_database_url)

    def allowed_web_origins(self) -> tuple[str, ...]:
        return tuple(origin for origin in self.web_origins.split(",") if origin)

    def authentication_algorithms(self) -> tuple[str, ...]:
        return tuple(self.supabase_auth_allowed_algorithms.split(","))

    def require_authentication_urls(self) -> tuple[str, str]:
        if self.supabase_auth_issuer is None or self.supabase_auth_jwks_url is None:
            raise ValueError("Supabase authentication issuer and JWKS URL must be configured")
        return str(self.supabase_auth_issuer).rstrip("/"), str(self.supabase_auth_jwks_url)

    def ai_task_model_map(self) -> dict[str, str]:
        """Parse LILOS_AI_TASK_MODEL_OVERRIDES as a JSON map of task_key → model."""
        raw = self.ai_task_model_overrides.strip()
        if not raw:
            return {}
        import json

        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("LILOS_AI_TASK_MODEL_OVERRIDES must be a JSON object")
        return {str(k): str(v) for k, v in parsed.items()}

    def ai_task_provider_map(self) -> dict[str, str]:
        """Parse LILOS_AI_TASK_PROVIDER_OVERRIDES as a JSON map of task_key → provider."""
        raw = self.ai_task_provider_overrides.strip()
        if not raw:
            return {}
        import json

        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("LILOS_AI_TASK_PROVIDER_OVERRIDES must be a JSON object")
        return {str(k): str(v).strip().lower() for k, v in parsed.items()}


def _normalize_postgresql_url(value: PostgresDsn | None) -> str | None:
    if value is None:
        return None
    url = value.unicode_string()
    if url.startswith("postgresql+asyncpg://"):
        return url
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+asyncpg://", 1)
    raise ValueError("PostgreSQL URLs must use the asyncpg driver")


@lru_cache
def get_settings() -> Settings:
    """Load and cache process settings."""
    return Settings()
