from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import Settings
from bot.database import requests as db
from bot.database.models import (
    Channel,
    Payment,
    PaymentScope,
    PaymentStatus,
    PlatformTariff,
    SubscriptionStatus,
    Tariff,
    User,
)
from bot.runtime import BotRuntime, get_runtime
from bot.services import (
    SBPProviderError,
    YooKassaClient,
    build_channel_yookassa_client,
    build_platform_yookassa_client,
    check_subscriptions,
    fulfill_paid_subscription,
    kick_user_from_channel,
)
from bot.utils import (
    MINUTES_PER_DAY,
    CryptoError,
    build_channel_deeplink,
    escape_html,
    format_duration,
    parse_duration_input,
    utcnow,
)
from bot.utils.webapp_auth import get_db_session, get_webapp_user

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webapp"])

_WEBAPP_INDEX_PATH = Path(__file__).resolve().parent.parent / "webapp" / "index.html"
_MIN_RUB_PRICE = 1
_MAX_RUB_PRICE = 1_000_000
_MIN_STARS_PRICE = 1
_MAX_STARS_PRICE = 100_000
_MAX_GRANT_DAYS = 3650
_USERNAME_RE = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{3,31})$")


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class PaySbpRequest(BaseModel):
    tariff_id: int = Field(..., gt=0)


class CreateTariffRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    price_rub: int | None = Field(default=None, ge=0, le=_MAX_RUB_PRICE)
    price_stars: int | None = Field(default=None, ge=0, le=_MAX_STARS_PRICE)
    duration_input: str | None = Field(default=None, max_length=64)
    duration_minutes: int | None = Field(default=None, ge=0, le=5_788_800)


class CreatePlatformTariffRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    price_rub: int | None = Field(default=None, ge=0, le=_MAX_RUB_PRICE)
    price_stars: int | None = Field(default=None, ge=0, le=_MAX_STARS_PRICE)
    duration_input: str | None = Field(default=None, max_length=64)
    duration_minutes: int | None = Field(default=None, ge=0, le=5_788_800)
    sort_order: int = Field(default=0, ge=-1000, le=1000)


class UpdatePlatformTariffRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    price_rub: int | None = Field(default=None, ge=0, le=_MAX_RUB_PRICE)
    price_stars: int | None = Field(default=None, ge=0, le=_MAX_STARS_PRICE)
    duration_input: str | None = Field(default=None, max_length=64)
    duration_minutes: int | None = Field(default=None, ge=0, le=5_788_800)
    is_active: bool | None = None
    sort_order: int | None = Field(default=None, ge=-1000, le=1000)


class GrantPlatformAccessRequest(BaseModel):
    identifier: str = Field(..., min_length=1, max_length=64)
    duration_input: str = Field(..., min_length=1, max_length=64)


# ---------------------------------------------------------------------------
# Serialization & authorization helpers
# ---------------------------------------------------------------------------


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_channel_sbp_enabled(channel: Channel, settings: Settings) -> bool:
    return bool(channel.has_yookassa and settings.ENCRYPTION_KEY)


def _is_channel_stars_enabled(channel: Channel, settings: Settings) -> bool:
    return bool(channel.owner is not None and channel.owner.telegram_id in settings.ADMIN_IDS)


def _serialize_tariff(
    tariff: Tariff,
    *,
    include_stars: bool = False,
    can_delete: bool | None = None,
) -> dict[str, Any]:
    effective_minutes = tariff.effective_duration_minutes
    payload: dict[str, Any] = {
        "id": tariff.id,
        "channel_id": tariff.channel_id,
        "name": tariff.name,
        "price_rub": tariff.price_rub,
        "price_stars": tariff.price_stars if include_stars else None,
        "duration_days": tariff.duration_days,
        "duration_minutes": effective_minutes,
        "duration_label": format_duration(effective_minutes),
        "is_active": tariff.is_active,
    }
    if can_delete is not None:
        payload["can_delete"] = can_delete
    return payload


def _serialize_platform_tariff(tariff: PlatformTariff) -> dict[str, Any]:
    effective_minutes = tariff.effective_duration_minutes
    return {
        "id": tariff.id,
        "name": tariff.name,
        "description": tariff.description,
        "price_rub": tariff.price_rub,
        "price_stars": tariff.price_stars,
        "duration_days": tariff.duration_days,
        "duration_minutes": effective_minutes,
        "duration_label": format_duration(effective_minutes),
        "is_active": tariff.is_active,
        "sort_order": tariff.sort_order,
    }


async def _resolve_bot_username(runtime: BotRuntime) -> str:
    try:
        return await runtime.get_bot_username()
    except Exception as exc:
        logger.warning("Could not resolve bot_username for WebApp: %s", exc)
        return ""


async def _resolve_sbp_return_url(runtime: BotRuntime) -> str:
    if runtime.settings.SBP_RETURN_URL:
        return runtime.settings.SBP_RETURN_URL
    bot_username = await _resolve_bot_username(runtime)
    if bot_username:
        return f"https://t.me/{bot_username}"
    return runtime.settings.webapp_url


async def require_super_admin(
    user: User = Depends(get_webapp_user),
) -> User:
    """FastAPI dependency permitting only root super-admins listed in settings.ADMIN_IDS."""
    runtime = get_runtime()
    if user.telegram_id not in runtime.settings.ADMIN_IDS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Доступ разрешён только супер-администраторам платформы.",
        )
    return user


