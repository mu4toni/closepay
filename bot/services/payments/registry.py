from __future__ import annotations

import hmac
import json
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from bot.config import Settings
from bot.services.payments.base import (
    BaseSBPProvider,
    SBPCreateResult,
    SBPProviderError,
    SBPWebhookEvent,
    SBPWebhookVerificationError,
)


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
    """YooKassa REST API v3 provider for SBP (RUB) payments using ``httpx``."""

    provider_name = "yookassa"
    _BASE_URL = "https://api.yookassa.ru/v3/payments"

    def __init__(
        self,
        *,
        shop_id: str,
        secret_key: str,
        webhook_secret: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._shop_id = shop_id
        self._secret_key = secret_key
        self._webhook_secret = webhook_secret
        self._timeout = timeout_seconds

    @staticmethod
    def _map_status(raw_status: str) -> str:
        normalized = raw_status.strip().lower()
        if normalized == "succeeded":
            return "paid"
        if normalized == "canceled":
            return "canceled"
        return "pending"

    async def create_payment(
        self,
        order_id: int,
        amount_rub: int,
        description: str,
        return_url: str,
    ) -> SBPCreateResult:
        payload: dict[str, Any] = {
            "amount": {
                "value": f"{amount_rub:.2f}",
                "currency": "RUB",
            },
            "payment_method_data": {
                "type": "sbp",
            },
            "confirmation": {
                "type": "redirect",
                "return_url": return_url,
            },
            "capture": True,
            "description": description[:128],
            "metadata": {
                "order_id": str(order_id),
            },
        }
        headers = {
            "Idempotence-Key": f"paybot-sbp-{order_id}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(
            auth=(self._shop_id, self._secret_key),
            timeout=self._timeout,
        ) as client:
            resp = await client.post(self._BASE_URL, json=payload, headers=headers)
            if resp.status_code >= 400:
                raise SBPProviderError(
                    f"YooKassa create_payment failed ({resp.status_code}): {resp.text}"
                )
            data = resp.json()

        external_id = str(data.get("id") or "")
        confirmation = data.get("confirmation") or {}
        payment_url = str(confirmation.get("confirmation_url") or "")
        if not external_id or not payment_url:
            raise SBPProviderError("YooKassa response missing id or confirmation_url.")

        return SBPCreateResult(
            external_id=external_id,
            payment_url=payment_url,
            status=self._map_status(str(data.get("status") or "pending")),
        )

    async def check_status(self, external_id: str) -> str:
        url = f"{self._BASE_URL}/{external_id}"
        async with httpx.AsyncClient(
            auth=(self._shop_id, self._secret_key),
            timeout=self._timeout,
        ) as client:
            resp = await client.get(url)
            if resp.status_code >= 400:
                raise SBPProviderError(
                    f"YooKassa check_status failed ({resp.status_code}): {resp.text}"
                )
            data = resp.json()

        return self._map_status(str(data.get("status") or "pending"))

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
    if not settings.SBP_SHOP_ID or not settings.SBP_SECRET_KEY:
        raise SBPProviderError(
            "SBP_SHOP_ID and SBP_SECRET_KEY must be configured for YooKassa."
        )
    return YooKassaSBPProvider(
        shop_id=settings.SBP_SHOP_ID,
        secret_key=settings.SBP_SECRET_KEY,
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
