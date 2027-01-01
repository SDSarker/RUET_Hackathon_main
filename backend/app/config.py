"""Settings, read once from the environment (or the repository's `.env` while developing)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    city_url: str = "http://localhost:12027"
    city_key: str = ""
    database_url: str = ""

    gemini_api_key: str = ""
    gemini_model: str = "gemini-helium"
    # Used when the main model fails or is rate limited.
    gemini_fallback_model: str = "gemini-3.5-flash-lite"

    admin_email: str = "admin@goldenhour.test"
    admin_password: str = ""
    session_hours: int = 24
    cookie_secure: bool = False


@lru_cache
def settings() -> Settings:
    return Settings()