def _parse_grant_duration_input(raw: str) -> int | None:
    """Parse flexible duration for manual platform access grant.

    Accepts ``'0'`` (lifetime), a single positive integer number of days
    (e.g. ``'30'`` -> 30 days), or the 3-part ``'MM DD MIN'`` syntax.
    """
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        days = int(cleaned)
        if days == 0:
            return 0
        if 1 <= days <= _MAX_GRANT_DAYS:
            return days * MINUTES_PER_DAY
        return None
    return parse_duration_input(cleaned)


async def _build_admin_data(session: AsyncSession) -> dict[str, Any]:
    """Assemble super-admin dashboard payload: platform stats, all SaaS tariffs, all channels."""
    stats = await db.get_platform_stats(session)
    all_platform_tariffs = await db.get_platform_tariffs(session, active_only=False)
    all_channels = await db.get_all_channels(session, limit=200, offset=0)

    channels_payload: list[dict[str, Any]] = []
    for ch in all_channels:
        active_subs = await db.count_active_subscribers(session, ch.id)
        channels_payload.append(
            {
                "id": ch.id,
                "tg_channel_id": ch.tg_channel_id,
                "title": ch.title,
                "is_active": ch.is_active,
                "is_public": ch.is_public,
                "has_yookassa": ch.has_yookassa,
                "owner_id": ch.owner_id,
                "owner_telegram_id": ch.owner.telegram_id if ch.owner is not None else None,
                "owner_username": ch.owner.username if ch.owner is not None else None,
                "owner_full_name": (
                    ch.owner.full_name if ch.owner is not None else f"User #{ch.owner_id}"
                ),
                "active_subscribers": active_subs,
            }
        )

    return {
        "stats": stats,
        "platform_tariffs": [
            _serialize_platform_tariff(t) for t in all_platform_tariffs
        ],
        "channels": channels_payload,
    }


async def _require_owner_channel(
    session: AsyncSession,
    user: User,
    channel_id: int,
    settings: Settings,
) -> Channel:
    if not await db.has_platform_access(session, user.telegram_id, settings.ADMIN_IDS):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Доступ к кабинету владельца не активен. Оформите подписку на платформу.",
        )

    channel = await db.get_owner_channel(
        session,
        channel_id,
        user.id,
        include_tariffs=True,
    )
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Канал не найден или у вас нет прав на управление им.",
        )
    return channel


async def _create_single_use_invite(
    runtime: BotRuntime,
    *,
    tg_channel_id: int,
    subscription_id: int,
) -> str | None:
    try:
        invite = await runtime.bot.create_chat_invite_link(
            chat_id=tg_channel_id,
            member_limit=1,
            name=f"Sub #{subscription_id}"[:32],
        )
        return invite.invite_link
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.error(
            "Failed to create invite link for tg_channel_id=%s (sub=%s): %s",
            tg_channel_id,
            subscription_id,
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# 1. Serve Mini App frontend
# ---------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
@router.get("/webapp", response_class=HTMLResponse)
async def serve_webapp() -> HTMLResponse:
    """Serve the single-file Telegram Mini App HTML frontend."""
    if not _WEBAPP_INDEX_PATH.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="WebApp frontend (webapp/index.html) not found.",
        )
    html_content = _WEBAPP_INDEX_PATH.read_text(encoding="utf-8")
    return HTMLResponse(
        content=html_content,
        headers={"Cache-Control": "no-cache"},
    )


# ---------------------------------------------------------------------------
# 2. Bootstrap & Channel Paywall
# ---------------------------------------------------------------------------


