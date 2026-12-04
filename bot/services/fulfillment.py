from __future__ import annotations

import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database import requests as db
from bot.database.models import (
    Payment,
    PaymentScope,
    PlatformSubscription,
    Subscription,
)
from bot.keyboards import back_to_main_kb, invite_link_kb, platform_access_granted_kb
from bot.utils import escape_html, format_datetime

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FulfillmentResult:
    """Outcome of fulfilling a paid channel or platform subscription."""

    subscription: Subscription | None = None
    platform_subscription: PlatformSubscription | None = None
    is_extended: bool = False
    invite_url: str | None = None
    already_fulfilled: bool = False
    dm_sent: bool = False


def format_platform_access_granted_text(
    platform_sub: PlatformSubscription,
    *,
    tariff_name: str | None = None,
    amount_label: str | None = None,
) -> str:
    """Format confirmation message sent after activating/extending platform owner access."""
    if platform_sub.expires_at is None:
        header = (
            "✅ <b>Оплата прошла!</b> Вам открыт <b>бессрочный</b> доступ "
            "к функциям владельца каналов."
        )
    else:
        header = (
            "✅ <b>Оплата прошла!</b> Вам открыт доступ к функциям владельца каналов "
            f"до <b>{platform_sub.expires_at.strftime('%d.%m.%Y')}</b>."
        )

    details: list[str] = []
    if tariff_name:
        tariff_line = f"💼 Тариф: <b>{escape_html(tariff_name)}</b>"
        if amount_label:
            tariff_line += f" ({amount_label})"
        details.append(tariff_line)
    if platform_sub.expires_at is not None:
        details.append(
            f"📅 Точное время окончания: <b>{format_datetime(platform_sub.expires_at)}</b>"
        )

    parts = [header]
    if details:
        parts.append("\n".join(details))
    parts.append(
        "Нажмите <b>«➕ Подключить канал»</b>, чтобы подключить канал или управлять существующими:"
    )
    return "\n\n".join(parts)


async def _fulfill_platform_payment(
    bot: Bot,
    session: AsyncSession,
    payment: Payment,
    *,
    notify_user: bool = True,
) -> FulfillmentResult:
    platform_sub, already_paid = await db.mark_payment_paid_and_activate_platform_access(
        session,
        payment,
    )
    if already_paid:
        return FulfillmentResult(
            subscription=None,
            platform_subscription=platform_sub,
            is_extended=False,
            invite_url=None,
            already_fulfilled=True,
            dm_sent=False,
        )

    user = payment.user or await db.get_user_by_id(session, payment.user_id)
    if user is None:
        raise ValueError(
            f"Missing user for platform payment #{payment.id} (user={payment.user_id})"
        )

    platform_tariff = payment.platform_tariff or (
        await db.get_platform_tariff_by_id(session, payment.platform_tariff_id)
        if payment.platform_tariff_id is not None
        else None
    )

    dm_sent = False
    if notify_user:
        amount_label = (
            f"{payment.amount} ⭐"
            if payment.currency == "XTR"
            else f"{payment.amount} ₽"
        )
        text = format_platform_access_granted_text(
            platform_sub,
            tariff_name=platform_tariff.name if platform_tariff is not None else None,
            amount_label=amount_label,
        )
        try:
            await bot.send_message(
                chat_id=user.telegram_id,
                text=text,
                reply_markup=platform_access_granted_kb(),
            )
            dm_sent = True
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
            logger.warning(
                "Failed to send platform fulfillment message to user=%s for payment #%s: %s",
                user.telegram_id,
                payment.id,
                exc,
            )

    return FulfillmentResult(
        subscription=None,
        platform_subscription=platform_sub,
        is_extended=False,
        invite_url=None,
        already_fulfilled=False,
        dm_sent=dm_sent,
    )


