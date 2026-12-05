from __future__ import annotations

import hmac
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote, urlsplit

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, MenuButtonWebApp, Update, WebAppInfo
from fastapi import FastAPI, Header, HTTPException, Query, Request, status
from pydantic import ValidationError
from sqlalchemy import text

from api.webapp_routes import router as webapp_router
from bot.database import PaymentScope, PaymentStatus, requests as db
from bot.runtime import get_runtime, shutdown_runtime
from bot.services import (
    SBPProviderError,
    SBPWebhookVerificationError,
    YooKassaClient,
    build_channel_yookassa_client,
    build_platform_yookassa_client,
    check_subscriptions,
    fulfill_paid_subscription,
    get_sbp_provider,
)
from bot.utils import CryptoError, redact_secrets

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

_URL_CREDENTIALS_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^\s/]+)(@)"
)
_DSN_PASSWORD_RE = re.compile(
    r"""(?i)(\bpassword\s*=\s*)('[^']*'|"[^"]*"|\S+)"""
)


def _extract_url_passwords(database_url: str | None) -> list[str]:
    """Extract raw and percent-decoded password candidates from a database URL."""
    if not database_url:
        return []

    candidates: set[str] = set()
    raw = database_url.strip()
    parsed_password: str | None = None

    try:
        parsed = urlsplit(raw)
        if parsed.password:
            parsed_password = parsed.password
            candidates.add(parsed_password)
            candidates.add(unquote(parsed_password))
    except ValueError:
        pass

    if "://" in raw:
        after_scheme = raw.split("://", 1)[1]
        has_special_in_userinfo = (
            parsed_password is None
            or "#" in raw
            or ("@" in after_scheme and "?" in after_scheme.split("@", 1)[0])
        )
        if has_special_in_userinfo and "@" in after_scheme:
            userinfo = after_scheme.rsplit("@", 1)[0]
            if ":" in userinfo:
                raw_password = userinfo.split(":", 1)[1]
                if raw_password:
                    candidates.add(raw_password)
                    candidates.add(unquote(raw_password))

    return sorted((item for item in candidates if len(item) >= 3), key=len, reverse=True)


def _sanitize_db_error(message: str, database_url: str | None = None) -> str:
    """Redact credentials and DATABASE_URL passwords from an error description."""
    if not message:
        return ""

    sanitized = message
    if database_url:
        raw_url = database_url.strip()
        if raw_url and raw_url in sanitized:
            sanitized = sanitized.replace(
                raw_url,
                _URL_CREDENTIALS_RE.sub(r"\1***\3", raw_url),
            )

    sanitized = _URL_CREDENTIALS_RE.sub(r"\1***\3", sanitized)
    sanitized = _DSN_PASSWORD_RE.sub(r"\1***", sanitized)

    for secret in _extract_url_passwords(database_url):
        sanitized = sanitized.replace(secret, "***")

    env_secrets = (
        os.getenv("ENCRYPTION_KEY"),
        os.getenv("YOOKASSA_SECRET_KEY"),
        os.getenv("SBP_SECRET_KEY"),
        os.getenv("SBP_WEBHOOK_SECRET"),
        os.getenv("BOT_TOKEN"),
        os.getenv("WEBHOOK_SECRET"),
        os.getenv("CRON_SECRET"),
    )
    return redact_secrets(sanitized, env_secrets)


def _secrets_match(provided: str | None, expected: str) -> bool:
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        runtime = get_runtime()
        if runtime.settings.AUTO_INIT_DB:
            await runtime.ensure_db_initialized()
    except Exception as exc:
        # Log and allow worker startup; endpoints will retry initialization on request.
        logger.warning(
            "Deferred startup initialization due to error: %s",
            _sanitize_db_error(str(exc), os.getenv("DATABASE_URL")),
        )
    yield
    await shutdown_runtime()


app = FastAPI(
    title="Paywall Telegram Bot API",
    version="1.0.0",
    lifespan=lifespan,
)
app.include_router(webapp_router)


@app.get("/")
@app.get("/api/health")
async def healthcheck() -> dict[str, str]:
    """Lightweight liveness check endpoint."""
    return {"status": "ok", "service": "paywall-bot"}