@router.get("/api/webapp/bootstrap")
async def webapp_bootstrap(
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Return initial user state, subscriptions, public catalog, and owner cabinet data."""
    runtime = get_runtime()
    settings = runtime.settings
    bot_username = await _resolve_bot_username(runtime)
    now = utcnow()

    is_super_admin = user.telegram_id in settings.ADMIN_IDS
    is_admin = bool(user.is_admin or is_super_admin)
    has_platform_access = await db.has_platform_access(
        session,
        user.telegram_id,
        settings.ADMIN_IDS,
    )
    platform_sub = await db.get_platform_subscription(session, user.id)

    platform_sub_payload: dict[str, Any] | None = None
    platform_access_expires_at: str | None = None
    if platform_sub is not None:
        platform_access_expires_at = None if is_admin else _iso_utc(platform_sub.expires_at)
        platform_sub_payload = {
            "id": platform_sub.id,
            "status": platform_sub.status,
            "expires_at": _iso_utc(platform_sub.expires_at),
            "tariff_id": platform_sub.tariff_id,
            "tariff_name": (
                platform_sub.tariff.name
                if platform_sub.tariff is not None
                else None
            ),
        }

    # User subscriptions
    user_subs = await db.get_user_subscriptions(session, user.id)
    subscriptions_payload: list[dict[str, Any]] = []
    for sub in user_subs:
        is_sub_active = sub.status == SubscriptionStatus.ACTIVE.value and (
            sub.expires_at is None or sub.expires_at > now
        )
        subscriptions_payload.append(
            {
                "id": sub.id,
                "channel_id": sub.channel_id,
                "channel_title": (
                    sub.channel.title
                    if sub.channel is not None
                    else f"Канал #{sub.channel_id}"
                ),
                "channel_is_active": (
                    bool(sub.channel.is_active) if sub.channel is not None else False
                ),
                "tariff_id": sub.tariff_id,
                "tariff_name": sub.tariff.name if sub.tariff is not None else "Тариф",
                "status": (
                    SubscriptionStatus.ACTIVE.value
                    if is_sub_active
                    else SubscriptionStatus.EXPIRED.value
                ),
                "expires_at": _iso_utc(sub.expires_at),
                "invite_link": None,
            }
        )

    # Public channel catalog (only channels with at least one active payable SBP tariff)
    public_channels_raw = await db.get_public_channels(session, limit=20, offset=0)
    public_channels_payload: list[dict[str, Any]] = []
    for ch in public_channels_raw:
        sbp_ok = _is_channel_sbp_enabled(ch, settings)
        active_tariffs = [t for t in ch.tariffs if t.is_active]
        rub_prices = [t.price_rub for t in active_tariffs if sbp_ok and (t.price_rub or 0) > 0]
        if not rub_prices:
            continue
        public_channels_payload.append(
            {
                "id": ch.id,
                "title": ch.title,
                "description": ch.description,
                "min_price_rub": min(rub_prices),
                "sbp_enabled": sbp_ok,
            }
        )

    # Owner channels (when platform access is active) vs Platform tariffs (when paywalled)
    owner_channels_payload: list[dict[str, Any]] = []
    platform_tariffs_payload: list[dict[str, Any]] = []

    if has_platform_access:
        owner_channels = await db.get_owner_channels(session, user.id)
        for ch in owner_channels:
            tariffs = await db.get_channel_tariffs(session, ch.id, active_only=False)
            stats = await db.get_channel_stats(session, ch.id)
            serialized_tariffs: list[dict[str, Any]] = []
            for t in tariffs:
                sub_cnt = await db.count_tariff_subscriptions(session, t.id)
                pay_cnt = await db.count_tariff_payments(session, t.id)
                serialized_tariffs.append(
                    _serialize_tariff(
                        t,
                        include_stars=is_super_admin,
                        can_delete=(sub_cnt == 0 and pay_cnt == 0),
                    )
                )

            deeplink = (
                build_channel_deeplink(bot_username, ch.id)
                if bot_username
                else f"ch_{ch.id}"
            )
            owner_channels_payload.append(
                {
                    "id": ch.id,
                    "title": ch.title,
                    "description": ch.description,
                    "is_active": ch.is_active,
                    "is_public": ch.is_public,
                    "has_yookassa": ch.has_yookassa,
                    "sbp_enabled": _is_channel_sbp_enabled(ch, settings),
                    "deeplink": deeplink,
                    "active_subscribers": stats.active_subscribers,
                    "lifetime_subscribers": stats.lifetime_subscribers,
                    "revenue_30d_rub": stats.revenue_30d_rub,
                    "total_revenue_rub": stats.total_revenue_rub,
                    "tariffs": serialized_tariffs,
                }
            )
    else:
        platform_tariffs = await db.get_platform_tariffs(session, active_only=True)
        platform_tariffs_payload = [
            _serialize_platform_tariff(t) for t in platform_tariffs
        ]

    admin_data = await _build_admin_data(session) if is_super_admin else None

    return {
        "bot_username": bot_username,
        "user": {
            "id": user.id,
            "telegram_id": user.telegram_id,
            "username": user.username,
            "full_name": user.full_name,
            "is_admin": is_admin,
            "is_super_admin": is_super_admin,
        },
        "is_super_admin": is_super_admin,
        "has_platform_access": has_platform_access,
        "platform_access_expires_at": platform_access_expires_at,
        "platform_subscription": platform_sub_payload,
        "platform_sbp_enabled": settings.has_platform_yookassa,
        "platform_tariffs": platform_tariffs_payload,
        "subscriptions": subscriptions_payload,
        "public_channels": public_channels_payload,
        "channels": owner_channels_payload,
        "owner_channels": owner_channels_payload,
        "admin_data": admin_data,
    }


@router.get("/api/webapp/channels/{channel_id}")
async def webapp_get_channel(
    channel_id: int,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Return channel card, active tariffs, and caller's current subscription status."""
    runtime = get_runtime()
    settings = runtime.settings

    channel = await db.get_channel_by_id(session, channel_id, include_tariffs=True)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Канал не найден.",
        )

    sbp_enabled = _is_channel_sbp_enabled(channel, settings)
    stars_enabled = _is_channel_stars_enabled(channel, settings)
    active_sub = await db.get_active_subscription(
        session,
        user_id=user.id,
        channel_id=channel.id,
        only_non_expired=True,
    )

    active_tariffs = [t for t in channel.tariffs if t.is_active]
    serialized_tariffs = [
        _serialize_tariff(t, include_stars=stars_enabled)
        for t in active_tariffs
        if (sbp_enabled and (t.price_rub or 0) > 0)
        or (stars_enabled and (t.price_stars or 0) > 0)
    ]

    return {
        "id": channel.id,
        "title": channel.title,
        "description": channel.description,
        "is_active": channel.is_active,
        "is_public": channel.is_public,
        "has_yookassa": channel.has_yookassa,
        "sbp_enabled": sbp_enabled,
        "stars_enabled": stars_enabled,
        "tariffs": serialized_tariffs,
        "active_subscription": (
            {
                "id": active_sub.id,
                "status": active_sub.status,
                "expires_at": _iso_utc(active_sub.expires_at),
            }
            if active_sub is not None
            else None
        ),
    }


# ---------------------------------------------------------------------------
# 3. SBP Payments (Channel & Platform) + Status Polling
# ---------------------------------------------------------------------------


