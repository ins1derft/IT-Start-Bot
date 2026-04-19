from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="", extra="ignore")

    bot_token: str = "change-me"
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = Field(
        "postgresql+asyncpg://itstart:itstart@localhost:5432/itstart",
        validation_alias="POSTGRES_DSN",
    )
    sentry_dsn: str | None = None
    bot_channel_id: str | None = None
    # Новое каноническое имя. Старое BOT_PROXY_URL поддерживается для обратной
    # совместимости — см. _fallback_proxy_url.
    telegram_proxy_url: str | None = Field(None, validation_alias="TELEGRAM_PROXY_URL")
    bot_proxy_url: str | None = Field(None, validation_alias="BOT_PROXY_URL")

    @model_validator(mode="after")
    def _fallback_proxy_url(self) -> "Settings":
        if not self.telegram_proxy_url and self.bot_proxy_url:
            self.telegram_proxy_url = self.bot_proxy_url
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
