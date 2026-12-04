from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class SBPCreateResult:
    """Result returned by an SBP provider when creating a payment link."""

    external_id: str
    payment_url: str
    status: str = "pending"


@dataclass(slots=True)
class SBPWebhookEvent:
    """Normalized event parsed and verified from an incoming SBP webhook."""

    external_id: str
    status: str
    amount: int | None = None
    raw_payload: dict[str, Any] | None = None


class SBPProviderError(RuntimeError):
    """Raised when an SBP payment provider request fails or is misconfigured."""


class SBPWebhookVerificationError(SBPProviderError):
    """Raised when an incoming SBP webhook signature or payload fails verification."""


class BaseSBPProvider(ABC):
    """Abstract base class for pluggable SBP (RUB) payment gateway providers."""

    provider_name: str = "sbp"

    @abstractmethod
    async def create_payment(
        self,
        order_id: int,
        amount_rub: int,
        description: str,
        return_url: str,
    ) -> SBPCreateResult:
        """Create a payment at the gateway and return its external ID and redirect/QR URL."""

    @abstractmethod
    async def check_status(self, external_id: str) -> str:
        """Query the gateway for the normalized payment status (pending/paid/canceled/failed)."""

    @abstractmethod
    def verify_and_parse_webhook(
        self,
        headers: Mapping[str, str],
        body: bytes,
    ) -> SBPWebhookEvent:
        """Verify webhook authenticity and parse it into a normalized ``SBPWebhookEvent``."""