@router.post("/api/webapp/channels/{channel_id}/pay-sbp")
async def webapp_pay_channel_sbp(
    channel_id: int,
    payload: PaySbpRequest,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create a YooKassa SBP payment for a channel subscription using the channel's keys."""
    runtime = get_runtime()
    settings = runtime.settings

    channel = await db.get_channel_by_id(session, channel_id)
    if channel is None or not channel.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Канал не найден или приём оплат приостановлен.",
        )

    if not _is_channel_sbp_enabled(channel, settings):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Оплата по СБП для этого канала не настроена.",
        )

    tariff = await db.get_tariff_by_id(session, payload.tariff_id, channel_id=channel.id)
    if tariff is None or not tariff.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Выбранный тариф не найден или скрыт.",
        )

    rub_price = tariff.price_rub or 0
    if rub_price <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Для выбранного тарифа не задана цена в рублях (СБП).",
        )

    try:
        yk_client = build_channel_yookassa_client(channel, settings)
    except (SBPProviderError, CryptoError) as exc:
        logger.error("WebApp channel YooKassa init failed (channel=%s): %s", channel.id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Оплата по СБП для этого канала временно недоступна.",
        ) from exc

    db_payment = await db.create_payment(
        session,
        user_id=user.id,
        payment_scope=PaymentScope.CHANNEL.value,
        channel_id=channel.id,
        tariff_id=tariff.id,
        amount=rub_price,
        provider="yookassa",
        currency="RUB",
        status=PaymentStatus.PENDING.value,
    )

    try:
        return_url = await _resolve_sbp_return_url(runtime)
        description = f"Подписка на канал «{channel.title}» — {tariff.name}"
        external_id, payment_url = await yk_client.create_sbp_payment(
            amount_rub=rub_price,
            description=description,
            return_url=return_url,
            metadata={
                "order_id": db_payment.id,
                "scope": PaymentScope.CHANNEL.value,
                "channel_id": channel.id,
                "tariff_id": tariff.id,
                "user_id": user.id,
            },
        )
    except (SBPProviderError, Exception) as exc:
        logger.error(
            "WebApp failed to create channel SBP payment (payment_id=%s, channel=%s): %s",
            db_payment.id,
            channel.id,
            exc,
        )
        await db.update_payment_external_details(
            session,
            db_payment,
            status=PaymentStatus.FAILED.value,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Не удалось создать платёж в ЮKassa. Попробуйте чуть позже.",
        ) from exc

    await db.update_payment_external_details(
        session,
        db_payment,
        external_payment_id=external_id,
        payment_url=payment_url,
        status=PaymentStatus.PENDING.value,
    )

    return {
        "payment_id": db_payment.id,
        "payment_url": payment_url,
        "amount_rub": rub_price,
        "status": PaymentStatus.PENDING.value,
    }


