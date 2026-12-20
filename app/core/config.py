from pathlib import Path
from typing import Any

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[2]
INSECURE_DEFAULT_SECRETS = {
    "change_this_secret_in_production",
    "change_this_webhook_secret",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        extra="ignore",
    )

    environment: str = "development"
    app_name: str = "Tiffin / Mess Subscription API"
    api_prefix: str = "/api/v1"
    app_timezone: str = "Asia/Kolkata"

    database_url: str = "postgresql://postgres:postgres@localhost:5432/tiffin"

    secret_key: str = "change_this_secret_in_production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = Field(default=1440, gt=0)

    razorpay_webhook_secret: str = "change_this_webhook_secret"
    allow_direct_payment: bool = True
    frontend_origins: list[str] | str = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ],
        validation_alias=AliasChoices("FRONTEND_ORIGINS", "FRONTEND_ORIGIN"),
    )
    uploads_dir: str = str(BACKEND_DIR / "uploads")
    max_photo_upload_bytes: int = 5 * 1024 * 1024
    meal_cancellation_cutoff_hour: int = Field(default=22, ge=0, le=23)

    otp_code_length: int = Field(default=6, ge=4, le=8)
    otp_expiry_minutes: int = Field(default=10, gt=0)
    otp_resend_after_seconds: int = Field(default=60, ge=0)
    otp_max_attempts: int = Field(default=5, gt=0)

    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str | None = None
    smtp_use_tls: bool = True

    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_from_number: str | None = None

    @field_validator("frontend_origins", mode="before")
    @classmethod
    def parse_frontend_origins(cls, value: Any):
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @model_validator(mode="after")
    def validate_security_settings(self):
        if "*" in self.frontend_origins:
            raise ValueError("Wildcard '*' is not permitted in FRONTEND_ORIGINS when credentials are enabled.")
        if self.environment.lower() == "production":
            if self.secret_key in INSECURE_DEFAULT_SECRETS or len(self.secret_key) < 32:
                raise ValueError("SECRET_KEY must be set to a strong secret (>=32 chars) in production.")
            if self.razorpay_webhook_secret in INSECURE_DEFAULT_SECRETS:
                raise ValueError("RAZORPAY_WEBHOOK_SECRET must be changed from its default in production.")
        return self


settings = Settings()