@app.get("/api/health/db")
async def healthcheck_db() -> dict[str, Any]:
    """Verify database schema initialization and live connectivity via SELECT 1."""
    database_url: str | None = os.getenv("DATABASE_URL")
    try:
        runtime = get_runtime()
        database_url = runtime.settings.DATABASE_URL
        await runtime.ensure_db_initialized()
        async with runtime.session_maker() as session:
            await session.execute(text("SELECT 1"))
    except ValidationError as exc:
        error_parts: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ()))
            msg = str(err.get("msg", "invalid"))
            error_parts.append(f"{loc}: {msg}" if loc else msg)
        safe_message = _sanitize_db_error("; ".join(error_parts), database_url)
        detail = f"Database health check failed (ValidationError): {safe_message}"
        logger.error("%s", detail)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=detail,
        ) from exc
    except Exception as exc:
        orig = getattr(exc, "orig", None)
        root_exc = orig if isinstance(orig, BaseException) else exc
        error_type = type(root_exc).__name__
        raw_message = str(root_exc).strip() or str(exc).strip()
        if not raw_message and isinstance(root_exc, TimeoutError):
            raw_message = "Connection timed out."
        safe_message = _sanitize_db_error(raw_message, database_url)
        detail = (
            f"Database health check failed ({error_type}): {safe_message}"
            if safe_message
            else f"Database health check failed ({error_type})."
        )
        logger.error("%s", detail)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=detail,
        ) from exc

    return {"ok": True, "db": "connected"}


@app.post("/api/webhook")
async def telegram_webhook(
    request: Request,
    secret_header: str | None = Header(
        default=None,
        alias="X-Telegram-Bot-Api-Secret-Token",
    ),
) -> dict[str, bool]:
    """Receive Telegram webhook updates and dispatch them into aiogram."""
    runtime = get_runtime()

    if not _secrets_match(secret_header, runtime.settings.WEBHOOK_SECRET):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Telegram webhook secret token.",
        )

    try:
        payload: Any = await request.json()
        update = Update.model_validate(payload, context={"bot": runtime.bot})
    except (ValueError, ValidationError) as exc:
        logger.warning("Rejected invalid Telegram update payload: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Telegram update payload.",
        ) from exc

    if runtime.settings.AUTO_INIT_DB:
        await runtime.ensure_db_initialized()

    try:
        await runtime.dp.feed_update(bot=runtime.bot, update=update)
    except Exception:
        logger.exception("Unhandled error while processing update_id=%s", update.update_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process Telegram update.",
        )

    return {"ok": True}


@app.post("/api/payments/sbp/webhook")
async def sbp_payment_webhook(request: Request) -> dict[str, Any]:
    """Receive SBP gateway webhooks, verify signature, and fulfill paid subscriptions."""
    runtime = get_runtime()
    try:
        provider = get_sbp_provider(runtime.settings)
    except SBPProviderError as exc:
        logger.warning("SBP webhook rejected because SBP is unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SBP payment provider is not enabled or configured.",
        ) from exc

    body = await request.body()
    try:
        event = provider.verify_and_parse_webhook(request.headers, body)
    except SBPWebhookVerificationError as exc:
        logger.warning("Rejected invalid SBP webhook: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid SBP webhook signature or payload.",
        ) from exc

    if runtime.settings.AUTO_INIT_DB:
        await runtime.ensure_db_initialized()

    async with runtime.session_maker() as session:
        payment = await db.get_payment_by_external_id(session, event.external_id)
        if payment is None:
            logger.warning(
                "Received SBP webhook for unknown external_id=%s (status=%s)",
                event.external_id,
                event.status,
            )
            return {"ok": True, "status": "ignored"}

        if event.status == PaymentStatus.PAID.value:
            fulfillment = await fulfill_paid_subscription(
                bot=runtime.bot,
                session=session,
                payment=payment,
                notify_user=True,
            )
            response: dict[str, Any] = {
                "ok": True,
                "status": "paid",
                "scope": payment.payment_scope,
                "already_fulfilled": fulfillment.already_fulfilled,
            }
            if fulfillment.subscription is not None:
                response["subscription_id"] = fulfillment.subscription.id
            if fulfillment.platform_subscription is not None:
                response["platform_subscription_id"] = fulfillment.platform_subscription.id
            return response

        if (
            event.status in {PaymentStatus.CANCELED.value, PaymentStatus.FAILED.value}
            and payment.status == PaymentStatus.PENDING.value
        ):
            await db.update_payment_external_details(
                session,
                payment,
                status=event.status,
            )

    return {"ok": True, "status": event.status}