@router.post("/api/webapp/platform/pay-sbp")
async def webapp_pay_platform_sbp(
    payload: PaySbpRequest,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create a YooKassa SBP payment for platform SaaS owner access using platform keys."""
    runtime = get_runtime()
    settings = runtime.settings

    if not settings.has_platform_yookassa:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Оплата доступа к платформе по СБП временно не настроена.",
        )

    tariff = await db.get_platform_tariff_by_id(session, payload.tariff_id)
    if tariff is None or not tariff.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Выбранный тариф платформы не найден или отключён.",
        )

    rub_price = tariff.price_rub or 0
    if rub_price <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Для выбранного тарифа платформы не задана цена в рублях (СБП).",
        )

    try:
        yk_client = build_platform_yookassa_client(settings)
    except SBPProviderError as exc:
        logger.error("WebApp platform YooKassa init failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Платёжный шлюз платформы временно недоступен.",
        ) from exc

    db_payment = await db.create_payment(
        session,
        user_id=user.id,
        payment_scope=PaymentScope.PLATFORM.value,
        platform_tariff_id=tariff.id,
        amount=rub_price,
        provider="yookassa",
        currency="RUB",
        status=PaymentStatus.PENDING.value,
    )

    try:
        return_url = await _resolve_sbp_return_url(runtime)
        description = f"Доступ владельца к боту — {tariff.name}"
        external_id, payment_url = await yk_client.create_sbp_payment(
            amount_rub=rub_price,
            description=description,
            return_url=return_url,
            metadata={
                "order_id": db_payment.id,
                "scope": PaymentScope.PLATFORM.value,
                "platform_tariff_id": tariff.id,
                "user_id": user.id,
            },
        )
    except (SBPProviderError, Exception) as exc:
        logger.error(
            "WebApp failed to create platform SBP payment (payment_id=%s): %s",
            db_payment.id,
            exc,
        )
        await db.update_payment_external_details(
            session,
            db_payment,
            status=PaymentStatus.FAILED.value,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Не удалось создать платёж в ЮKassa. Попробуйте чуть позже.",
        ) from exc

    await db.update_payment_external_details(
        session,
        db_payment,
        external_payment_id=external_id,
        payment_url=payment_url,
        status=PaymentStatus.PENDING.value,
    )

    return {
        "payment_id": db_payment.id,
        "payment_url": payment_url,
        "amount_rub": rub_price,
        "status": PaymentStatus.PENDING.value,
    }


async def _build_paid_status_response(
    runtime: BotRuntime,
    session: AsyncSession,
    payment: Payment,
    *,
    invite_url: str | None = None,
    expires_at: datetime | None = None,
    has_expires_at: bool = False,
) -> dict[str, Any]:
    resolved_invite = invite_url
    resolved_expires = expires_at

    if payment.payment_scope == PaymentScope.PLATFORM.value:
        if not has_expires_at:
            platform_sub = await db.get_platform_subscription(session, payment.user_id)
            resolved_expires = platform_sub.expires_at if platform_sub is not None else None
    else:
        if not has_expires_at and payment.subscription_id is not None:
            sub = await db.get_subscription_by_id(session, payment.subscription_id)
            if sub is not None:
                resolved_expires = sub.expires_at
        if resolved_invite is None and payment.channel_id is not None:
            channel = payment.channel or await db.get_channel_by_id(session, payment.channel_id)
            if channel is not None and payment.subscription_id is not None:
                resolved_invite = await _create_single_use_invite(
                    runtime,
                    tg_channel_id=channel.tg_channel_id,
                    subscription_id=payment.subscription_id,
                )

    return {
        "payment_id": payment.id,
        "status": PaymentStatus.PAID.value,
        "scope": payment.payment_scope,
        "invite_link": resolved_invite,
        "expires_at": _iso_utc(resolved_expires),
    }


@router.get("/api/webapp/payments/{payment_id}/status")
async def webapp_payment_status(
    payment_id: int,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Verify YooKassa payment status; on 'succeeded', activate subscription and return invite_link."""
    runtime = get_runtime()
    settings = runtime.settings

    payment = await db.get_payment_by_id(session, payment_id)
    if payment is None or payment.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Платёж не найден.",
        )

    if payment.status == PaymentStatus.PAID.value:
        return await _build_paid_status_response(runtime, session, payment)

    if payment.status in {PaymentStatus.CANCELED.value, PaymentStatus.FAILED.value}:
        return {
            "payment_id": payment.id,
            "status": payment.status,
            "scope": payment.payment_scope,
            "invite_link": None,
            "expires_at": None,
        }

    if not payment.external_payment_id or payment.external_payment_id.startswith("pending:"):
        return {
            "payment_id": payment.id,
            "status": PaymentStatus.PENDING.value,
            "scope": payment.payment_scope,
            "invite_link": None,
            "expires_at": None,
        }

    try:
        if payment.payment_scope == PaymentScope.PLATFORM.value:
            yk_client = build_platform_yookassa_client(settings)
        else:
            channel = payment.channel or (
                await db.get_channel_by_id(session, payment.channel_id)
                if payment.channel_id is not None
                else None
            )
            if channel is None:
                raise SBPProviderError("Канал платежа не найден.")
            yk_client = build_channel_yookassa_client(channel, settings)
        verified = await yk_client.get_payment(payment.external_payment_id)
    except (SBPProviderError, CryptoError) as exc:
        logger.error(
            "WebApp failed to verify YooKassa status (payment_id=%s): %s",
            payment.id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Не удалось проверить статус платежа в ЮKassa.",
        ) from exc

    if verified.status == "succeeded":
        if verified.currency and verified.currency != "RUB":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Неожиданная валюта платежа.",
            )
        if verified.amount_value is not None:
            try:
                paid_amount = int(round(float(verified.amount_value)))
            except ValueError:
                paid_amount = None
            if paid_amount is not None and paid_amount < payment.amount:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Подтверждённая сумма платежа меньше ожидаемой.",
                )

        fulfillment = await fulfill_paid_subscription(
            bot=runtime.bot,
            session=session,
            payment=payment,
            notify_user=True,
        )
        expires_at = (
            fulfillment.platform_subscription.expires_at
            if fulfillment.platform_subscription is not None
            else (
                fulfillment.subscription.expires_at
                if fulfillment.subscription is not None
                else None
            )
        )
        has_expires = (
            fulfillment.platform_subscription is not None
            or fulfillment.subscription is not None
        )
        return await _build_paid_status_response(
            runtime,
            session,
            payment,
            invite_url=fulfillment.invite_url,
            expires_at=expires_at,
            has_expires_at=has_expires,
        )

    if verified.status == "canceled":
        await db.update_payment_external_details(
            session,
            payment,
            status=PaymentStatus.CANCELED.value,
        )
        return {
            "payment_id": payment.id,
            "status": PaymentStatus.CANCELED.value,
            "scope": payment.payment_scope,
            "invite_link": None,
            "expires_at": None,
        }

    return {
        "payment_id": payment.id,
        "status": YooKassaClient.map_status(verified.status),
        "scope": payment.payment_scope,
        "invite_link": None,
        "expires_at": None,
    }


# ---------------------------------------------------------------------------
# 4. Re-issue Single-Use Invite Link for Active Subscriber
# ---------------------------------------------------------------------------


