from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import Settings
from bot.database import requests as db
from bot.database.models import (
    Channel,
    PaymentProvider,
    PaymentScope,
    PaymentStatus,
    SubscriptionStatus,
    Tariff,
)
from bot.keyboards import (
    BuyTariffCB,
    CatalogPageCB,
    CheckPaymentCB,
    MenuCB,
    PayMethodCB,
    SubscriberChannelCB,
    SubscriberInviteCB,
    back_to_main_kb,
    catalog_channels_kb,
    invite_link_kb,
    invoice_pay_kb,
    my_subscriptions_kb,
    payment_method_kb,
    renew_subscription_kb,
    sbp_payment_kb,
    subscriber_tariffs_kb,
)
from bot.services import (
    SBPProviderError,
    YooKassaClient,
    build_channel_yookassa_client,
    fulfill_paid_subscription,
    get_sbp_provider,
)
from bot.utils import (
    CryptoError,
    escape_html,
    format_datetime,
    format_duration,
    format_tariff_prices,
    safe_answer_callback,
    safe_edit_text,
    utcnow,
)

logger = logging.getLogger(__name__)

router = Router(name="subscriber")

INVOICE_PAYLOAD_PREFIX = "sub"
CATALOG_PAGE_SIZE = 10


def _build_invoice_payload(channel_id: int, tariff_id: int) -> str:
    return f"{INVOICE_PAYLOAD_PREFIX}:{channel_id}:{tariff_id}"


def _parse_invoice_payload(payload: str) -> tuple[int, int] | None:
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != INVOICE_PAYLOAD_PREFIX:
        return None
    try:
        return int(parts[1]), int(parts[2])
    except ValueError:
        return None


def _parse_channel_deeplink(args: str | None) -> int | None:
    if not args or not args.startswith("ch_"):
        return None
    raw_id = args.removeprefix("ch_")
    if not raw_id.isdigit():
        return None
    return int(raw_id)


def _is_channel_sbp_enabled(channel: Channel, settings: Settings | None) -> bool:
    """Return True only when the channel has its own YooKassa credentials and ENCRYPTION_KEY is set."""
    return bool(
        channel.has_yookassa
        and settings is not None
        and settings.ENCRYPTION_KEY
    )


def _is_channel_stars_enabled(channel: Channel, settings: Settings | None) -> bool:
    """Allow Telegram Stars on a channel only if its owner is in settings.ADMIN_IDS."""
    if settings is None or channel.owner is None:
        return False
    return channel.owner.telegram_id in settings.ADMIN_IDS


async def _build_paywall_view(
    session: AsyncSession,
    *,
    channel_id: int,
    user_id: int,
    settings: Settings | None = None,
) -> tuple[str, list[Tariff] | None, bool, bool, bool]:
    channel = await db.get_channel_by_id(session, channel_id)
    if channel is None:
        return (
            "❌ Канал не найден или временно приостановил приём новых подписчиков.",
            None,
            False,
            False,
            False,
        )

    sbp_enabled = _is_channel_sbp_enabled(channel, settings)
    stars_enabled = _is_channel_stars_enabled(channel, settings)
    active_sub = await db.get_active_subscription(
        session,
        user_id=user_id,
        channel_id=channel.id,
        only_non_expired=True,
    )
    has_active = active_sub is not None

    if not channel.is_active:
        if active_sub is not None:
            expiry_info = (
                "✨ <i>У вас действует бессрочная подписка на этот канал.</i>"
                if active_sub.expires_at is None
                else (
                    "⏳ <i>Ваша текущая подписка активна до "
                    f"<b>{format_datetime(active_sub.expires_at)}</b>.</i>"
                )
            )
            return (
                f"📢 <b>{escape_html(channel.title)}</b>\n\n"
                f"{expiry_info}\n\n"
                "Приём новых оплат временно приостановлен, но вы можете получить "
                "одноразовую ссылку для входа в канал:",
                [],
                True,
                sbp_enabled,
                stars_enabled,
            )
        return (
            "❌ Канал не найден или временно приостановил приём новых подписчиков.",
            None,
            False,
            False,
            False,
        )

    tariffs = await db.get_channel_tariffs(session, channel.id, active_only=True)
    payable_tariffs = [
        t
        for t in tariffs
        if (sbp_enabled and (t.price_rub or 0) > 0)
        or (stars_enabled and (t.price_stars or 0) > 0)
    ]
    if not payable_tariffs:
        if active_sub is not None:
            expiry_info = (
                "✨ <i>У вас действует бессрочная подписка на этот канал.</i>"
                if active_sub.expires_at is None
                else (
                    "⏳ <i>Ваша текущая подписка активна до "
                    f"<b>{format_datetime(active_sub.expires_at)}</b>.</i>"
                )
            )
            return (
                f"📢 <b>{escape_html(channel.title)}</b>\n\n"
                f"{expiry_info}\n\n"
                "Доступных для оплаты тарифов сейчас нет, но вы можете получить "
                "одноразовую ссылку для входа в канал:",
                [],
                True,
                sbp_enabled,
                stars_enabled,
            )
        return (
            f"📢 <b>{escape_html(channel.title)}</b>\n\n"
            "К сожалению, для этого канала пока нет доступных способов оплаты или активных тарифов.",
            None,
            False,
            False,
            False,
        )

    parts = [f"📢 <b>{escape_html(channel.title)}</b>"]
    if channel.description:
        parts.append(escape_html(channel.description))

    if sbp_enabled and stars_enabled:
        methods_text = "через <b>СБП (₽)</b> или <b>Telegram Stars (⭐)</b>"
    elif sbp_enabled:
        methods_text = "по <b>СБП (₽)</b>"
    else:
        methods_text = "через <b>Telegram Stars (⭐)</b>"

    if active_sub is not None:
        if active_sub.expires_at is None:
            parts.append("✨ <i>У вас уже есть бессрочная подписка на этот канал.</i>")
        else:
            parts.append(
                "⏳ <i>Ваша текущая подписка активна до "
                f"<b>{format_datetime(active_sub.expires_at)}</b>. "
                "При оплате новый срок прибавится к текущему.</i>"
            )
        parts.append(
            "Вы можете получить новую ссылку для входа без повторной оплаты или "
            f"выбрать тариф для продления {methods_text}:"
        )
    else:
        parts.append(f"Выберите тариф для оплаты {methods_text}:")

    return "\n\n".join(parts), payable_tariffs, has_active, sbp_enabled, stars_enabled