@app.post("/api/payments/yookassa/webhook")
async def yookassa_payment_webhook(
    request: Request,
    channel_id: int | None = Query(default=None),
) -> dict[str, Any]:
    """Receive YooKassa HTTP notifications and verify payment status directly via YooKassa API.

    Security model: webhook JSON payload is treated as untrusted input. Only ``object.id``
    is extracted to locate the ``Payment`` record in PostgreSQL, resolve the corresponding
    YooKassa credentials (channel owner's encrypted shop keys or platform Settings keys),
    and perform a mandatory direct ``GET /v3/payments/{id}`` check against YooKassa before
    activating any subscription or platform access.
    """
    try:
        payload: Any = await request.json()
    except ValueError as exc:
        logger.warning("Rejected invalid YooKassa webhook JSON: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload.",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be a JSON object.",
        )

    obj = payload.get("object")
    if not isinstance(obj, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload missing 'object' field.",
        )

    external_payment_id = str(obj.get("id") or "").strip()
    if not external_payment_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload missing 'object.id'.",
        )

    runtime = get_runtime()
    if runtime.settings.AUTO_INIT_DB:
        await runtime.ensure_db_initialized()

    async with runtime.session_maker() as session:
        payment = await db.get_payment_by_external_id(session, external_payment_id)
        if payment is None:
            logger.warning(
                "Received YooKassa webhook for unknown payment external_id=%s (channel_id=%s)",
                external_payment_id,
                channel_id,
            )
            return {"ok": True, "status": "ignored"}

        if channel_id is not None and (
            payment.payment_scope != PaymentScope.CHANNEL.value
            or payment.channel_id != channel_id
        ):
            logger.warning(
                "YooKassa webhook channel_id mismatch: query=%s, payment_channel=%s, scope=%s, payment_id=%s",
                channel_id,
                payment.channel_id,
                payment.payment_scope,
                payment.id,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment does not belong to the specified channel.",
            )

        # Idempotent fast path if already paid and fulfilled
        if payment.status == PaymentStatus.PAID.value:
            if (
                payment.payment_scope == PaymentScope.PLATFORM.value
                and payment.paid_at is not None
            ):
                return {
                    "ok": True,
                    "status": "paid",
                    "scope": payment.payment_scope,
                    "already_fulfilled": True,
                }
            if (
                payment.payment_scope == PaymentScope.CHANNEL.value
                and payment.subscription_id is not None
            ):
                return {
                    "ok": True,
                    "status": "paid",
                    "scope": payment.payment_scope,
                    "already_fulfilled": True,
                    "subscription_id": payment.subscription_id,
                }

        # Resolve the exact YooKassa credentials for this payment scope
        try:
            if payment.payment_scope == PaymentScope.PLATFORM.value:
                yk_client = build_platform_yookassa_client(runtime.settings)
            else:
                channel = payment.channel or (
                    await db.get_channel_by_id(session, payment.channel_id)
                    if payment.channel_id is not None
                    else None
                )
                if channel is None:
                    raise SBPProviderError(
                        f"Channel #{payment.channel_id} not found for payment #{payment.id}."
                    )
                yk_client = build_channel_yookassa_client(channel, runtime.settings)
        except (SBPProviderError, CryptoError) as exc:
            logger.error(
                "Cannot initialize YooKassa client for webhook payment #%s (scope=%s): %s",
                payment.id,
                payment.payment_scope,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="YooKassa credentials are not configured or cannot be decrypted.",
            ) from exc

        # Mandatory server-to-server verification against YooKassa GET /v3/payments/{id}
        try:
            verified = await yk_client.get_payment(external_payment_id)
        except SBPProviderError as exc:
            logger.error(
                "Failed to verify YooKassa payment #%s (external_id=%s): %s",
                payment.id,
                external_payment_id,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to verify payment status with YooKassa API.",
            ) from exc

        if verified.payment_id != external_payment_id:
            logger.warning(
                "YooKassa verified payment_id mismatch: expected=%s got=%s",
                external_payment_id,
                verified.payment_id,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Verified payment ID mismatch.",
            )

        if verified.status == "succeeded":
            if verified.currency and verified.currency != "RUB":
                logger.warning(
                    "YooKassa payment #%s unexpected currency=%s",
                    payment.id,
                    verified.currency,
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Unexpected payment currency.",
                )
            if verified.amount_value is not None:
                try:
                    paid_amount = int(round(float(verified.amount_value)))
                except ValueError:
                    paid_amount = None
                if paid_amount is not None and paid_amount < payment.amount:
                    logger.warning(
                        "YooKassa payment #%s amount mismatch: expected>=%s got=%s",
                        payment.id,
                        payment.amount,
                        paid_amount,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Verified payment amount is less than expected.",
                    )

            fulfillment = await fulfill_paid_subscription(
                bot=runtime.bot,
                session=session,
                payment=payment,
                notify_user=True,
            )
            response: dict[str, Any] = {
                "ok": True,
                "status": "paid",
                "scope": payment.payment_scope,
                "already_fulfilled": fulfillment.already_fulfilled,
            }
            if fulfillment.subscription is not None:
                response["subscription_id"] = fulfillment.subscription.id
            if fulfillment.platform_subscription is not None:
                response["platform_subscription_id"] = fulfillment.platform_subscription.id
            return response

        if verified.status == "canceled" and payment.status == PaymentStatus.PENDING.value:
            await db.update_payment_external_details(
                session,
                payment,
                status=PaymentStatus.CANCELED.value,
            )
            return {
                "ok": True,
                "status": "canceled",
                "scope": payment.payment_scope,
            }

        return {
            "ok": True,
            "status": YooKassaClient.map_status(verified.status),
            "scope": payment.payment_scope,
        }