@router.post("/api/webapp/channels/{channel_id}/invite")
async def webapp_channel_invite(
    channel_id: int,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Issue a fresh single-use invite link for a user with an active channel subscription."""
    runtime = get_runtime()

    channel = await db.get_channel_by_id(session, channel_id)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Канал не найден.",
        )

    active_sub = await db.get_active_subscription(
        session,
        user_id=user.id,
        channel_id=channel.id,
        only_non_expired=True,
    )
    if active_sub is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="У вас нет активной подписки на этот канал.",
        )

    invite_link = await _create_single_use_invite(
        runtime,
        tg_channel_id=channel.tg_channel_id,
        subscription_id=active_sub.id,
    )
    if invite_link is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Не удалось создать пригласительную ссылку. Проверьте права бота в канале.",
        )

    return {
        "invite_link": invite_link,
        "channel_id": channel.id,
        "subscription_id": active_sub.id,
    }


# ---------------------------------------------------------------------------
# 5. Owner Cabinet Endpoints (Stats, Subscribers, Revoke, Tariffs CRUD)
# ---------------------------------------------------------------------------


@router.get("/api/webapp/owner/channels/{channel_id}/stats")
async def webapp_owner_channel_stats(
    channel_id: int,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Return channel metrics for the channel owner."""
    runtime = get_runtime()
    channel = await _require_owner_channel(session, user, channel_id, runtime.settings)
    stats = await db.get_channel_stats(session, channel.id)

    return {
        "channel_id": channel.id,
        "active_subscribers": stats.active_subscribers,
        "lifetime_subscribers": stats.lifetime_subscribers,
        "expiring_soon_subscribers": stats.expiring_soon_subscribers,
        "expired_subscriptions": stats.expired_subscriptions,
        "total_subscriptions": stats.total_subscriptions,
        "total_revenue_rub": stats.total_revenue_rub,
        "revenue_30d_rub": stats.revenue_30d_rub,
        "total_revenue_stars": (
            stats.total_revenue_stars
            if user.telegram_id in runtime.settings.ADMIN_IDS
            else 0
        ),
        "revenue_30d_stars": (
            stats.revenue_30d_stars
            if user.telegram_id in runtime.settings.ADMIN_IDS
            else 0
        ),
    }


@router.get("/api/webapp/owner/channels/{channel_id}/subscribers")
async def webapp_owner_channel_subscribers(
    channel_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List active subscribers of an owner's channel."""
    runtime = get_runtime()
    channel = await _require_owner_channel(session, user, channel_id, runtime.settings)

    subscriptions, total, current_page = await db.get_channel_active_subscribers_page(
        session,
        channel.id,
        page=page,
        page_size=page_size,
    )
    total_pages = max(1, (total + page_size - 1) // page_size)

    items: list[dict[str, Any]] = []
    for sub in subscriptions:
        items.append(
            {
                "id": sub.id,
                "user_id": sub.user_id,
                "telegram_id": sub.user.telegram_id if sub.user is not None else None,
                "username": sub.user.username if sub.user is not None else None,
                "full_name": (
                    sub.user.full_name
                    if sub.user is not None
                    else f"Пользователь #{sub.user_id}"
                ),
                "tariff_id": sub.tariff_id,
                "tariff_name": sub.tariff.name if sub.tariff is not None else "Тариф",
                "status": sub.status,
                "expires_at": _iso_utc(sub.expires_at),
            }
        )

    return {
        "items": items,
        "total": total,
        "page": current_page,
        "total_pages": total_pages,
    }


@router.post("/api/webapp/owner/channels/{channel_id}/subscribers/{sub_id}/revoke")
async def webapp_owner_revoke_subscriber(
    channel_id: int,
    sub_id: int,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Revoke an active subscriber's access, kick them from the channel, and notify them."""
    runtime = get_runtime()
    channel = await _require_owner_channel(session, user, channel_id, runtime.settings)

    subscription = await db.get_subscription_by_id(
        session,
        sub_id,
        channel_id=channel.id,
    )
    now = utcnow()
    is_active = (
        subscription is not None
        and subscription.status == SubscriptionStatus.ACTIVE.value
        and (subscription.expires_at is None or subscription.expires_at > now)
    )
    if not is_active or subscription is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Активная подписка не найдена.",
        )

    target_user = subscription.user
    revoked = await db.revoke_subscription(session, sub_id, channel.id)
    if revoked is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Подписка не найдена.",
        )

    if target_user is not None:
        await kick_user_from_channel(
            runtime.bot,
            tg_channel_id=channel.tg_channel_id,
            tg_user_id=target_user.telegram_id,
            subscription_id=revoked.id,
        )
        try:
            await runtime.bot.send_message(
                chat_id=target_user.telegram_id,
                text=(
                    f"🚫 Ваша подписка на канал «<b>{escape_html(channel.title)}</b>» "
                    "аннулирована администратором."
                ),
            )
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
            logger.warning(
                "WebApp revoke: could not notify user=%s about revoked sub=%s: %s",
                target_user.telegram_id,
                revoked.id,
                exc,
            )

    return {
        "ok": True,
        "subscription_id": revoked.id,
        "status": revoked.status,
    }


@router.post("/api/webapp/owner/channels/{channel_id}/tariffs")
async def webapp_owner_create_tariff(
    channel_id: int,
    payload: CreateTariffRequest,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create a channel tariff with flexible duration ('MM DD MIN' or '0' for lifetime)."""
    runtime = get_runtime()
    settings = runtime.settings
    channel = await _require_owner_channel(session, user, channel_id, settings)

    name = payload.name.strip()
    if not name or len(name) > 64:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Название тарифа должно содержать от 1 до 64 символов.",
        )

    duration_minutes: int | None = None
    if payload.duration_input is not None and payload.duration_input.strip():
        duration_minutes = parse_duration_input(payload.duration_input)
        if duration_minutes is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Некорректный формат срока. Используйте «ММ ДД МИН» (например, «1 10 10») или «0».",
            )
    elif payload.duration_minutes is not None:
        duration_minutes = payload.duration_minutes
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите срок действия тарифа.",
        )

    is_super_admin = user.telegram_id in settings.ADMIN_IDS
    effective_rub = (
        payload.price_rub
        if payload.price_rub is not None and _MIN_RUB_PRICE <= payload.price_rub <= _MAX_RUB_PRICE
        else None
    )
    effective_stars = (
        payload.price_stars
        if is_super_admin
        and payload.price_stars is not None
        and _MIN_STARS_PRICE <= payload.price_stars <= _MAX_STARS_PRICE
        else None
    )

    if not is_super_admin and effective_rub is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Укажите цену в рублях для СБП (от {_MIN_RUB_PRICE} до {_MAX_RUB_PRICE} ₽).",
        )
    if effective_rub is None and effective_stars is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите хотя бы одну цену больше 0.",
        )

    tariff = await db.create_tariff(
        session,
        channel_id=channel.id,
        name=name,
        price_stars=effective_stars,
        price_rub=effective_rub,
        duration_minutes=duration_minutes,
    )

    return {
        "ok": True,
        "tariff": _serialize_tariff(
            tariff,
            include_stars=is_super_admin,
            can_delete=True,
        ),
    }


@router.post("/api/webapp/owner/channels/{channel_id}/tariffs/{tariff_id}/toggle")
async def webapp_owner_toggle_tariff(
    channel_id: int,
    tariff_id: int,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Toggle a channel tariff's active/hidden status."""
    runtime = get_runtime()
    settings = runtime.settings
    channel = await _require_owner_channel(session, user, channel_id, settings)

    tariff = await db.get_tariff_by_id(session, tariff_id, channel_id=channel.id)
    if tariff is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Тариф не найден.",
        )

    updated = await db.toggle_tariff_active(session, tariff)
    is_super_admin = user.telegram_id in settings.ADMIN_IDS
    sub_cnt = await db.count_tariff_subscriptions(session, updated.id)
    pay_cnt = await db.count_tariff_payments(session, updated.id)

    return {
        "ok": True,
        "id": updated.id,
        "is_active": updated.is_active,
        "tariff": _serialize_tariff(
            updated,
            include_stars=is_super_admin,
            can_delete=(sub_cnt == 0 and pay_cnt == 0),
        ),
    }


@router.delete("/api/webapp/owner/channels/{channel_id}/tariffs/{tariff_id}")
async def webapp_owner_delete_tariff(
    channel_id: int,
    tariff_id: int,
    user: User = Depends(get_webapp_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Delete an unused channel tariff (returns 409 if subscriptions/payments reference it)."""
    runtime = get_runtime()
    channel = await _require_owner_channel(session, user, channel_id, runtime.settings)

    tariff = await db.get_tariff_by_id(session, tariff_id, channel_id=channel.id)
    if tariff is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Тариф не найден.",
        )

    deleted = await db.delete_tariff(session, tariff)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="По этому тарифу уже есть подписки или оплаты — удалить его нельзя, но вы можете скрыть его.",
        )

    return {
        "ok": True,
        "deleted_tariff_id": tariff_id,
    }


# ---------------------------------------------------------------------------
# 6. Super-Admin Endpoints (settings.ADMIN_IDS only)
# ---------------------------------------------------------------------------


@router.post("/api/webapp/admin/platform-tariffs")
async def webapp_admin_create_platform_tariff(
    payload: CreatePlatformTariffRequest,
    _admin: User = Depends(require_super_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create a platform SaaS tariff (supports RUB, Stars, and 'MM DD MIN' / '0' duration)."""
    name = payload.name.strip()
    if not name or len(name) > 128:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Название тарифа должно содержать от 1 до 128 символов.",
        )

    duration_minutes: int | None = None
    if payload.duration_input is not None and payload.duration_input.strip():
        duration_minutes = parse_duration_input(payload.duration_input)
        if duration_minutes is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Некорректный формат срока. Используйте «ММ ДД МИН» (например, «1 10 10») или «0».",
            )
    elif payload.duration_minutes is not None:
        duration_minutes = payload.duration_minutes
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите срок действия тарифа.",
        )

    effective_rub = (
        payload.price_rub
        if payload.price_rub is not None and _MIN_RUB_PRICE <= payload.price_rub <= _MAX_RUB_PRICE
        else None
    )
    effective_stars = (
        payload.price_stars
        if payload.price_stars is not None and _MIN_STARS_PRICE <= payload.price_stars <= _MAX_STARS_PRICE
        else None
    )
    if effective_rub is None and effective_stars is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите хотя бы одну цену больше 0 (в ₽ или в ⭐ Stars).",
        )

    description = payload.description.strip() if isinstance(payload.description, str) else None
    tariff = await db.create_platform_tariff(
        session,
        name=name,
        description=description or None,
        price_rub=effective_rub,
        price_stars=effective_stars,
        duration_minutes=duration_minutes,
        sort_order=payload.sort_order,
    )
    return {
        "ok": True,
        "tariff": _serialize_platform_tariff(tariff),
    }


