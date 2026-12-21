"""Runtime configuration for the Kyfab control plane."""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

_DEFAULT_S3_ACCESS_KEY = "kyfab"
_DEFAULT_S3_SECRET_KEY = "kyfab-local-secret"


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

    @property
    def docs_are_enabled(self) -> bool:
        if self.docs_enabled is not None:
            return self.docs_enabled
        return self.environment != "production"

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
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance."""

    return Settings()
