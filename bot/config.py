from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Annotated, Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_TELEGRAM_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_SECRET_FIELD_NAMES = frozenset(
    {
        "BOT_TOKEN",
        "DATABASE_URL",
        "WEBHOOK_SECRET",
        "CRON_SECRET",
        "ENCRYPTION_KEY",
        "YOOKASSA_SECRET_KEY",
        "SBP_SECRET_KEY",
        "SBP_WEBHOOK_SECRET",
    }
)


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    BOT_TOKEN: str = Field(..., min_length=10, description="Telegram Bot API token")
    DATABASE_URL: str = Field(
        ...,
        min_length=10,
        description="Cloud PostgreSQL connection URL (postgresql+asyncpg://...)",
    )
    AUTO_INIT_DB: bool = Field(
        default=False,
        description="Run DDL create_all automatically on startup/webhook requests",
    )
    ADMIN_IDS: Annotated[list[int], NoDecode] = Field(
        default_factory=list,
        description="List of platform super-admin Telegram user IDs",
    )
    WEBHOOK_URL: str = Field(
        ...,
        min_length=8,
        description="Public HTTPS base URL of the Vercel deployment",
    )
    WEBHOOK_SECRET: str = Field(
        ...,
        min_length=8,
        max_length=256,
        description="Secret token for Telegram X-Telegram-Bot-Api-Secret-Token verification",
    )
    CRON_SECRET: str = Field(
        ...,
        min_length=8,
        description="Bearer token sent by Vercel Cron in Authorization header",
    )
    ENCRYPTION_KEY: str | None = Field(
        default=None,
        description=(
            "32-byte URL-safe base64 Fernet key used to encrypt sensitive payment "
            "credentials stored in the database"
        ),
    )
    YOOKASSA_SHOP_ID: str | None = Field(
        default=None,
        description="Platform YooKassa shopId for selling bot owner SaaS access via SBP",
    )
    YOOKASSA_SECRET_KEY: str | None = Field(
        default=None,
        description="Platform YooKassa secretKey for selling bot owner SaaS access via SBP",
    )
    SBP_ENABLED: bool = Field(
        default=False,
        description="Enable SBP (RUB) payments alongside Telegram Stars",
    )
    SBP_PROVIDER: str = Field(
        default="mock",
        description="SBP payment provider identifier (mock, yookassa, tinkoff, robokassa, etc.)",
    )
    SBP_SHOP_ID: str | None = Field(
        default=None,
        description="Merchant/Shop ID for the configured SBP payment gateway",
    )
    SBP_SECRET_KEY: str | None = Field(
        default=None,
        description="API secret key for the configured SBP payment gateway",
    )
    SBP_WEBHOOK_SECRET: str | None = Field(
        default=None,
        description="Secret used to verify incoming SBP payment webhooks",
    )
    SBP_RETURN_URL: str | None = Field(
        default=None,
        description="Optional return URL after SBP payment redirect",
    )

    @field_validator("ADMIN_IDS", mode="before")
    @classmethod
    def parse_admin_ids(cls, value: Any) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, int):
            return [value]
        if isinstance(value, (list, tuple, set)):
            return [int(item) for item in value]
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                if not isinstance(parsed, list):
                    raise ValueError("ADMIN_IDS JSON value must be a list of integers")
                return [int(item) for item in parsed]
            return [int(part.strip()) for part in raw.split(",") if part.strip()]
        raise ValueError(f"Unsupported ADMIN_IDS format: {type(value)!r}")

    @field_validator("WEBHOOK_URL")
    @classmethod
    def validate_webhook_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned.startswith("https://"):
            raise ValueError("WEBHOOK_URL must start with https:// (required by Telegram Bot API)")
        return cleaned

    @field_validator("WEBHOOK_SECRET")
    @classmethod
    def validate_webhook_secret(cls, value: str) -> str:
        cleaned = value.strip()
        if not _TELEGRAM_SECRET_RE.fullmatch(cleaned):
            raise ValueError(
                "WEBHOOK_SECRET must contain only A-Z, a-z, 0-9, '_' and '-' (1-256 chars)"
            )
        return cleaned

    @field_validator(
        "ENCRYPTION_KEY",
        "YOOKASSA_SHOP_ID",
        "YOOKASSA_SECRET_KEY",
        "SBP_SHOP_ID",
        "SBP_SECRET_KEY",
        "SBP_WEBHOOK_SECRET",
        "SBP_RETURN_URL",
        mode="before",
    )
    @classmethod
    def normalize_optional_str(cls, value: Any) -> Any:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @property
    def effective_platform_yookassa_shop_id(self) -> str | None:
        return self.YOOKASSA_SHOP_ID or self.SBP_SHOP_ID

    @property
    def effective_platform_yookassa_secret_key(self) -> str | None:
        return self.YOOKASSA_SECRET_KEY or self.SBP_SECRET_KEY

    @property
    def has_platform_yookassa(self) -> bool:
        return bool(
            self.effective_platform_yookassa_shop_id
            and self.effective_platform_yookassa_secret_key
        )

    @property
    def yookassa_webhook_endpoint(self) -> str:
        """Full YooKassa webhook URL pointing to /api/payments/yookassa/webhook."""
        base = self.WEBHOOK_URL.removesuffix("/api/webhook").rstrip("/")
        return f"{base}/api/payments/yookassa/webhook"

    @property
    def webapp_url(self) -> str:
        """Public HTTPS URL for the Telegram Mini App (/webapp)."""
        base = self.WEBHOOK_URL.removesuffix("/api/webhook").rstrip("/")
        return f"{base}/webapp"

    def require_encryption_key(self) -> str:
        """Return validated Fernet ENCRYPTION_KEY or raise a clear error if unset/invalid."""
        from bot.utils.crypto import require_encryption_key

        return require_encryption_key(self.ENCRYPTION_KEY)

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        for key, value in super().__repr_args__():
            if key in _SECRET_FIELD_NAMES and value is not None:
                yield key, "***"
            else:
                yield key, value

    @property
    def webhook_endpoint(self) -> str:
        """Full Telegram webhook URL pointing to /api/webhook."""
        if self.WEBHOOK_URL.endswith("/api/webhook"):
            return self.WEBHOOK_URL
        return f"{self.WEBHOOK_URL}/api/webhook"


def load_settings() -> Settings:
    """Create and validate Settings instance."""
    return Settings()
