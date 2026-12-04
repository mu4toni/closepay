from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import Settings
from bot.database import requests as db
from bot.database.models import (
    PaymentProvider,
    PaymentScope,
    PaymentStatus,
    PlatformTariff,
    SubscriptionStatus,
)
from bot.keyboards import (
    BuyPlatformTariffCB,
    CheckPlatformPaymentCB,
    MenuCB,
    PlatformPayMethodCB,
    platform_access_granted_kb,
    platform_invoice_pay_kb,
    platform_payment_method_kb,
    platform_sbp_payment_kb,
    platform_tariffs_kb,
    renew_platform_access_kb,
)
from bot.services import (
    SBPProviderError,
    YooKassaClient,
    build_platform_yookassa_client,
    format_platform_access_granted_text,
    fulfill_paid_subscription,
    get_sbp_provider,
)
from bot.utils import (
    escape_html,
    format_duration,
    format_tariff_prices,
    safe_answer_callback,
    safe_edit_text,
    utcnow,
)

logger = logging.getLogger(__name__)

router = Router(name="platform_billing")

PLATFORM_INVOICE_PAYLOAD_PREFIX = "plat"


def _build_platform_invoice_payload(tariff_id: int) -> str:
    return f"{PLATFORM_INVOICE_PAYLOAD_PREFIX}:{tariff_id}"


def _parse_platform_invoice_payload(payload: str) -> int | None:
    parts = payload.split(":")
    if len(parts) != 2 or parts[0] != PLATFORM_INVOICE_PAYLOAD_PREFIX:
        return None
    try:
        tariff_id = int(parts[1])
    except ValueError:
        return None
    return tariff_id if tariff_id > 0 else None


def _is_sbp_enabled(settings: Settings | None) -> bool:
    return bool(
        settings is not None and (settings.has_platform_yookassa or settings.SBP_ENABLED)
    )


def _use_platform_yookassa(settings: Settings) -> bool:
    if settings.YOOKASSA_SHOP_ID and settings.YOOKASSA_SECRET_KEY:
        return True
    return (
        settings.SBP_ENABLED
        and settings.SBP_PROVIDER.strip().lower() == "yookassa"
        and settings.has_platform_yookassa
    )