@router.patch("/api/webapp/admin/platform-tariffs/{tariff_id}")
async def webapp_admin_update_platform_tariff(
    tariff_id: int,
    payload: UpdatePlatformTariffRequest | None = None,
    _admin: User = Depends(require_super_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Update fields of a platform SaaS tariff or toggle its active state."""
    tariff = await db.get_platform_tariff_by_id(session, tariff_id)
    if tariff is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="SaaS-тариф не найден.",
        )

    if payload is None or not payload.model_fields_set:
        updated = await db.update_platform_tariff(
            session,
            tariff,
            is_active=not tariff.is_active,
        )
        return {
            "ok": True,
            "tariff": _serialize_platform_tariff(updated),
        }

    fields = payload.model_fields_set
    new_name: str | None = None
    if "name" in fields and payload.name is not None:
        cleaned_name = payload.name.strip()
        if not cleaned_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Название тарифа не может быть пустым.",
            )
        new_name = cleaned_name

    new_duration_minutes: int | None = None
    if "duration_input" in fields and payload.duration_input is not None and payload.duration_input.strip():
        parsed_duration = parse_duration_input(payload.duration_input)
        if parsed_duration is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Некорректный формат срока. Используйте «ММ ДД МИН» или «0».",
            )
        new_duration_minutes = parsed_duration
    elif "duration_minutes" in fields and payload.duration_minutes is not None:
        new_duration_minutes = payload.duration_minutes

    next_rub = (
        (payload.price_rub if payload.price_rub and payload.price_rub > 0 else None)
        if "price_rub" in fields
        else tariff.price_rub
    )
    next_stars = (
        (payload.price_stars if payload.price_stars and payload.price_stars > 0 else None)
        if "price_stars" in fields
        else tariff.price_stars
    )
    if (next_rub or 0) <= 0 and (next_stars or 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Хотя бы одна цена (в ₽ или в ⭐ Stars) должна быть больше 0.",
        )

    set_desc = "description" in fields
    new_desc = (
        payload.description.strip() or None
        if set_desc and isinstance(payload.description, str)
        else None
    )

    updated = await db.update_platform_tariff(
        session,
        tariff,
        name=new_name,
        description=new_desc,
        set_description=set_desc,
        price_rub=payload.price_rub if "price_rub" in fields and payload.price_rub is not None else None,
        price_stars=payload.price_stars if "price_stars" in fields and payload.price_stars is not None else None,
        duration_minutes=new_duration_minutes,
        is_active=payload.is_active if "is_active" in fields else None,
        sort_order=payload.sort_order if "sort_order" in fields else None,
    )
    return {
        "ok": True,
        "tariff": _serialize_platform_tariff(updated),
    }


@router.delete("/api/webapp/admin/platform-tariffs/{tariff_id}")
async def webapp_admin_delete_platform_tariff(
    tariff_id: int,
    _admin: User = Depends(require_super_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Delete a platform SaaS tariff."""
    tariff = await db.get_platform_tariff_by_id(session, tariff_id)
    if tariff is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="SaaS-тариф не найден.",
        )

    deleted = await db.delete_platform_tariff(session, tariff)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Не удалось удалить тариф — отключите его вместо удаления.",
        )
    return {
        "ok": True,
        "deleted_tariff_id": tariff_id,
    }