# ---------------------------------------------------------------------------
# Scenario B.1–B.2: Deep link /start ch_<id> & renewal callback
# ---------------------------------------------------------------------------


@router.message(CommandStart(deep_link=True))
async def cmd_start_deeplink(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None:
        return

    await state.clear()
    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )

    channel_id = _parse_channel_deeplink(command.args)
    if channel_id is None:
        await message.answer(
            "⚠️ Некорректная ссылка приглашения. Перейдите в главное меню.",
            reply_markup=back_to_main_kb(),
        )
        return

    text, tariffs, has_active, sbp_enabled, stars_enabled = await _build_paywall_view(
        session,
        channel_id=channel_id,
        user_id=user.id,
        settings=settings,
    )
    if tariffs is None:
        await message.answer(text, reply_markup=back_to_main_kb())
        return

    await message.answer(
        text,
        reply_markup=subscriber_tariffs_kb(
            channel_id,
            tariffs,
            has_active_subscription=has_active,
            sbp_enabled=sbp_enabled,
            stars_enabled=stars_enabled,
        ),
    )


@router.callback_query(SubscriberChannelCB.filter())
async def cb_open_channel_paywall(
    callback: CallbackQuery,
    callback_data: SubscriberChannelCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    await state.clear()
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )

    text, tariffs, has_active, sbp_enabled, stars_enabled = await _build_paywall_view(
        session,
        channel_id=callback_data.channel_id,
        user_id=user.id,
        settings=settings,
    )
    markup = (
        subscriber_tariffs_kb(
            callback_data.channel_id,
            tariffs,
            has_active_subscription=has_active,
            sbp_enabled=sbp_enabled,
            stars_enabled=stars_enabled,
        )
        if tariffs is not None
        else back_to_main_kb()
    )

    if isinstance(callback.message, Message):
        # Invoice messages cannot be edited into text; safe_edit_text handles fallback cleanly.
        await safe_edit_text(callback.message, text, reply_markup=markup)
    await safe_answer_callback(callback)