async def fulfill_paid_subscription(
    bot: Bot,
    session: AsyncSession,
    payment: Payment,
    *,
    notify_user: bool = True,
) -> FulfillmentResult:
    """Activate/extend a channel or platform subscription for a paid Payment.

    Idempotent: if ``payment`` is already ``"paid"`` and fulfilled,
    it does not extend the subscription or send duplicate notifications.
    """
    if payment.payment_scope == PaymentScope.PLATFORM.value:
        return await _fulfill_platform_payment(
            bot,
            session,
            payment,
            notify_user=notify_user,
        )

    if payment.channel_id is None or payment.tariff_id is None:
        raise ValueError(
            f"Channel payment #{payment.id} is missing channel_id or tariff_id "
            f"(channel={payment.channel_id}, tariff={payment.tariff_id})"
        )

    subscription, is_extended, already_paid = await db.mark_payment_paid_and_activate_sub(
        session,
        payment,
    )
    if already_paid:
        return FulfillmentResult(
            subscription=subscription,
            platform_subscription=None,
            is_extended=False,
            invite_url=None,
            already_fulfilled=True,
            dm_sent=False,
        )

    user = payment.user or await db.get_user_by_id(session, payment.user_id)
    channel = payment.channel or await db.get_channel_by_id(session, payment.channel_id)
    tariff = payment.tariff or await db.get_tariff_by_id(
        session,
        payment.tariff_id,
        channel_id=payment.channel_id,
    )
    if user is None or channel is None or tariff is None:
        raise ValueError(
            f"Missing user/channel/tariff for payment #{payment.id} "
            f"(user={payment.user_id}, channel={payment.channel_id}, tariff={payment.tariff_id})"
        )

    invite_url: str | None = None
    try:
        invite_link = await bot.create_chat_invite_link(
            chat_id=channel.tg_channel_id,
            member_limit=1,
            name=f"Sub #{subscription.id}"[:32],
        )
        invite_url = invite_link.invite_link
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.error(
            "Failed to create invite link for channel=%s (tg_id=%s) after payment #%s: %s",
            channel.id,
            channel.tg_channel_id,
            payment.id,
            exc,
        )

    dm_sent = False
    if notify_user:
        action_word = "продлена" if is_extended else "оформлена"
        expiry_line = (
            "♾ <b>Срок доступа:</b> Навсегда"
            if subscription.expires_at is None
            else f"📅 <b>Доступ активен до:</b> {format_datetime(subscription.expires_at)}"
        )
        amount_label = (
            f"{payment.amount} ⭐"
            if payment.currency == "XTR"
            else f"{payment.amount} ₽"
        )
        if invite_url is None:
            text = (
                f"✅ <b>Оплата прошла успешно!</b> Подписка на канал "
                f"<b>{escape_html(channel.title)}</b> {action_word}.\n"
                f"{expiry_line}\n\n"
                "⚠️ Однако бот не смог создать пригласительную ссылку (возможно, у него "
                "отозвали права администратора в канале). Пожалуйста, свяжитесь с владельцем "
                "канала и сообщите ID платежа:\n"
                f"<code>{escape_html(payment.external_payment_id)}</code>"
            )
            markup = back_to_main_kb()
        else:
            text = (
                f"✅ <b>Оплата прошла успешно!</b>\n\n"
                f"📢 Канал: <b>{escape_html(channel.title)}</b>\n"
                f"💳 Тариф: <b>{escape_html(tariff.name)}</b> ({amount_label})\n"
                f"📌 Статус: подписка {action_word}\n"
                f"{expiry_line}\n\n"
                "👇 Нажмите кнопку ниже, чтобы перейти в канал. "
                "<i>Ссылка одноразовая и действует только для одного входа.</i>"
            )
            markup = invite_link_kb(invite_url)

        try:
            await bot.send_message(
                chat_id=user.telegram_id,
                text=text,
                reply_markup=markup,
            )
            dm_sent = True
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
            logger.warning(
                "Failed to send fulfillment message to user=%s for payment #%s: %s",
                user.telegram_id,
                payment.id,
                exc,
            )

    return FulfillmentResult(
        subscription=subscription,
        is_extended=is_extended,
        invite_url=invite_url,
        already_fulfilled=False,
        dm_sent=dm_sent,
    )
