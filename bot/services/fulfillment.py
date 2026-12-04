from __future__ import annotations

import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database import requests as db
from bot.database.models import Payment
from bot.database.models import Subscription
from bot.keyboards import back_to_main_kb, invite_link_kb
from bot.utils import escape_html, format_datetime

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FulfillmentResult:
    """Outcome of fulfilling a paid subscription."""

    subscription: Subscription
    is_extended: bool
    invite_url: str | None
    already_fulfilled: bool = False
    dm_sent: bool = False


async def fulfill_paid_subscription(
    bot: Bot,
    session: AsyncSession,
    payment: Payment,
    *,
    notify_user: bool = True,
) -> FulfillmentResult:
    """Activate/extend subscription for a paid Payment, create invite link, and notify user.

    Idempotent: if ``payment`` is already ``"paid"`` and linked to a subscription,
    it does not extend the subscription or send duplicate notifications.
    """
    subscription, is_extended, already_paid = await db.mark_payment_paid_and_activate_sub(
        session,
        payment,
    )
    if already_paid:
        return FulfillmentResult(
            subscription=subscription,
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