@router.post("/api/webapp/admin/grant-access")
async def webapp_admin_grant_platform_access(
    payload: GrantPlatformAccessRequest,
    _admin: User = Depends(require_super_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Manually grant or extend a user's PlatformSubscription by @username or Telegram ID."""
    runtime = get_runtime()
    raw_identifier = payload.identifier.strip()
    duration_minutes = _parse_grant_duration_input(payload.duration_input)
    if duration_minutes is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Некорректный срок. Укажите число дней (например, «30»), формат «ММ ДД МИН» («1 0 0») или «0» (навсегда).",
        )

    target_user: User | None = None
    if raw_identifier.isdigit() and int(raw_identifier) > 0:
        tg_id = int(raw_identifier)
        target_user = await db.get_user_by_telegram_id(session, tg_id)
        if target_user is None:
            resolved_username: str | None = None
            resolved_full_name = f"User {tg_id}"
            try:
                chat = await runtime.bot.get_chat(tg_id)
                resolved_username = chat.username
                parts = [p for p in (chat.first_name, chat.last_name) if p]
                if parts:
                    resolved_full_name = " ".join(parts)
            except TelegramAPIError:
                pass
            target_user = await db.upsert_user(
                session,
                telegram_id=tg_id,
                username=resolved_username,
                full_name=resolved_full_name,
            )
    else:
        username_match = _USERNAME_RE.fullmatch(raw_identifier)
        if username_match is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Введите корректный числовой Telegram ID или @username.",
            )
        target_user = await db.get_user_by_username(session, f"@{username_match.group(1)}")
        if target_user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Пользователь не найден в базе бота. Попросите его запустить /start или укажите его Telegram ID.",
            )

    platform_sub = await db.grant_or_extend_platform_access(
        session,
        user_id=target_user.id,
        duration_minutes=duration_minutes,
    )

    expiry_label = (
        "Навсегда"
        if platform_sub.expires_at is None
        else f"до {platform_sub.expires_at.strftime('%d.%m.%Y %H:%M UTC')}"
    )
    try:
        await runtime.bot.send_message(
            chat_id=target_user.telegram_id,
            text=(
                "💼 <b>Вам выдан доступ владельца к функциям бота!</b>\n\n"
                f"📅 Срок доступа: <b>{escape_html(expiry_label)}</b>"
            ),
        )
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.warning(
            "WebApp admin grant-access: could not notify user=%s: %s",
            target_user.telegram_id,
            exc,
        )

    return {
        "ok": True,
        "user": {
            "id": target_user.id,
            "telegram_id": target_user.telegram_id,
            "username": target_user.username,
            "full_name": target_user.full_name,
        },
        "expires_at": _iso_utc(platform_sub.expires_at),
        "duration_label": format_duration(duration_minutes),
    }


@router.post("/api/webapp/admin/channels/{channel_id}/toggle")
async def webapp_admin_toggle_channel(
    channel_id: int,
    _admin: User = Depends(require_super_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Pause or re-activate any channel on the platform."""
    channel = await db.get_channel_by_id(session, channel_id)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Канал не найден.",
        )

    updated = await db.update_channel(
        session,
        channel,
        is_active=not channel.is_active,
    )
    return {
        "ok": True,
        "channel_id": updated.id,
        "is_active": updated.is_active,
    }


@router.post("/api/webapp/admin/run-cron")
async def webapp_admin_run_cron(
    _admin: User = Depends(require_super_admin),
) -> dict[str, Any]:
    """Trigger subscription & platform SaaS expiration/reminder audit immediately."""
    runtime = get_runtime()
    result = await check_subscriptions(
        bot=runtime.bot,
        session_maker=runtime.session_maker,
        root_admin_ids=runtime.settings.ADMIN_IDS,
    )
    return {
        "ok": True,
        **result.to_dict(),
    }
