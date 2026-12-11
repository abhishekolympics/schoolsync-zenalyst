"""Settings come from environment variables (and a local .env file, which is never committed)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(description="PostgreSQL URL of the service database")
    tenants_file: Path = Field(default=ROOT / "seed" / "tenants.json", description="API key -> school group map")
    db_pool_size: int = Field(default=10, ge=4, description="API connections; an activation that has to build "
                              "first holds 3 of them while it builds")
    build_workers: int = Field(default=2, ge=1, description="background build threads per service process")
    job_poll_seconds: float = Field(default=1.0, gt=0)
    stale_job_seconds: int = Field(default=120, ge=30, description="a running job with no heartbeat for this "
                                   "long (heartbeats come every 5 s) is assumed dead and queued again")
    statement_timeout_ms: int = Field(default=30_000, ge=0, description="API connections: PostgreSQL cancels a "
                                      "statement that runs longer than this and the request gets a 503. 0 = no "
                                      "limit. Builds lift it inside their own transactions")
    idle_in_transaction_timeout_ms: int = Field(default=60_000, ge=0, description="API connections: PostgreSQL "
                                                "ends a transaction left open and idle this long, releasing its "
                                                "locks, so a stuck request can't block a build's pointer swap. "
                                                "0 = no limit")
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