async def build_platform_paywall_view(
    session: AsyncSession,
    user_id: int,
    *,
    sbp_enabled: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build text and keyboard for the channel-owner SaaS access paywall screen."""
    tariffs = await db.get_platform_tariffs(session, active_only=True)
    payable_tariffs = [
        tariff
        for tariff in tariffs
        if (sbp_enabled and (tariff.price_rub or 0) > 0) or (tariff.price_stars or 0) > 0
    ]
    existing_sub = await db.get_platform_subscription(session, user_id)
    now = utcnow()

    parts = [
        "💼 <b>Доступ для владельцев каналов</b>",
        (
            "Подключите доступ к платформе, чтобы монетизировать свои закрытые "
            "Telegram-каналы и чаты:\n"
            "• Подключение каналов и гибкая настройка тарифов (СБП ₽ и Stars ⭐)\n"
            "• Автоматическая выдача одноразовых ссылок и контроль заявок\n"
            "• Напоминания подписчикам за 3 дня и авто-удаление при просрочке\n"
            "• Статистика выручки, список подписчиков и ручная выдача доступа"
        ),
    ]

    if existing_sub is not None:
        is_active = existing_sub.status == SubscriptionStatus.ACTIVE.value and (
            existing_sub.expires_at is None or existing_sub.expires_at > now
        )
        if is_active:
            if existing_sub.expires_at is None:
                parts.append("✨ <i>У вас уже действует бессрочный доступ владельца.</i>")
            else:
                parts.append(
                    "⏳ <i>Ваш текущий доступ владельца активен до "
                    f"<b>{existing_sub.expires_at.strftime('%d.%m.%Y')}</b>. "
                    "При продлении новый срок прибавится к текущему.</i>"
                )
        elif existing_sub.expires_at is not None:
            parts.append(
                "⚠️ <i>Срок вашей прошлой подписки истёк "
                f"<b>{existing_sub.expires_at.strftime('%d.%m.%Y')}</b>. "
                "Продлите доступ, чтобы снова управлять каналами и принимать подписчиков.</i>"
            )
        else:
            parts.append(
                "⚠️ <i>Ваш предыдущий доступ владельца неактивен. "
                "Выберите тариф ниже, чтобы восстановить доступ.</i>"
            )

    if payable_tariffs:
        tariff_lines = ["💳 <b>Доступные тарифы платформы:</b>"]
        for tariff in payable_tariffs:
            prices = format_tariff_prices(
                tariff.price_stars,
                tariff.price_rub,
                include_sbp=sbp_enabled,
                include_stars=True,
            )
            duration = format_duration(tariff.effective_duration_minutes)
            line = f"• <b>{escape_html(tariff.name)}</b> — {prices} ({duration})"
            if tariff.description:
                line += f"\n  <i>{escape_html(tariff.description)}</i>"
            tariff_lines.append(line)
        parts.append("\n".join(tariff_lines))
        if sbp_enabled:
            parts.append(
                "Выберите подходящий тариф для оплаты через <b>СБП (₽)</b> или "
                "<b>Telegram Stars (⭐)</b>:"
            )
        else:
            parts.append("Выберите подходящий тариф для оплаты через <b>Telegram Stars (⭐)</b>:")
    else:
        parts.append(
            "<i>В данный момент доступные тарифы платформы ещё не настроены. "
            "Обратитесь к администратору бота.</i>"
        )

    return "\n\n".join(parts), platform_tariffs_kb(payable_tariffs, sbp_enabled=sbp_enabled)


# ---------------------------------------------------------------------------
# Entry point: Platform access paywall & tariff selection
# ---------------------------------------------------------------------------


@router.callback_query(MenuCB.filter(F.action == "platform_access"))
async def cb_open_platform_access(
    callback: CallbackQuery,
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
    text, markup = await build_platform_paywall_view(
        session,
        user.id,
        sbp_enabled=_is_sbp_enabled(settings),
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=markup)
    await safe_answer_callback(callback)


async def _send_platform_stars_invoice(
    callback: CallbackQuery,
    *,
    bot: Bot,
    tariff: PlatformTariff,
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
    invoice_title = f"Доступ владельца: {tariff.name}"[:32]
    invoice_description = (
        f"Тариф платформы «{tariff.name}» ({duration_label}) — "
        "доступ к функциям владельца каналов."
    )[:255]

    try:
        await bot.send_invoice(
            chat_id=callback.from_user.id,
            title=invoice_title,
            description=invoice_description,
            payload=_build_platform_invoice_payload(tariff.id),
            provider_token="",
            currency="XTR",
            prices=[
                LabeledPrice(
                    label=tariff.name[:32],
                    amount=stars_price,
                )
            ],
            reply_markup=platform_invoice_pay_kb(stars_price),
        )
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.error(
            "Failed to send platform Stars invoice (tariff=%s, user=%s): %s",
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


async def _start_platform_sbp_payment(
    callback: CallbackQuery,
    *,
    bot: Bot,
    session: AsyncSession,
    tariff: PlatformTariff,
    settings: Settings | None,
) -> None:
    if not _is_sbp_enabled(settings) or settings is None:
        await safe_answer_callback(
            callback,
            "Оплата по СБП сейчас отключена.",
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

    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )

    use_yookassa = _use_platform_yookassa(settings)
    provider_name = "yookassa" if use_yookassa else settings.SBP_PROVIDER.strip().lower()
    db_payment = await db.create_payment(
        session,
        user_id=user.id,
        payment_scope=PaymentScope.PLATFORM.value,
        platform_tariff_id=tariff.id,
        amount=rub_price,
        provider=provider_name,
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
        description = f"Доступ владельца к платформе — {tariff.name}"
        if use_yookassa:
            yk_client = build_platform_yookassa_client(settings)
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
            created_status = PaymentStatus.PENDING.value
        else:
            provider = get_sbp_provider(settings)
            created = await provider.create_payment(
                order_id=db_payment.id,
                amount_rub=rub_price,
                description=description,
                return_url=return_url,
            )
            external_id = created.external_id
            payment_url = created.payment_url
            created_status = created.status
    except (SBPProviderError, Exception) as exc:
        logger.error(
            "Failed to create platform SBP payment (payment_id=%s, tariff=%s): %s",
            db_payment.id,
            tariff.id,
            exc,
        )
        await db.update_payment_external_details(
            session,
            db_payment,
            status=PaymentStatus.FAILED.value,
        )
        await safe_answer_callback(
            callback,
            "Не удалось создать платёж по СБП. Попробуйте позже или выберите другой способ.",
            show_alert=True,
        )
        return

    await db.update_payment_external_details(
        session,
        db_payment,
        external_payment_id=external_id,
        payment_url=payment_url,
        status=created_status,
    )

    duration_label = format_duration(tariff.effective_duration_minutes)
    text = (
        f"📱 <b>Оплата доступа владельца по СБП</b>\n\n"
        f"💼 Тариф: <b>{escape_html(tariff.name)}</b> ({duration_label})\n"
        f"💰 К оплате: <b>{rub_price} ₽</b>\n\n"
        "1. Нажмите <b>«🔗 Перейти к оплате по СБП»</b> и завершите платёж.\n"
        "2. После оплаты вернитесь в бот и нажмите <b>«🔄 Я оплатил — проверить»</b>."
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=platform_sbp_payment_kb(payment_url, db_payment.id),
        )
    await safe_answer_callback(callback)


@router.callback_query(BuyPlatformTariffCB.filter())
async def cb_buy_platform_tariff(
    callback: CallbackQuery,
    callback_data: BuyPlatformTariffCB,
    bot: Bot,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    tariff = await db.get_platform_tariff_by_id(session, callback_data.tariff_id)
    if tariff is None or not tariff.is_active:
        await safe_answer_callback(
            callback,
            "Выбранный тариф платформы больше не активен.",
            show_alert=True,
        )
        return

    sbp_available = _is_sbp_enabled(settings) and (tariff.price_rub or 0) > 0
    stars_available = (tariff.price_stars or 0) > 0

    if sbp_available and stars_available:
        duration_label = format_duration(tariff.effective_duration_minutes)
        prices = format_tariff_prices(tariff.price_stars, tariff.price_rub)
        text = (
            f"💼 <b>Выберите способ оплаты</b>\n\n"
            f"🏷 Тариф платформы: <b>{escape_html(tariff.name)}</b> ({duration_label})\n"
            f"💰 Стоимость: <b>{prices}</b>"
        )
        if tariff.description:
            text += f"\n\n📝 <i>{escape_html(tariff.description)}</i>"
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                text,
                reply_markup=platform_payment_method_kb(tariff),
            )
        await safe_answer_callback(callback)
        return

    if sbp_available:
        await _start_platform_sbp_payment(
            callback,
            bot=bot,
            session=session,
            tariff=tariff,
            settings=settings,
        )
        return

    if stars_available:
        await _send_platform_stars_invoice(
            callback,
            bot=bot,
            tariff=tariff,
        )
        return

    await safe_answer_callback(
        callback,
        "Для этого тарифа нет доступных способов оплаты.",
        show_alert=True,
    )


@router.callback_query(PlatformPayMethodCB.filter())
async def cb_select_platform_payment_method(
    callback: CallbackQuery,
    callback_data: PlatformPayMethodCB,
    bot: Bot,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    tariff = await db.get_platform_tariff_by_id(session, callback_data.tariff_id)
    if tariff is None or not tariff.is_active:
        await safe_answer_callback(
            callback,
            "Выбранный тариф платформы больше не активен.",
            show_alert=True,
        )
        return

    if callback_data.method == "sbp":
        await _start_platform_sbp_payment(
            callback,
            bot=bot,
            session=session,
            tariff=tariff,
            settings=settings,
        )
        return

    if callback_data.method == "stars":
        await _send_platform_stars_invoice(
            callback,
            bot=bot,
            tariff=tariff,
        )
        return

    await safe_answer_callback(callback, "Неизвестный способ оплаты.", show_alert=True)


@router.callback_query(CheckPlatformPaymentCB.filter())
async def cb_check_platform_sbp_payment(
    callback: CallbackQuery,
    callback_data: CheckPlatformPaymentCB,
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
        or payment.payment_scope != PaymentScope.PLATFORM.value
    ):
        await safe_answer_callback(callback, "Платёж не найден.", show_alert=True)
        return

    if payment.status == PaymentStatus.PAID.value and payment.paid_at is not None:
        platform_sub = await db.get_platform_subscription(session, user.id)
        if platform_sub is not None:
            tariff = payment.platform_tariff or (
                await db.get_platform_tariff_by_id(session, payment.platform_tariff_id)
                if payment.platform_tariff_id is not None
                else None
            )
            text = format_platform_access_granted_text(
                platform_sub,
                tariff_name=tariff.name if tariff is not None else None,
                amount_label=f"{payment.amount} ₽",
            )
        else:
            text = (
                "✅ <b>Оплата уже подтверждена!</b>\n\n"
                "Вам открыт доступ к функциям владельца каналов."
            )
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                text,
                reply_markup=platform_access_granted_kb(),
            )
        await safe_answer_callback(callback, "Оплата уже подтверждена!")
        return

    if payment.status in {PaymentStatus.CANCELED.value, PaymentStatus.FAILED.value}:
        await safe_answer_callback(
            callback,
            "Этот платёж был отменён или завершился ошибкой. Выберите тариф и попробуйте снова.",
            show_alert=True,
        )
        return

    if not payment.external_payment_id or not _is_sbp_enabled(settings) or settings is None:
        await safe_answer_callback(
            callback,
            "Невозможно проверить статус платежа. Обратитесь в поддержку.",
            show_alert=True,
        )
        return

    try:
        if payment.provider == "yookassa" or _use_platform_yookassa(settings):
            yk_client = build_platform_yookassa_client(settings)
            payment_info = await yk_client.get_payment(payment.external_payment_id)
            status_value = YooKassaClient.map_status(payment_info.status)
        else:
            provider = get_sbp_provider(settings)
            status_value = await provider.check_status(payment.external_payment_id)
    except (SBPProviderError, Exception) as exc:
        logger.error(
            "Failed to check platform SBP payment status (payment_id=%s, ext_id=%s): %s",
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
        platform_sub = fulfillment.platform_subscription or await db.get_platform_subscription(
            session,
            user.id,
        )
        tariff = payment.platform_tariff or (
            await db.get_platform_tariff_by_id(session, payment.platform_tariff_id)
            if payment.platform_tariff_id is not None
            else None
        )
        if platform_sub is not None:
            text = format_platform_access_granted_text(
                platform_sub,
                tariff_name=tariff.name if tariff is not None else None,
                amount_label=f"{payment.amount} ₽",
            )
        else:
            text = (
                "✅ <b>Оплата прошла!</b> Вам открыт доступ к функциям владельца каналов."
            )
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                text,
                reply_markup=platform_access_granted_kb(),
            )
        await safe_answer_callback(callback, "Оплата подтверждена!")
        return

    if status_value in {PaymentStatus.CANCELED.value, PaymentStatus.FAILED.value}:
        await db.update_payment_external_details(
            session,
            payment,
            status=status_value,
        )
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                "❌ <b>Платёж по СБП был отменён или не завершён.</b>\n\n"
                "Вы можете выбрать тариф платформы и попробовать оплатить снова:",
                reply_markup=renew_platform_access_kb(button_text="🔄 Выбрать тариф снова"),
            )
        await safe_answer_callback(callback, "Платёж отменён.", show_alert=True)
        return

    await safe_answer_callback(
        callback,
        "⏳ Платёж ещё не поступил. Завершите оплату и нажмите «Проверить» снова.",
        show_alert=True,
    )


# ---------------------------------------------------------------------------
# Telegram Stars payment handlers (prefix "plat:<platform_tariff_id>")
# ---------------------------------------------------------------------------


@router.pre_checkout_query(F.invoice_payload.startswith(f"{PLATFORM_INVOICE_PAYLOAD_PREFIX}:"))
async def process_platform_pre_checkout_query(
    pre_checkout_query: PreCheckoutQuery,
    session: AsyncSession,
) -> None:
    tariff_id = _parse_platform_invoice_payload(pre_checkout_query.invoice_payload)
    if tariff_id is None:
        await pre_checkout_query.answer(
            ok=False,
            error_message="Некорректные данные платежа. Попробуйте выбрать тариф заново.",
        )
        return

    tariff = await db.get_platform_tariff_by_id(session, tariff_id)
    if tariff is None or not tariff.is_active:
        await pre_checkout_query.answer(
            ok=False,
            error_message="Этот тариф платформы больше не доступен. Выберите другой тариф.",
        )
        return

    if (
        pre_checkout_query.currency != "XTR"
        or tariff.price_stars is None
        or pre_checkout_query.total_amount != tariff.price_stars
    ):
        await pre_checkout_query.answer(
            ok=False,
            error_message="Стоимость тарифа изменилась. Запросите новый счёт.",
        )
        return

    await pre_checkout_query.answer(ok=True)


@router.message(
    F.successful_payment,
    F.successful_payment.invoice_payload.startswith(f"{PLATFORM_INVOICE_PAYLOAD_PREFIX}:"),
)
async def process_platform_successful_payment(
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
            "Ignoring duplicate platform successful_payment webhook "
            "(charge_id=%s, payment_id=%s, user=%s)",
            charge_id,
            existing_payment.id,
            message.from_user.id,
        )
        return

    tariff_id = _parse_platform_invoice_payload(payment.invoice_payload)
    if tariff_id is None:
        logger.error(
            "Received platform successful_payment with invalid payload=%r from user=%s (charge=%s)",
            payment.invoice_payload,
            message.from_user.id,
            charge_id,
        )
        await message.answer(
            "✅ Оплата получена, но возникла ошибка при определении тарифа платформы. "
            "Свяжитесь с поддержкой и укажите ID платежа: "
            f"<code>{escape_html(charge_id)}</code>."
        )
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    tariff = await db.get_platform_tariff_by_id(session, tariff_id)
    if tariff is None:
        logger.error(
            "PlatformTariff #%s missing after Stars payment %s",
            tariff_id,
            charge_id,
        )
        await message.answer(
            "✅ Оплата получена, но тариф платформы не найден в системе. "
            "Свяжитесь с поддержкой и передайте ID платежа: "
            f"<code>{escape_html(charge_id)}</code>."
        )
        return

    db_payment = await db.create_payment(
        session,
        user_id=user.id,
        payment_scope=PaymentScope.PLATFORM.value,
        platform_tariff_id=tariff.id,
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
    platform_sub = fulfillment.platform_subscription or await db.get_platform_subscription(
        session,
        user.id,
    )

    if platform_sub is not None:
        text = format_platform_access_granted_text(
            platform_sub,
            tariff_name=tariff.name,
            amount_label=f"{payment.total_amount} ⭐",
        )
    else:
        text = "✅ <b>Оплата прошла!</b> Вам открыт доступ к функциям владельца каналов."

    await message.answer(
        text,
        reply_markup=platform_access_granted_kb(),
    )
