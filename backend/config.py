import os
import logging
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_DEFAULT_JWT_PLACEHOLDER = "supersecretkey_please_change_in_production"


class Settings(BaseSettings):
    ENV: str = "development"
    DEBUG: bool = False

    DATABASE_URL: str = "sqlite:///./test.db"
    TEST_DATABASE_URL: str = "sqlite:///./test_suite.db"

    JWT_SECRET_KEY: str = _DEFAULT_JWT_PLACEHOLDER
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    COOKIE_SAMESITE: str = "lax"

    DEEPGRAM_API_KEY: str = ""

    # Rate limits (per minute) — configurable via environment variables
    CHAT_RATE_LIMIT_PER_MIN: int = 30
    IMAGE_RATE_LIMIT_PER_MIN: int = 8
    UPLOAD_RATE_LIMIT_PER_MIN: int = 15

    # Global request body cap (16 MB covers base64 image payloads and file uploads)
    MAX_REQUEST_BODY_BYTES: int = 16 * 1024 * 1024

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()

if (
    settings.JWT_SECRET_KEY == _DEFAULT_JWT_PLACEHOLDER
    and os.getenv("ENV", settings.ENV).lower() == "production"
):
    logger.critical(
        "[Security] JWT_SECRET_KEY is using the default placeholder in production! "
        "Set a strong random JWT_SECRET_KEY environment variable immediately."
    )