@app.get("/api/cron")
async def cron_check_subscriptions(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, Any]:
    """Vercel Cron endpoint: send 3-day reminders and remove expired subscribers."""
    runtime = get_runtime()
    bearer_token = _extract_bearer_token(authorization)

    if not _secrets_match(bearer_token, runtime.settings.CRON_SECRET):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized cron invocation.",
        )

    if runtime.settings.AUTO_INIT_DB:
        await runtime.ensure_db_initialized()

    result = await check_subscriptions(
        bot=runtime.bot,
        session_maker=runtime.session_maker,
        root_admin_ids=runtime.settings.ADMIN_IDS,
    )
    return {"ok": True, **result.to_dict()}


@app.get("/api/set_webhook")
async def set_telegram_webhook(
    secret: str | None = Query(default=None),
    authorization: str | None = Header(default=None, alias="Authorization"),
    secret_header: str | None = Header(
        default=None,
        alias="X-Telegram-Bot-Api-Secret-Token",
    ),
) -> dict[str, Any]:
    """One-time setup endpoint to register Telegram webhook and initialize DB schema."""
    runtime = get_runtime()
    provided_secret = secret_header or _extract_bearer_token(authorization) or secret

    if not _secrets_match(provided_secret, runtime.settings.WEBHOOK_SECRET):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid setup secret.",
        )

    await runtime.ensure_db_initialized()

    allowed_updates = list(runtime.dp.resolve_used_update_types())
    if "my_chat_member" not in allowed_updates:
        allowed_updates.append("my_chat_member")
    webhook_url = runtime.settings.webhook_endpoint
    webapp_url = runtime.settings.webapp_url

    try:
        await runtime.bot.set_my_commands(
            [BotCommand(command="start", description="Главное меню")]
        )
        await runtime.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Открыть App",
                web_app=WebAppInfo(url=webapp_url),
            )
        )
        await runtime.bot.set_webhook(
            url=webhook_url,
            secret_token=runtime.settings.WEBHOOK_SECRET,
            allowed_updates=allowed_updates,
            drop_pending_updates=False,
        )
        webhook_info = await runtime.bot.get_webhook_info()
    except TelegramAPIError as exc:
        logger.error("Failed to configure Telegram webhook (%s): %s", webhook_url, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Telegram API error: {exc}",
        ) from exc

    logger.info("Registered Telegram webhook at %s (webapp=%s)", webhook_info.url, webapp_url)
    return {
        "ok": True,
        "webhook_url": webhook_info.url,
        "webapp_url": webapp_url,
        "pending_update_count": webhook_info.pending_update_count,
        "allowed_updates": allowed_updates,
    }
