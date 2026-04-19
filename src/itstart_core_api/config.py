from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="", extra="ignore")

    api_host: str = "0.0.0.0"
    api_port: int = 8000
    database_url: str = Field(
        "postgresql+asyncpg://itstart:itstart@localhost:5432/itstart",
        validation_alias="POSTGRES_DSN",
    )
    redis_url: str = "redis://localhost:6379/0"
    secret_key: str = "change-me"
    access_token_ttl_sec: int = 3600
    refresh_token_ttl_sec: int = 60 * 60 * 24 * 14
    allowed_login_ips: list[str] = Field(default_factory=list)
    sentry_dsn: str | None = None
    prometheus_port: int = 9090
    celery_broker_url: str = Field("redis://localhost:6379/0", validation_alias="CELERY_BROKER_URL")
    celery_result_backend: str | None = Field(None, validation_alias="CELERY_RESULT_BACKEND")
    publication_fallback_interval_minutes: int = 60
    parsers_poll_interval_minutes: int = 5
    parsers_workdir: str = "."
    publication_max_age_days: int = Field(
        90, validation_alias="PUBLICATION_MAX_AGE_DAYS"
    )
    publication_accept_missing_date: bool = Field(
        True, validation_alias="PUBLICATION_ACCEPT_MISSING_DATE"
    )
    delivery_v2_enabled: bool = Field(False, validation_alias="DELIVERY_V2_ENABLED")
    default_timezone_offset_min: int = Field(
        180, validation_alias="DEFAULT_TIMEZONE_OFFSET_MIN"
    )
    telegram_rate_limit_rps: int = Field(20, validation_alias="TELEGRAM_RATE_LIMIT_RPS")
    hh_employer_ids_raw: str = Field("", validation_alias="HH_EMPLOYER_IDS")
    hh_text_queries_raw: str = Field("", validation_alias="HH_TEXT_QUERIES")

    @property
    def hh_employer_ids(self) -> list[str]:
        return [e.strip() for e in self.hh_employer_ids_raw.split(",") if e.strip()]

    @property
    def hh_text_queries(self) -> list[str]:
        return [q.strip() for q in self.hh_text_queries_raw.split(",") if q.strip()]
    pgp_public_key: str | None = Field(None, validation_alias="PGP_PUBLIC_KEY")
    bot_token: str | None = Field(None, validation_alias="BOT_TOKEN")
    bot_channel_id: str | None = Field(None, validation_alias="BOT_CHANNEL_ID")
    admin_default_username: str | None = Field(None, validation_alias="ADMIN_DEFAULT_USERNAME")
    admin_default_password: str | None = Field(None, validation_alias="ADMIN_DEFAULT_PASSWORD")
    admin_default_role: str = Field("admin", validation_alias="ADMIN_DEFAULT_ROLE")


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
