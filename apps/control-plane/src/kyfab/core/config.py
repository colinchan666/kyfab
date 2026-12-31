"""Runtime configuration for the Kyfab control plane."""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

_DEFAULT_S3_ACCESS_KEY = "kyfab"
_DEFAULT_S3_SECRET_KEY = "kyfab-local-secret"
_DEFAULT_CREDENTIAL_TOKEN_PEPPER = "kyfab-local-credential-token-pepper"


class Settings(BaseSettings):
    """Environment-backed settings.

    Defaults are for local development only. Staging and production must override
    the local S3 credentials.
    """

    model_config = SettingsConfigDict(
        env_prefix="KYFAB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = "kyfab-control-plane"
    service_version: str = "0.1.0"
    environment: Environment = "local"
    dsh_baseline_version: str = "v0.3.0-rc.4"
    log_level: LogLevel = "INFO"
    api_v1_prefix: str = "/api/v1"
    docs_enabled: bool | None = None

    database_url: str = "postgresql+asyncpg://kyfab:kyfab@localhost:5432/kyfab"
    database_pool_size: int = Field(default=10, ge=1, le=100)
    database_max_overflow: int = Field(default=10, ge=0, le=100)

    redis_url: str = "redis://localhost:6379/0"

    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key_id: str = _DEFAULT_S3_ACCESS_KEY
    s3_secret_access_key: SecretStr = SecretStr(_DEFAULT_S3_SECRET_KEY)
    s3_bucket: str = "kyfab-local"
    s3_region: str = "us-east-1"

    infrastructure_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # OIDC is disabled until issuer/client/redirect settings are configured.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: SecretStr = SecretStr("")
    oidc_scopes: str = "openid email profile"
    oidc_redirect_uri: str = "http://localhost:8000/api/v1/auth/oidc/callback"
    oidc_desktop_redirect_uri: str = "kyfab://auth/callback"
    oidc_discovery_url: str | None = None
    oidc_http_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    oidc_metadata_cache_ttl_seconds: int = Field(default=300, ge=0, le=86_400)
    oidc_jwks_cache_ttl_seconds: int = Field(default=300, ge=0, le=86_400)
    oidc_clock_skew_seconds: int = Field(default=60, ge=0, le=300)

    auth_login_start_rate_limit: int = Field(default=30, ge=1, le=10_000)
    auth_login_start_rate_window_seconds: int = Field(default=60, ge=1, le=3600)
    auth_login_transaction_ttl_seconds: int = Field(default=600, ge=30, le=3600)
    auth_login_ticket_ttl_seconds: int = Field(default=60, ge=10, le=300)
    auth_access_token_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    auth_refresh_token_ttl_seconds: int = Field(default=2_592_000, ge=3600, le=7_776_000)

    credential_token_issuer: str = "http://localhost:8000"
    credential_token_audience: str = "kyfab-control-plane"
    credential_signing_jwk: SecretStr = SecretStr("")
    credential_verification_jwks: SecretStr = SecretStr("[]")
    credential_token_pepper: SecretStr = SecretStr(_DEFAULT_CREDENTIAL_TOKEN_PEPPER)
    runtime_registration_token_ttl_seconds: int = Field(default=600, ge=30, le=3600)
    node_credential_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    run_token_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    idempotency_ttl_seconds: int = Field(default=86_400, ge=60, le=604_800)
    # Agent Gateway socket guards (REV-18): a connection must present
    # node.hello within the timeout, and each connection is limited to a
    # token-bucket frame rate so a flooding node cannot monopolize the
    # event loop.
    gateway_hello_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    gateway_frame_rate_per_second: float = Field(default=50.0, gt=0, le=10_000)
    gateway_frame_burst: int = Field(default=200, ge=1, le=100_000)
    # H-01 rev 2 recovery sweep cadence (0 disables the background loop;
    # the driver entry / reconciler.reconcile_once remain callable).
    worker_start_reconcile_interval_seconds: float = Field(default=5.0, ge=0, le=3600)

    outbox_batch_size: int = Field(default=100, ge=1, le=1000)
    notification_worker_batch_size: int = Field(default=100, ge=1, le=1000)

    @property
    def docs_are_enabled(self) -> bool:
        if self.docs_enabled is not None:
            return self.docs_enabled
        return self.environment != "production"

    @property
    def oidc_is_configured(self) -> bool:
        """Whether the control plane has a usable confidential-client configuration."""

        return bool(
            self.oidc_issuer
            and self.oidc_client_id
            and self.oidc_client_secret.get_secret_value()
            and self.oidc_redirect_uri
            and self.oidc_desktop_redirect_uri
        )

    @property
    def oidc_discovery_endpoint(self) -> str:
        """Return the explicit discovery URL or derive it from the issuer."""

        if self.oidc_discovery_url:
            return self.oidc_discovery_url
        return f"{self.oidc_issuer.rstrip('/')}/.well-known/openid-configuration"

    @model_validator(mode="after")
    def validate_non_local_credentials(self) -> Self:
        if self.environment in {"staging", "production"}:
            uses_local_credentials = (
                self.s3_access_key_id == _DEFAULT_S3_ACCESS_KEY
                or self.s3_secret_access_key.get_secret_value() == _DEFAULT_S3_SECRET_KEY
            )
            if uses_local_credentials:
                raise ValueError(
                    "staging and production must configure non-default object storage credentials"
                )
            if self.credential_token_pepper.get_secret_value() == _DEFAULT_CREDENTIAL_TOKEN_PEPPER:
                raise ValueError(
                    "staging and production must configure a non-default credential token pepper"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance."""

    return Settings()
