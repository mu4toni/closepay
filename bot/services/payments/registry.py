from __future__ import annotations

import hmac
import json
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from bot.config import Settings
from bot.services.payments.base import (
    BaseSBPProvider,
    SBPCreateResult,
    SBPProviderError,
    SBPWebhookEvent,
    SBPWebhookVerificationError,
)
from bot.services.payments.yookassa import YooKassaClient
from bot.utils.crypto import mask_secret


def _get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


class MockSBPProvider(BaseSBPProvider):
    """Deterministic SBP provider for local development and testing."""

    provider_name = "mock"

    def __init__(
        self,
        *,
        base_url: str = "https://example.com/sbp",
        webhook_secret: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._webhook_secret = webhook_secret

    def __repr__(self) -> str:
        return f"MockSBPProvider(base_url={self._base_url!r})"

    async def create_payment(
        self,
        order_id: int,
        amount_rub: int,
        description: str,
        return_url: str,
    ) -> SBPCreateResult:
        external_id = f"mock_sbp_{order_id}_{uuid.uuid4().hex[:8]}"
        return SBPCreateResult(
            external_id=external_id,
            payment_url=f"{self._base_url}?order_id={order_id}&external_id={external_id}&amount={amount_rub}",
            status="pending",
        )

    async def check_status(self, external_id: str) -> str:
        return "paid"

    def verify_and_parse_webhook(
        self,
        headers: Mapping[str, str],
        body: bytes,
    ) -> SBPWebhookEvent:
        if self._webhook_secret:
            provided = _get_header_ci(headers, "X-SBP-Webhook-Secret") or ""
            if not hmac.compare_digest(
                provided.encode("utf-8"),
                self._webhook_secret.encode("utf-8"),
            ):
                raise SBPWebhookVerificationError("Invalid mock SBP webhook secret.")

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SBPWebhookVerificationError("Invalid JSON webhook payload.") from exc

        if not isinstance(payload, dict):
            raise SBPWebhookVerificationError("Webhook payload must be a JSON object.")

        external_id = str(payload.get("external_id") or "").strip()
        status = str(payload.get("status") or "paid").strip().lower()
        if not external_id:
            raise SBPWebhookVerificationError("Webhook payload missing external_id.")

        raw_amount = payload.get("amount")
        amount = int(raw_amount) if isinstance(raw_amount, (int, float)) else None
        return SBPWebhookEvent(
            external_id=external_id,
            status=status,
            amount=amount,
            raw_payload=payload,
        )


class YooKassaSBPProvider(BaseSBPProvider):
    """YooKassa REST API v3 provider for SBP (RUB) payments backed by ``YooKassaClient``."""

    provider_name = "yookassa"

    def __init__(
        self,
        *,
        shop_id: str,
        secret_key: str,
        webhook_secret: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._client = YooKassaClient(
            shop_id=shop_id,
            secret_key=secret_key,
            timeout_seconds=timeout_seconds,
        )
        self._shop_id = shop_id.strip()
        self._secret_key_masked = mask_secret(secret_key)
        self._webhook_secret = webhook_secret

    def __repr__(self) -> str:
        return (
            f"YooKassaSBPProvider(shop_id={self._shop_id!r}, "
            f"secret_key={self._secret_key_masked!r})"
        )

    @staticmethod
    def _map_status(raw_status: str) -> str:
        return YooKassaClient.map_status(raw_status)

    async def create_payment(
        self,
        order_id: int,
        amount_rub: int,
        description: str,
        return_url: str,
    ) -> SBPCreateResult:
        payment_id, payment_url = await self._client.create_sbp_payment(
            amount_rub=amount_rub,
            description=description,
            return_url=return_url,
            metadata={"order_id": str(order_id)},
        )
        return SBPCreateResult(
            external_id=payment_id,
            payment_url=payment_url,
            status="pending",
        )

    async def check_status(self, external_id: str) -> str:
        info = await self._client.get_payment(external_id)
        return self._map_status(info.status)

    def verify_and_parse_webhook(
        self,
        headers: Mapping[str, str],
        body: bytes,
    ) -> SBPWebhookEvent:
        if self._webhook_secret:
            provided = (
                _get_header_ci(headers, "X-SBP-Webhook-Secret")
                or _get_header_ci(headers, "Authorization", )
                or ""
            )
            if provided.lower().startswith("bearer "):
                provided = provided[7:].strip()
            if not hmac.compare_digest(
                provided.encode("utf-8"),
                self._webhook_secret.encode("utf-8"),
            ):
                raise SBPWebhookVerificationError("Invalid YooKassa webhook secret.")

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SBPWebhookVerificationError("Invalid JSON webhook payload.") from exc

        if not isinstance(payload, dict):
            raise SBPWebhookVerificationError("Webhook payload must be a JSON object.")

        obj = payload.get("object")
        if not isinstance(obj, dict):
            raise SBPWebhookVerificationError("YooKassa webhook missing 'object' field.")

        external_id = str(obj.get("id") or "").strip()
        if not external_id:
            raise SBPWebhookVerificationError("YooKassa webhook missing payment id.")

        raw_status = str(obj.get("status") or "pending")
        amount_value: int | None = None
        amount_obj = obj.get("amount")
        if isinstance(amount_obj, dict) and amount_obj.get("value") is not None:
            try:
                amount_value = int(float(str(amount_obj["value"])))
            except ValueError:
                amount_value = None

        return SBPWebhookEvent(
            external_id=external_id,
            status=self._map_status(raw_status),
            amount=amount_value,
            raw_payload=payload,
        )


ProviderFactory = Callable[[Settings], BaseSBPProvider]
_PROVIDER_REGISTRY: dict[str, ProviderFactory] = {}


def register_sbp_provider(name: str, factory: ProviderFactory) -> None:
    """Register an SBP provider factory under a normalized lowercase name."""
    _PROVIDER_REGISTRY[name.strip().lower()] = factory


def _build_mock_provider(settings: Settings) -> BaseSBPProvider:
    return MockSBPProvider(
        base_url=settings.SBP_RETURN_URL or settings.WEBHOOK_URL,
        webhook_secret=settings.SBP_WEBHOOK_SECRET,
    )


def _build_yookassa_provider(settings: Settings) -> BaseSBPProvider:
    shop_id = settings.effective_platform_yookassa_shop_id
    secret_key = settings.effective_platform_yookassa_secret_key
    if not shop_id or not secret_key:
        raise SBPProviderError(
            "YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY (или SBP_SHOP_ID / SBP_SECRET_KEY) "
            "must be configured for YooKassa."
        )
    return YooKassaSBPProvider(
        shop_id=shop_id,
        secret_key=secret_key,
        webhook_secret=settings.SBP_WEBHOOK_SECRET,
    )


register_sbp_provider("mock", _build_mock_provider)
register_sbp_provider("yookassa", _build_yookassa_provider)


def get_sbp_provider(settings: Settings) -> BaseSBPProvider:
    """Instantiate the configured SBP provider from ``Settings``."""
    if not settings.SBP_ENABLED:
        raise SBPProviderError("SBP payments are disabled (SBP_ENABLED=false).")

    key = settings.SBP_PROVIDER.strip().lower()
    factory = _PROVIDER_REGISTRY.get(key)
    if factory is None:
        available = ", ".join(sorted(_PROVIDER_REGISTRY))
        raise SBPProviderError(
            f"Unsupported SBP_PROVIDER: {settings.SBP_PROVIDER!r}. Available: {available}"
        )
    return factory(settings)
