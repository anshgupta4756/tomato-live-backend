from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_database_url(value: str) -> str:
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://") :]
    elif value.startswith("postgresql://"):
        pass
    if value.startswith("postgresql://"):
        value = "postgresql+asyncpg://" + value[len("postgresql://") :]

    parts = urlsplit(value)
    query = parse_qs(parts.query, keep_blank_values=True)
    if "sslmode" in query:
        sslmode = query.pop("sslmode")[0]
        if sslmode in {"require", "verify-full", "verify-ca"}:
            query["ssl"] = ["require"]
    new_query = urlencode(query, doseq=True)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    APP_ENV: Literal["dev", "prod"] = "dev"
    DATABASE_URL: str = "postgresql+asyncpg://tomato:tomato@localhost:5433/tomato"
    REDIS_URL: str = "redis://localhost:6379/0"
    JWT_SECRET: str = "dev-only-secret-change-me"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    ENABLE_EVAL_HOOKS: bool = False
    PAYMENT_WEBHOOK_SECRET: str | None = None
    WEBHOOK_TOLERANCE_SECONDS: int = 300
    LOCATION_OFFLINE_SECONDS: int = 60
    SWEEP_INTERVAL_SECONDS: int = 15
    AVG_SPEED_KMPH: int = 20
    TRACK_HEARTBEAT_SECONDS: int = 15
    ADMIN_EMAIL: str | None = None
    ADMIN_PASSWORD: str | None = None
    LLM_API_KEY: str | None = None
    LLM_MODEL: str = "claude-haiku-5-5"
    LLM_TIMEOUT_SECONDS: float = 8.0
    DELAY_SLA_SECONDS: int = 2700
    DELAY_PAYMENT_SECONDS: int = 300
    DELAY_ACCEPT_SECONDS: int = 300
    DELAY_PREP_SECONDS: int = 900
    DELAY_PICKUP_SECONDS: int = 600
    SUPPORT_RATE_LIMIT_PER_MIN: int = 20
    AUTH_RATE_LIMIT_PER_MIN: int = 30
    REDIS_MAX_CONNECTIONS: int = 30
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5
    DISPATCH_RADIUS_M: int = 5000
    OFFER_TTL_SECONDS: int = 30
    DISPATCH_RETRY_SECONDS: int = 2
    DISPATCH_WORKERS: int = 4
    DISPATCH_WORKER_ENABLED: bool = True
    DISPATCH_MAX_ATTEMPTS: int = 300
    JOB_LOCK_TIMEOUT_SECONDS: int = 60
    DISPATCH_POLL_SECONDS: float = 0.5

    @model_validator(mode="after")
    def validate_environment(self) -> "Settings":
        if self.APP_ENV == "prod" and self.JWT_SECRET == "dev-only-secret-change-me":
            raise ValueError("JWT_SECRET is required in prod")
        if self.APP_ENV == "prod" and not self.PAYMENT_WEBHOOK_SECRET:
            raise ValueError("PAYMENT_WEBHOOK_SECRET is required in prod")
        self.DATABASE_URL = normalize_database_url(self.DATABASE_URL)
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
