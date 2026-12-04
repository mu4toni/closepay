from __future__ import annotations

import base64
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from bot.services.payments.base import SBPProviderError
from bot.utils.crypto import decrypt_secret, mask_secret, redact_secrets

if TYPE_CHECKING:
    from bot.config import Settings
    from bot.database.models import Channel

YOOKASSA_API_BASE = "https://api.yookassa.ru/v3"
YOOKASSA_PAYMENTS_URL = f"{YOOKASSA_API_BASE}/payments"
YOOKASSA_ME_URL = f"{YOOKASSA_API_BASE}/me"

_SAFE_PAYMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


@dataclass(slots=True)
class YooKassaPaymentInfo:
    """Normalized payment record returned by ``GET /v3/payments/{id}``."""

    payment_id: str
    status: str
    paid: bool
    confirmation_url: str | None = None
    amount_value: str | None = None
    currency: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass(slots=True)
class YooKassaAccountInfo:
    """Shop account details returned by ``GET /v3/me``."""

    account_id: str
    status: str
    test: bool = False


class YooKassaClient:
    """Async REST API v3 client for YooKassa SBP (RUB) payments.

    Never logs or exposes ``secret_key`` in representations or error messages.
    """

    def __init__(
        self,
        *,
        shop_id: str,
        secret_key: str,
        timeout_seconds: float = 15.0,
    ) -> None:
        cleaned_shop_id = shop_id.strip()
        cleaned_secret_key = secret_key.strip()
        if not cleaned_shop_id or not cleaned_secret_key:
            raise SBPProviderError("shopId и secretKey ЮKassa не могут быть пустыми.")
        self._shop_id = cleaned_shop_id
        self._secret_key = cleaned_secret_key
        self._timeout = timeout_seconds

    @property
    def shop_id(self) -> str:
        return self._shop_id

    def __repr__(self) -> str:
        return (
            f"YooKassaClient(shop_id={self._shop_id!r}, "
            f"secret_key={mask_secret(self._secret_key)!r})"
        )

    def _sanitize_error(self, message: str) -> str:
        basic_token = base64.b64encode(
            f"{self._shop_id}:{self._secret_key}".encode("utf-8")
        ).decode("ascii")
        return redact_secrets(message, (self._secret_key, basic_token))

    @staticmethod
    def map_status(raw_status: str) -> str:
        """Map YooKassa payment status to internal ``PaymentStatus`` value."""
        normalized = raw_status.strip().lower()
        if normalized == "succeeded":
            return "paid"
        if normalized == "canceled":
            return "canceled"
        return "pending"

    async def create_sbp_payment(
        self,
        *,
        amount_rub: int,
        description: str,
        return_url: str,
        metadata: dict[str, Any] | None = None,
        idempotence_key: str | None = None,
    ) -> tuple[str, str]:
        """Create an SBP payment via ``POST /v3/payments`` and return ``(payment_id, confirmation_url)``."""
        if amount_rub <= 0:
            raise SBPProviderError("Сумма платежа ЮKassa должна быть больше 0.")

        payload: dict[str, Any] = {
            "amount": {
                "value": f"{amount_rub:.2f}",
                "currency": "RUB",
            },
            "capture": True,
            "payment_method_data": {
                "type": "sbp",
            },
            "confirmation": {
                "type": "redirect",
                "return_url": return_url,
            },
            "description": description[:128],
            "metadata": {str(k): str(v) for k, v in (metadata or {}).items()},
        }
        headers = {
            "Idempotence-Key": idempotence_key or str(uuid.uuid4()),
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(
                auth=(self._shop_id, self._secret_key),
                timeout=self._timeout,
            ) as client:
                resp = await client.post(
                    YOOKASSA_PAYMENTS_URL,
                    json=payload,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise SBPProviderError(
                self._sanitize_error(f"YooKassa create_sbp_payment HTTP error: {exc}")
            ) from exc

        if resp.status_code >= 400:
            raise SBPProviderError(
                self._sanitize_error(
                    f"YooKassa create_sbp_payment failed ({resp.status_code}): {resp.text[:400]}"
                )
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise SBPProviderError("YooKassa returned invalid JSON on create_sbp_payment.") from exc

        payment_id = str(data.get("id") or "").strip()
        confirmation = data.get("confirmation")
        confirmation_url = (
            str(confirmation.get("confirmation_url") or "").strip()
            if isinstance(confirmation, dict)
            else ""
        )
        if not payment_id or not confirmation_url:
            raise SBPProviderError(
                "Ответ ЮKassa не содержит id платежа или confirmation.confirmation_url."
            )

        return payment_id, confirmation_url

    async def get_payment(self, payment_id: str) -> YooKassaPaymentInfo:
        """Fetch live payment details via ``GET /v3/payments/{payment_id}``."""
        cleaned_id = payment_id.strip()
        if not _SAFE_PAYMENT_ID_RE.fullmatch(cleaned_id):
            raise SBPProviderError("Некорректный идентификатор платежа ЮKassa.")

        url = f"{YOOKASSA_PAYMENTS_URL}/{cleaned_id}"
        try:
            async with httpx.AsyncClient(
                auth=(self._shop_id, self._secret_key),
                timeout=self._timeout,
            ) as client:
                resp = await client.get(url)
        except httpx.HTTPError as exc:
            raise SBPProviderError(
                self._sanitize_error(f"YooKassa get_payment HTTP error: {exc}")
            ) from exc

        if resp.status_code >= 400:
            raise SBPProviderError(
                self._sanitize_error(
                    f"YooKassa get_payment failed ({resp.status_code}): {resp.text[:400]}"
                )
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise SBPProviderError("YooKassa returned invalid JSON on get_payment.") from exc

        resolved_id = str(data.get("id") or cleaned_id).strip()
        status = str(data.get("status") or "pending").strip().lower()
        paid = bool(data.get("paid", False))

        confirmation = data.get("confirmation")
        confirmation_url = (
            str(confirmation.get("confirmation_url") or "").strip() or None
            if isinstance(confirmation, dict)
            else None
        )
        amount = data.get("amount")
        amount_value = (
            str(amount.get("value")).strip()
            if isinstance(amount, dict) and amount.get("value") is not None
            else None
        )
        currency = (
            str(amount.get("currency")).strip().upper()
            if isinstance(amount, dict) and amount.get("currency") is not None
            else None
        )
        raw_metadata = data.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else None

        return YooKassaPaymentInfo(
            payment_id=resolved_id,
            status=status,
            paid=paid,
            confirmation_url=confirmation_url,
            amount_value=amount_value,
            currency=currency,
            metadata=metadata,
        )

    async def verify_credentials(
        self,
    ) -> tuple[bool, YooKassaAccountInfo | None, str | None]:
        """Validate shopId and secretKey via ``GET /v3/me``.

        Returns ``(is_valid, account_info, error_message)``.
        """
        try:
            async with httpx.AsyncClient(
                auth=(self._shop_id, self._secret_key),
                timeout=self._timeout,
            ) as client:
                resp = await client.get(YOOKASSA_ME_URL)
        except httpx.HTTPError as exc:
            return (
                False,
                None,
                self._sanitize_error(f"Не удалось подключиться к API ЮKassa: {exc}"),
            )

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                data = {}
            account_info = YooKassaAccountInfo(
                account_id=str(data.get("account_id") or self._shop_id),
                status=str(data.get("status") or "enabled"),
                test=bool(data.get("test", False)),
            )
            return True, account_info, None

        if resp.status_code in {401, 403}:
            return (
                False,
                None,
                "Неверный shopId или secretKey — ЮKassa отклонила авторизацию (HTTP 401/403).",
            )

        return (
            False,
            None,
            self._sanitize_error(
                f"ЮKassa вернула ошибку HTTP {resp.status_code}. Проверьте ключи и повторите попытку."
            ),
        )


def build_platform_yookassa_client(settings: Settings) -> YooKassaClient:
    """Instantiate ``YooKassaClient`` using the platform's own credentials from Settings."""
    shop_id = settings.effective_platform_yookassa_shop_id
    secret_key = settings.effective_platform_yookassa_secret_key
    if not shop_id or not secret_key:
        raise SBPProviderError(
            "Платформенная ЮKassa не настроена (YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY)."
        )
    return YooKassaClient(shop_id=shop_id, secret_key=secret_key)


def build_channel_yookassa_client(channel: Channel, settings: Settings) -> YooKassaClient:
    """Instantiate ``YooKassaClient`` using a channel owner's encrypted credentials."""
    if not channel.yookassa_shop_id or not channel.yookassa_secret_key_enc:
        raise SBPProviderError(
            f"Для канала #{channel.id} не подключена ЮKassa."
        )
    secret_key = decrypt_secret(channel.yookassa_secret_key_enc, settings.ENCRYPTION_KEY)
    return YooKassaClient(shop_id=channel.yookassa_shop_id, secret_key=secret_key)
