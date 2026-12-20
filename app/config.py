"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed runtime settings sourced from environment or local .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Pack Artwork Checker"
    app_env: str = Field(default="development")
    secret_key: str = Field(default="dev-insecure-placeholder-change-me")
    rule_engine_version: str = Field(default="1.0.0")

    # Database (Supabase PostgreSQL in production; SQLite supported for local tests)
    database_url: str = Field(default="sqlite:///./local_dev.db")

    # Session cookie settings
    session_cookie_name: str = Field(default="pac_session")
    session_cookie_secure: bool = Field(default=False)
    session_ttl_hours: int = Field(default=24, ge=1, le=720)

    # Supabase Storage
    supabase_url: str = Field(default="")
    supabase_service_role_key: str = Field(default="")
    supabase_storage_bucket: str = Field(default="artworks")

    # Resend email API
    resend_api_key: str = Field(default="")
    resend_from_email: str = Field(default="onboarding@resend.dev")

    # Extraction / OCR tuning (safe defaults for 512MB Render instance)
    omp_num_threads: int = Field(default=1, ge=1, le=8)
    ocr_confidence_threshold: float = Field(default=0.70, ge=0.0, le=1.0)

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
