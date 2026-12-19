"""Runtime configuration loaded only from environment variables."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEXUS_", env_file=".env", extra="ignore")

    env: str = "local"
    database_url: str = "postgresql+psycopg://nexus:nexus@127.0.0.1:55433/nexus_scm"
    redis_url: str = "redis://127.0.0.1:6379/0"
    trace_header: str = "X-Trace-Id"
    cors_origins: list[str] = []
    oidc_issuer: str = ""
    oidc_audience: str = "nexus-scm"
    oidc_jwks_url: str = ""
    oidc_dev_mode: bool = False
    object_store_endpoint: str = ""
    object_store_bucket: str = "nexus-scm"
    object_store_dir: str = "runtime/object_store"
    file_signing_secret: str = "nexus-local-file-signing-secret-change-in-production"
    upload_url_ttl_seconds: int = 900
    download_url_ttl_seconds: int = 600
    model_provider: str = "mock"
    model_base_url: str = ""
    model_name: str = "mock-governed"


@lru_cache
def get_settings() -> Settings:
    return Settings()