@router.callback_query(SubscriberInviteCB.filter())
async def cb_get_subscriber_invite_link(
    callback: CallbackQuery,
    callback_data: SubscriberInviteCB,
    bot: Bot,
    session: AsyncSession,
) -> None:
    """Issue a fresh single-use invite link for a user with an active subscription."""
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    channel = await db.get_channel_by_id(session, callback_data.channel_id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    active_sub = await db.get_active_subscription(
        session,
        user_id=user.id,
        channel_id=channel.id,
        only_non_expired=True,
    )
    if active_sub is None:
        await safe_answer_callback(
            callback,
            "У вас нет действующей подписки на этот канал. Оформите или продлите доступ.",
            show_alert=True,
        )
        return

    try:
        invite_link = await bot.create_chat_invite_link(
            chat_id=channel.tg_channel_id,
            member_limit=1,
            name=f"Rejoin #{active_sub.id}"[:32],
        )
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.error(
            "Failed to create re-entry invite link (channel=%s, sub=%s, user=%s): %s",
            channel.id,
            active_sub.id,
            callback.from_user.id,
            exc,
        )
        await safe_answer_callback(
            callback,
            "Не удалось создать ссылку для входа. Проверьте позже или свяжитесь с владельцем канала.",
            show_alert=True,
        )
        return

    expiry_line = (
        "♾ <b>Срок доступа:</b> Навсегда"
        if active_sub.expires_at is None
        else f"📅 <b>Подписка активна до:</b> {format_datetime(active_sub.expires_at)}"
    )
    text = (
        f"🔗 <b>Ссылка для входа в канал «{escape_html(channel.title)}»</b>\n\n"
        f"{expiry_line}\n\n"
        "👇 Нажмите кнопку ниже, чтобы вернуться в канал. "
        "<i>Ссылка одноразовая и действует только для одного входа.</i>"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=invite_link_kb(invite_link.invite_link),
        )
    await safe_answer_callback(callback, "Одноразовая ссылка создана!")


async def _show_catalog_page(
    callback: CallbackQuery,
    session: AsyncSession,
    *,
    page: int,
    settings: Settings | None = None,
) -> None:
    total = await db.count_public_channels(session)
    total_pages = max(1, (total + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE)
    current_page = min(max(1, page), total_pages)
    offset = (current_page - 1) * CATALOG_PAGE_SIZE

    channels = (
        await db.get_public_channels(
            session,
            limit=CATALOG_PAGE_SIZE,
            offset=offset,
        )
        if total > 0
        else []
    )
    if total == 0:
        text = (
            "🛍 <b>Каталог каналов</b>\n\n"
            "В каталоге пока нет открытых каналов. Вы можете перейти в нужный "
            "канал по прямой пригласительной ссылке от его владельца."
        )
    else:
        lines = [
            f"🛍 <b>Каталог каналов</b> (стр. <b>{current_page}/{total_pages}</b>)\n"
        ]
        for idx, ch in enumerate(channels, start=offset + 1):
            active_tariffs = [t for t in ch.tariffs if t.is_active]
            price_hints: list[str] = []
            if _is_channel_sbp_enabled(ch, settings):
                rub_prices = [t.price_rub for t in active_tariffs if (t.price_rub or 0) > 0]
                if rub_prices:
                    price_hints.append(f"от {min(rub_prices)} ₽")
            if _is_channel_stars_enabled(ch, settings):
                stars_prices = [t.price_stars for t in active_tariffs if (t.price_stars or 0) > 0]
                if stars_prices:
                    price_hints.append(f"от {min(stars_prices)} ⭐")
            price_str = f" — {' / '.join(price_hints)}" if price_hints else ""

            entry = f"{idx}. <b>{escape_html(ch.title)}</b>{price_str}"
            if ch.description:
                short_desc = ch.description.strip().replace("\n", " ")
                if len(short_desc) > 80:
                    short_desc = short_desc[:77].rstrip() + "..."
                entry += f"\n    <i>{escape_html(short_desc)}</i>"
            lines.append(entry)
        lines.append("\nВыберите канал ниже, чтобы посмотреть тарифы и оформить подписку:")
        text = "\n".join(lines)

    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=catalog_channels_kb(
                channels,
                page=current_page,
                total_pages=total_pages,
            ),
        )
    await safe_answer_callback(callback)


@router.callback_query(MenuCB.filter(F.action == "catalog"))
async def cb_open_catalog(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    await state.clear()
    await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    await _show_catalog_page(callback, session, page=1, settings=settings)


@router.callback_query(CatalogPageCB.filter())
async def cb_catalog_page(
    callback: CallbackQuery,
    callback_data: CatalogPageCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    await state.clear()
    await _show_catalog_page(
        callback,
        session,
        page=callback_data.page,
        settings=settings,
    )


@router.callback_query(MenuCB.filter(F.action == "my_subscriptions"))
async def cb_my_subscriptions(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    await state.clear()
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    subscriptions = await db.get_user_subscriptions(session, user.id)
    now = utcnow()

    if not subscriptions:
        text = (
            "🎫 <b>Мои подписки</b>\n\n"
            "У вас пока нет оформленных подписок.\n"
            "Чтобы оформить доступ к закрытому каналу, перейдите по специальной "
            "ссылке от его владельца."
        )
    else:
        lines = ["🎫 <b>Мои подписки</b>\n"]
        for sub in subscriptions[:15]:
            channel_title = (
                escape_html(sub.channel.title)
                if sub.channel is not None
                else f"Канал #{sub.channel_id}"
            )
            tariff_name = (
                escape_html(sub.tariff.name)
                if sub.tariff is not None
                else "Тариф"
            )
            is_active = sub.status == SubscriptionStatus.ACTIVE.value and (
                sub.expires_at is None or sub.expires_at > now
            )
            if is_active:
                badge = "🟢 Активна"
                expiry_info = (
                    "Навсегда"
                    if sub.expires_at is None
                    else f"до {format_datetime(sub.expires_at)}"
                )
            else:
                badge = "🔴 Истекла"
                expiry_info = format_datetime(sub.expires_at)

            lines.append(
                f"• <b>{channel_title}</b>\n"
                f"  {badge} · {tariff_name} ({expiry_info})"
            )
        lines.append(
            "\nНажмите на канал ниже, чтобы получить ссылку для входа, продлить "
            "или оформить подписку снова:"
        )
        text = "\n".join(lines)

    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=my_subscriptions_kb(subscriptions),
        )
    await safe_answer_callback(callback)


# ---------------------------------------------------------------------------
# Scenario B.3: Payment flow (SBP RUB & Telegram Stars XTR)
# ---------------------------------------------------------------------------


async def _send_stars_invoice(
    callback: CallbackQuery,
    *,
    bot: Bot,
    channel: Channel,
    tariff: Tariff,
) -> None:
    stars_price = tariff.price_stars or 0
    if stars_price <= 0:
        await safe_answer_callback(
            callback,
            "Оплата через Telegram Stars для этого тарифа недоступна.",
            show_alert=True,
        )
        return

    duration_label = format_duration(tariff.effective_duration_minutes)
    invoice_title = f"Доступ: {channel.title}"[:32]
    invoice_description = (
        f"Тариф «{tariff.name}» ({duration_label}) для доступа к закрытому каналу «{channel.title}»."
    )[:255]

    try:
        await bot.send_invoice(
            chat_id=callback.from_user.id,
            title=invoice_title,
            description=invoice_description,
            payload=_build_invoice_payload(channel.id, tariff.id),
            provider_token="",
            currency="XTR",
            prices=[
                LabeledPrice(
                    label=tariff.name[:32],
                    amount=stars_price,
                )
            ],
            reply_markup=invoice_pay_kb(stars_price, channel.id),
        )
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.error(
            "Failed to send Stars invoice (channel=%s, tariff=%s, user=%s): %s",
            channel.id,
            tariff.id,
            callback.from_user.id,
            exc,
        )
        await safe_answer_callback(
            callback,
            "Не удалось выставить счёт. Попробуйте позже.",
            show_alert=True,
        )
        return

    await safe_answer_callback(callback)


async def _start_sbp_payment(
    callback: CallbackQuery,
    *,
    bot: Bot,
    session: AsyncSession,
    channel: Channel,
    tariff: Tariff,
    settings: Settings | None,
) -> None:
    if not _is_channel_sbp_enabled(channel, settings) or settings is None:
        await safe_answer_callback(
            callback,
            "Оплата по СБП для этого канала не настроена.",
            show_alert=True,
        )
        return

    rub_price = tariff.price_rub or 0
    if rub_price <= 0:
        await safe_answer_callback(
            callback,
            "Оплата по СБП для этого тарифа недоступна.",
            show_alert=True,
        )
        return

    try:
        yk_client = build_channel_yookassa_client(channel, settings)
    except (SBPProviderError, CryptoError) as exc:
        logger.error(
            "Failed to initialize channel YooKassa client (channel=%s): %s",
            channel.id,
            exc,
        )
        fallback_hint = (
            " Попробуйте Telegram Stars."
            if _is_channel_stars_enabled(channel, settings)
            else " Попробуйте позже."
        )
        await safe_answer_callback(
            callback,
            f"Оплата по СБП для этого канала временно недоступна.{fallback_hint}",
            show_alert=True,
        )
        return

    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )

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
        return_url = settings.SBP_RETURN_URL
        if not return_url:
            from bot.runtime import get_runtime

            try:
                bot_username = await get_runtime().get_bot_username()
            except Exception:
                bot_info = await bot.me()
                bot_username = bot_info.username or ""
            return_url = (
                f"https://t.me/{bot_username}"
                if bot_username
                else settings.WEBHOOK_URL
            )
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
            "Failed to create channel YooKassa SBP payment (payment_id=%s, channel=%s, tariff=%s): %s",
            db_payment.id,
            channel.id,
            tariff.id,
            exc,
        )
        await db.update_payment_external_details(
            session,
            db_payment,
            status=PaymentStatus.FAILED.value,
        )
        retry_hint = (
            "Попробуйте позже или выберите другой способ."
            if _is_channel_stars_enabled(channel, settings)
            else "Попробуйте ещё раз чуть позже."
        )
        await safe_answer_callback(
            callback,
            f"Не удалось создать платёж по СБП. {retry_hint}",
            show_alert=True,
        )
        return

    await db.update_payment_external_details(
        session,
        db_payment,
        external_payment_id=external_id,
        payment_url=payment_url,
        status=PaymentStatus.PENDING.value,
    )

    duration_label = format_duration(tariff.effective_duration_minutes)
    text = (
        f"📱 <b>Оплата по СБП</b>\n\n"
        f"📢 Канал: <b>{escape_html(channel.title)}</b>\n"
        f"💳 Тариф: <b>{escape_html(tariff.name)}</b> ({duration_label})\n"
        f"💰 К оплате: <b>{rub_price} ₽</b>\n\n"
        "1. Нажмите <b>«🔗 Перейти к оплате по СБП»</b> и завершите платёж.\n"
        "2. После оплаты вернитесь в бот и нажмите <b>«🔄 Я оплатил — проверить»</b>."
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=sbp_payment_kb(payment_url, db_payment.id, channel.id),
        )
    await safe_answer_callback(callback)


@router.callback_query(BuyTariffCB.filter())
async def cb_buy_tariff(
    callback: CallbackQuery,
    callback_data: BuyTariffCB,
    bot: Bot,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    channel = await db.get_channel_by_id(session, callback_data.channel_id)
    if channel is None or not channel.is_active:
        await safe_answer_callback(
            callback,
            "Этот канал больше не доступен для подписки.",
            show_alert=True,
        )
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None or not tariff.is_active:
        await safe_answer_callback(
            callback,
            "Выбранный тариф больше не активен.",
            show_alert=True,
        )
        return

    sbp_available = _is_channel_sbp_enabled(channel, settings) and (tariff.price_rub or 0) > 0
    stars_available = (
        _is_channel_stars_enabled(channel, settings) and (tariff.price_stars or 0) > 0
    )

    if sbp_available and stars_available:
        duration_label = format_duration(tariff.effective_duration_minutes)
        prices = format_tariff_prices(tariff.price_stars, tariff.price_rub)
        text = (
            f"💳 <b>Выберите способ оплаты</b>\n\n"
            f"📢 Канал: <b>{escape_html(channel.title)}</b>\n"
            f"🏷 Тариф: <b>{escape_html(tariff.name)}</b> ({duration_label})\n"
            f"💰 Стоимость: <b>{prices}</b>"
        )
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                text,
                reply_markup=payment_method_kb(
                    channel.id,
                    tariff,
                    sbp_enabled=sbp_available,
                    stars_enabled=stars_available,
                ),
            )
        await safe_answer_callback(callback)
        return

    if sbp_available:
        await _start_sbp_payment(
            callback,
            bot=bot,
            session=session,
            channel=channel,
            tariff=tariff,
            settings=settings,
        )
        return

    if stars_available:
        await _send_stars_invoice(
            callback,
            bot=bot,
            channel=channel,
            tariff=tariff,
        )
        return

    await safe_answer_callback(
        callback,
        "Для этого тарифа нет доступных способов оплаты (владелец канала не настроил СБП).",
        show_alert=True,
    )


@router.callback_query(PayMethodCB.filter())
async def cb_select_payment_method(
    callback: CallbackQuery,
    callback_data: PayMethodCB,
    bot: Bot,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    channel = await db.get_channel_by_id(session, callback_data.channel_id)
    if channel is None or not channel.is_active:
        await safe_answer_callback(
            callback,
            "Этот канал больше не доступен для подписки.",
            show_alert=True,
        )
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None or not tariff.is_active:
        await safe_answer_callback(
            callback,
            "Выбранный тариф больше не активен.",
            show_alert=True,
        )
        return

    if callback_data.method == "sbp":
        await _start_sbp_payment(
            callback,
            bot=bot,
            session=session,
            channel=channel,
            tariff=tariff,
            settings=settings,
        )
        return

    if callback_data.method == "stars":
        if not _is_channel_stars_enabled(channel, settings):
            await safe_answer_callback(
                callback,
                "Оплата через Telegram Stars для этого канала недоступна. Используйте СБП.",
                show_alert=True,
            )
            return
        await _send_stars_invoice(
            callback,
            bot=bot,
            channel=channel,
            tariff=tariff,
        )
        return

    await safe_answer_callback(callback, "Неизвестный способ оплаты.", show_alert=True)


@router.callback_query(CheckPaymentCB.filter())
async def cb_check_sbp_payment(
    callback: CallbackQuery,
    callback_data: CheckPaymentCB,
    bot: Bot,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    payment = await db.get_payment_by_id(session, callback_data.payment_id)
    if (
        payment is None
        or payment.user_id != user.id
        or payment.payment_scope != PaymentScope.CHANNEL.value
    ):
        await safe_answer_callback(callback, "Платёж не найден.", show_alert=True)
        return

    if payment.status == PaymentStatus.PAID.value and payment.subscription_id is not None:
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                "✅ <b>Оплата уже подтверждена!</b>\n\n"
                "Ваша подписка активирована. Перейдите в раздел «Мои подписки», "
                "чтобы получить ссылку для входа в канал.",
                reply_markup=back_to_main_kb(),
            )
        await safe_answer_callback(callback, "Оплата уже подтверждена!")
        return

    if payment.status in {PaymentStatus.CANCELED.value, PaymentStatus.FAILED.value}:
        await safe_answer_callback(
            callback,
            "Этот платёж был отменён или завершился ошибкой. Оформите новый заказ.",
            show_alert=True,
        )
        return

    if not payment.external_payment_id or settings is None:
        await safe_answer_callback(
            callback,
            "Невозможно проверить статус платежа. Обратитесь в поддержку.",
            show_alert=True,
        )
        return

    channel = payment.channel or (
        await db.get_channel_by_id(session, payment.channel_id)
        if payment.channel_id is not None
        else None
    )

    try:
        if payment.provider == "yookassa" or (channel is not None and channel.has_yookassa):
            if channel is None:
                raise SBPProviderError("Канал платежа не найден.")
            yk_client = build_channel_yookassa_client(channel, settings)
            payment_info = await yk_client.get_payment(payment.external_payment_id)
            status_value = YooKassaClient.map_status(payment_info.status)
        elif settings.SBP_ENABLED:
            provider = get_sbp_provider(settings)
            status_value = await provider.check_status(payment.external_payment_id)
        else:
            raise SBPProviderError("Проверка статуса СБП для этого платежа недоступна.")
    except (SBPProviderError, CryptoError, Exception) as exc:
        logger.error(
            "Failed to check SBP payment status (payment_id=%s, ext_id=%s): %s",
            payment.id,
            payment.external_payment_id,
            exc,
        )
        await safe_answer_callback(
            callback,
            "Не удалось проверить статус оплаты. Попробуйте ещё раз через пару секунд.",
            show_alert=True,
        )
        return

    if status_value == PaymentStatus.PAID.value:
        fulfillment = await fulfill_paid_subscription(
            bot=bot,
            session=session,
            payment=payment,
            notify_user=False,
        )
        channel = channel or (
            await db.get_channel_by_id(session, payment.channel_id)
            if payment.channel_id is not None
            else None
        )
        tariff = payment.tariff or (
            await db.get_tariff_by_id(
                session,
                payment.tariff_id,
                channel_id=payment.channel_id,
            )
            if payment.tariff_id is not None and payment.channel_id is not None
            else None
        )
        channel_title = escape_html(channel.title) if channel else f"Канал #{payment.channel_id}"
        tariff_name = escape_html(tariff.name) if tariff else f"Тариф #{payment.tariff_id}"
        action_word = "продлена" if fulfillment.is_extended else "оформлена"
        sub = fulfillment.subscription
        expiry_line = (
            "♾ <b>Срок доступа:</b> Навсегда"
            if sub is None or sub.expires_at is None
            else f"📅 <b>Доступ активен до:</b> {format_datetime(sub.expires_at)}"
        )

        if fulfillment.invite_url is None:
            text = (
                f"✅ <b>Оплата прошла успешно!</b> Подписка на канал "
                f"<b>{channel_title}</b> {action_word}.\n"
                f"{expiry_line}\n\n"
                "⚠️ Однако бот не смог создать пригласительную ссылку (возможно, у него "
                "отозвали права администратора в канале). Пожалуйста, свяжитесь с владельцем "
                "канала и сообщите ID платежа:\n"
                f"<code>{escape_html(payment.external_payment_id)}</code>"
            )
            markup = back_to_main_kb()
        else:
            text = (
                f"✅ <b>Оплата по СБП прошла успешно!</b>\n\n"
                f"📢 Канал: <b>{channel_title}</b>\n"
                f"💳 Тариф: <b>{tariff_name}</b> ({payment.amount} ₽)\n"
                f"📌 Статус: подписка {action_word}\n"
                f"{expiry_line}\n\n"
                "👇 Нажмите кнопку ниже, чтобы перейти в канал. "
                "<i>Ссылка одноразовая и действует только для одного входа.</i>"
            )
            markup = invite_link_kb(fulfillment.invite_url)

        if isinstance(callback.message, Message):
            await safe_edit_text(callback.message, text, reply_markup=markup)
        await safe_answer_callback(callback, "Оплата подтверждена!")
        return

    if status_value in {PaymentStatus.CANCELED.value, PaymentStatus.FAILED.value}:
        await db.update_payment_external_details(
            session,
            payment,
            status=status_value,
        )
        if isinstance(callback.message, Message):
            retry_markup = (
                renew_subscription_kb(
                    payment.channel_id,
                    button_text="🔄 Выбрать тариф снова",
                )
                if payment.channel_id is not None
                else back_to_main_kb()
            )
            await safe_edit_text(
                callback.message,
                "❌ <b>Платёж по СБП был отменён или не завершён.</b>\n\n"
                "Вы можете выбрать тариф и попробовать оплатить снова:",
                reply_markup=retry_markup,
            )
        await safe_answer_callback(callback, "Платёж отменён.", show_alert=True)
        return

    await safe_answer_callback(
        callback,
        "⏳ Платёж ещё не поступил. Завершите оплату и нажмите «Проверить» снова.",
        show_alert=True,
    )


@router.pre_checkout_query()
async def process_pre_checkout_query(
    pre_checkout_query: PreCheckoutQuery,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    parsed = _parse_invoice_payload(pre_checkout_query.invoice_payload)
    if parsed is None:
        await pre_checkout_query.answer(
            ok=False,
            error_message="Некорректные данные платежа. Попробуйте выбрать тариф заново.",
        )
        return

    channel_id, tariff_id = parsed
    channel = await db.get_channel_by_id(session, channel_id)
    tariff = await db.get_tariff_by_id(session, tariff_id, channel_id=channel_id)

    if channel is None or not channel.is_active:
        await pre_checkout_query.answer(
            ok=False,
            error_message="Канал временно недоступен для оплаты.",
        )
        return

    if not _is_channel_stars_enabled(channel, settings):
        await pre_checkout_query.answer(
            ok=False,
            error_message="Оплата через Telegram Stars для этого канала недоступна. Используйте СБП.",
        )
        return

    if tariff is None or not tariff.is_active:
        await pre_checkout_query.answer(
            ok=False,
            error_message="Этот тариф больше не доступен. Выберите другой тариф.",
        )
        return

    if pre_checkout_query.currency != "XTR" or pre_checkout_query.total_amount != tariff.price_stars:
        await pre_checkout_query.answer(
            ok=False,
            error_message="Стоимость тарифа изменилась. Запросите новый счёт.",
        )
        return

    await pre_checkout_query.answer(ok=True)


@router.message(F.successful_payment)
async def process_successful_payment(
    message: Message,
    bot: Bot,
    session: AsyncSession,
) -> None:
    if message.from_user is None or message.successful_payment is None:
        return

    payment = message.successful_payment
    charge_id = payment.telegram_payment_charge_id

    existing_payment = await db.get_payment_by_charge_id(session, charge_id)
    if existing_payment is not None:
        logger.info(
            "Ignoring duplicate successful_payment webhook (charge_id=%s, payment_id=%s, user=%s)",
            charge_id,
            existing_payment.id,
            message.from_user.id,
        )
        return

    parsed = _parse_invoice_payload(payment.invoice_payload)
    if parsed is None:
        logger.error(
            "Received successful_payment with unknown payload=%r from user=%s (charge=%s)",
            payment.invoice_payload,
            message.from_user.id,
            payment.telegram_payment_charge_id,
        )
        await message.answer(
            "✅ Оплата получена, но возникла ошибка при определении тарифа. "
            "Свяжитесь с поддержкой и укажите ID платежа: "
            f"<code>{escape_html(payment.telegram_payment_charge_id)}</code>."
        )
        return

    channel_id, tariff_id = parsed
    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    channel = await db.get_channel_by_id(session, channel_id)
    tariff = await db.get_tariff_by_id(session, tariff_id, channel_id=channel_id)

    if channel is None or tariff is None:
        logger.error(
            "Channel (%s) or tariff (%s) missing after payment %s",
            channel_id,
            tariff_id,
            payment.telegram_payment_charge_id,
        )
        await message.answer(
            "✅ Оплата получена, но канал или тариф не найден в системе. "
            "Свяжитесь с поддержкой и передайте ID платежа: "
            f"<code>{escape_html(payment.telegram_payment_charge_id)}</code>."
        )
        return

    db_payment = await db.create_payment(
        session,
        user_id=user.id,
        channel_id=channel.id,
        tariff_id=tariff.id,
        amount=payment.total_amount,
        provider=PaymentProvider.STARS.value,
        currency=payment.currency or "XTR",
        status=PaymentStatus.PENDING.value,
        external_payment_id=charge_id,
    )

    fulfillment = await fulfill_paid_subscription(
        bot=bot,
        session=session,
        payment=db_payment,
        notify_user=False,
    )

    action_word = "продлена" if fulfillment.is_extended else "оформлена"
    expiry_line = (
        "♾ <b>Срок доступа:</b> Навсегда"
        if fulfillment.subscription.expires_at is None
        else f"📅 <b>Доступ активен до:</b> {format_datetime(fulfillment.subscription.expires_at)}"
    )

    if fulfillment.invite_url is None:
        await message.answer(
            f"✅ <b>Оплата прошла успешно!</b> Подписка на канал "
            f"<b>{escape_html(channel.title)}</b> {action_word}.\n"
            f"{expiry_line}\n\n"
            "⚠️ Однако бот не смог создать пригласительную ссылку (возможно, у него "
            "отозвали права администратора в канале). Пожалуйста, свяжитесь с владельцем "
            "канала и сообщите ID платежа:\n"
            f"<code>{escape_html(payment.telegram_payment_charge_id)}</code>",
            reply_markup=back_to_main_kb(),
        )
        return

    await message.answer(
        f"✅ <b>Оплата прошла успешно!</b>\n\n"
        f"📢 Канал: <b>{escape_html(channel.title)}</b>\n"
        f"💳 Тариф: <b>{escape_html(tariff.name)}</b> ({payment.total_amount} ⭐)\n"
        f"📌 Статус: подписка {action_word}\n"
        f"{expiry_line}\n\n"
        "👇 Нажмите кнопку ниже, чтобы перейти в канал. "
        "<i>Ссылка одноразовая и действует только для одного входа.</i>",
        reply_markup=invite_link_kb(fulfillment.invite_url),
    )


# ---------------------------------------------------------------------------
# Channel Join Request access control
# ---------------------------------------------------------------------------


@router.chat_join_request()
async def process_chat_join_request(
    join_request: ChatJoinRequest,
    bot: Bot,
    session: AsyncSession,
) -> None:
    """Approve join requests only for users with a valid active subscription."""
    channel = await db.get_channel_by_tg_id(session, join_request.chat.id)
    if channel is None:
        logger.debug(
            "Ignoring chat_join_request for unmanaged chat=%s from user=%s",
            join_request.chat.id,
            join_request.from_user.id,
        )
        return

    user = await db.get_user_by_telegram_id(session, join_request.from_user.id)
    active_sub = (
        await db.get_active_subscription(
            session,
            user_id=user.id,
            channel_id=channel.id,
            only_non_expired=True,
        )
        if user is not None
        else None
    )

    if active_sub is not None:
        try:
            await bot.approve_chat_join_request(
                chat_id=join_request.chat.id,
                user_id=join_request.from_user.id,
            )
            logger.info(
                "Approved chat_join_request for user=%s in channel=%s (sub=%s)",
                join_request.from_user.id,
                channel.id,
                active_sub.id,
            )
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
            logger.error(
                "Failed to approve chat_join_request for user=%s in channel=%s: %s",
                join_request.from_user.id,
                channel.id,
                exc,
            )
        return

    try:
        await bot.decline_chat_join_request(
            chat_id=join_request.chat.id,
            user_id=join_request.from_user.id,
        )
        logger.info(
            "Declined chat_join_request for user=%s in channel=%s (no active subscription)",
            join_request.from_user.id,
            channel.id,
        )
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.warning(
            "Failed to decline chat_join_request for user=%s in channel=%s: %s",
            join_request.from_user.id,
            channel.id,
            exc,
        )

    try:
        await bot.send_message(
            chat_id=join_request.user_chat_id,
            text=(
                f"🔒 <b>Доступ в канал «{escape_html(channel.title)}» — по подписке</b>\n\n"
                "Ваша заявка на вступление отклонена, так как у вас нет действующей подписки.\n"
                "Нажмите кнопку ниже, чтобы выбрать тариф и оплатить доступ:"
            ),
            reply_markup=renew_subscription_kb(
                channel.id,
                button_text="💳 Оплатить доступ",
            ),
        )
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.warning(
            "Could not send payment link to user=%s after declining join request for channel=%s: %s",
            join_request.from_user.id,
            channel.id,
            exc,
        )
