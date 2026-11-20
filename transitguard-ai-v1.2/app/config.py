"""Application configuration, loaded from environment variables / .env."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "TransitGuard AI"
    app_version: str = "1.2.0"  # 1.0 base app · 1.1 AI assistant · 1.2 Claude/S3/SNS SOS/procedures
    environment: str = "development"  # development | production | test

    # Security
    secret_key: str = "change-me-in-production-use-a-long-random-string"
    access_token_minutes: int = 600  # one shift
    attachment_encryption_key: str = ""  # Fernet key; derived from secret_key if empty
    cors_origins: str = "http://localhost:5173,http://localhost:8080"

    # Database
    database_url: str = "postgresql+psycopg://transitguard:transitguard@localhost:5432/transitguard"

    # AI providers (all optional; rule-based fallback always available)
    # auto = first configured of: anthropic -> openai -> gemini
    ai_provider: str = "auto"  # auto | anthropic | openai | gemini | rules
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-5-5"
    openai_api_key: str = ""
    openai_model: str = "gpt-6-luna"
    openai_reasoning_effort: str = "none"  # none | low | medium — 'none' is fastest/cheapest for short answers
    openai_transcribe_model: str = "gpt-transcribe"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    ai_timeout_seconds: float = 20.0
    # Prices in USD per million tokens, used to show the cost of each AI call (check the provider's pricing page)
    price_anthropic_input: float = 0.10
    price_anthropic_output: float = 0.50
    price_openai_input: float = 0.10
    price_openai_output: float = 0.50
    price_gemini_input: float = 0.0
    price_gemini_output: float = 0.0
    usd_to_gbp: float = 0.75

    # Weather
    weather_api_base: str = "https://api.open-meteo.com/v1/forecast"
    weather_poll_minutes: int = 15
    weather_background_enabled: bool = True

    # Email (optional)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "transitguard@localhost"
    smtp_use_tls: bool = True

    # Storage: local folder (default) or any S3-compatible bucket (AWS S3, Cloudflare R2, Backblaze B2)
    storage_backend: str = "local"  # local | s3
    upload_dir: str = "./data/uploads"
    max_upload_mb: int = 10
    s3_bucket: str = ""
    s3_region: str = "eu-west-2"  # London — keeps driver data in the UK
    s3_endpoint_url: str = ""  # blank for AWS; set for R2/B2
    s3_prefix: str = "transitguard/"
    aws_access_key_id: str = ""  # leave blank to use an IAM role / AWS profile
    aws_secret_access_key: str = ""
    gps_retention_days: int = 90

    # SOS alerting (AWS SNS). With SNS disabled, pushes/SMS are logged as "simulated" — in-app alerts still work.
    sns_enabled: bool = False
    sns_region: str = "eu-west-2"
    sns_sms_sender_id: str = "TGuard"
    sos_reply_wait_seconds: int = 60
    sos_radius_km: str = "5,20,0"  # stage radii; 0 = all on-shift colleagues
    location_ping_seconds: int = 30

    # Sessions
    sessions_reset_on_startup: bool = False  # true = everyone is signed out whenever the server restarts

    # Rate limits (requests per minute)
    rate_limit_login: int = 10
    rate_limit_reports: int = 30

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def upload_path(self) -> Path:
        p = Path(self.upload_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p


@lru_cache
def get_settings() -> Settings:
    return Settings()
