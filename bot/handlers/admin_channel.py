from __future__ import annotations

import logging
import re

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    ChatMemberAdministrator,
    ChatMemberOwner,
    ChatMemberUpdated,
    Message,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    ReplyKeyboardRemove,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import Settings
from bot.database import requests as db
from bot.database.models import Channel, SubscriptionStatus, Tariff, User
from bot.handlers.platform_billing import build_platform_paywall_view
from bot.keyboards import (
    CONNECT_CHANNEL_CANCEL_TEXT,
    GrantAccessActionCB,
    GrantAccessDaysCB,
    GrantAccessTariffCB,
    MenuCB,
    OwnerChannelCB,
    OwnerSubscribersCB,
    OwnerTariffCB,
    RevokeSubCB,
    TariffDurationCB,
    cancel_fsm_kb,
    channel_card_kb,
    channel_connected_kb,
    channel_stats_kb,
    channel_subscribers_kb,
    channel_yookassa_kb,
    grant_access_options_kb,
    invite_link_kb,
    main_menu_kb,
    my_channels_kb,
    revoke_subscription_confirm_kb,
    select_channel_reply_kb,
    tariff_card_kb,
    tariff_delete_confirm_kb,
    tariff_duration_kb,
)
from bot.services import SBPProviderError, YooKassaClient, kick_user_from_channel
from bot.states import (
    ChannelYooKassaStates,
    ConnectChannelStates,
    CreateTariffStates,
    EditChannelStates,
    EditTariffStates,
    GrantAccessStates,
)
from bot.utils import (
    CryptoError,
    build_channel_deeplink,
    decrypt_secret,
    encrypt_secret,
    escape_html,
    format_datetime,
    format_duration,
    format_tariff_prices,
    mask_secret,
    parse_duration_input,
    safe_answer_callback,
    safe_edit_text,
    utcnow,
)

logger = logging.getLogger(__name__)

router = Router(name="admin_channel")

MAX_TARIFF_NAME_LENGTH = 64
MIN_STARS_PRICE = 1
MAX_STARS_PRICE = 100_000
MIN_RUB_PRICE = 1
MAX_RUB_PRICE = 1_000_000
MAX_DESCRIPTION_LENGTH = 500
SUBSCRIBERS_PAGE_SIZE = 10
MAX_GRANT_DAYS = 3650
_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$")
_YOOKASSA_SHOP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_DURATION_INPUT_HINT = (
    "Выберите быстрый вариант кнопкой ниже или отправьте срок текстом в формате:\n"
    "<code>00м 00д 00м</code> — например, <code>1 10 10</code> (1 месяц, 10 дней, 10 минут), "
    "<code>0 0 15</code> (15 минут) или <code>0</code> (навсегда)."
)
_DURATION_INVALID_HINT = (
    "❌ Некорректный формат срока.\n\n"
    "Введите 3 неотрицательных числа (<b>месяцы дни минуты</b>) или <code>0</code> (навсегда).\n"
    "Примеры: <code>1 10 10</code>, <code>0 0 15</code>, <code>1м 10д 10м</code>, <code>0</code>.\n"
    "Или выберите готовый вариант кнопкой ниже:"
)


def _parse_optional_price(
    raw_text: str,
    *,
    min_price: int,
    max_price: int,
) -> int | None:
    """Parse a positive integer price, or ``0`` when the user enters ``0`` or ``-``."""
    cleaned = raw_text.strip()
    if cleaned in {"0", "-"}:
        return 0
    try:
        value = int(cleaned)
    except ValueError:
        return None
    if min_price <= value <= max_price:
        return value
    return None


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _get_root_admin_ids(settings: Settings | None) -> list[int]:
    return list(settings.ADMIN_IDS) if settings is not None else []


def _is_super_admin(telegram_id: int | None, settings: Settings | None) -> bool:
    """Return True only for root super-admins listed in settings.ADMIN_IDS."""
    if telegram_id is None or settings is None:
        return False
    return telegram_id in settings.ADMIN_IDS


def _is_sbp_enabled(settings: Settings | None) -> bool:
    return bool(
        settings is not None and (settings.has_platform_yookassa or settings.SBP_ENABLED)
    )


async def _build_main_menu_text(
    session: AsyncSession,
    user: User,
    *,
    is_admin: bool,
) -> str:
    safe_name = escape_html(user.full_name)
    access_line: str | None = None

    if is_admin:
        access_line = "💼 Доступ владельца активен: <b>Бессрочно</b>"
    else:
        platform_sub = await db.get_platform_subscription(session, user.id)
        now = utcnow()
        if (
            platform_sub is not None
            and platform_sub.status == SubscriptionStatus.ACTIVE.value
            and (platform_sub.expires_at is None or platform_sub.expires_at > now)
        ):
            if platform_sub.expires_at is None:
                access_line = "💼 Доступ владельца активен: <b>Бессрочно</b>"
            else:
                access_line = (
                    "💼 Доступ владельца активен до "
                    f"<b>{platform_sub.expires_at.strftime('%d.%m.%Y')}</b>"
                )

    lines = [
        f"👋 Привет, <b>{safe_name}</b>!\n",
        "Это SaaS-платформа для монетизации закрытых Telegram-каналов и чатов "
        "с оплатой через <b>СБП (₽)</b> и <b>Telegram Stars (⭐)</b>.",
    ]
    if access_line is not None:
        lines.append(f"\n{access_line}")
    lines.append("\nВыберите действие:")
    return "\n".join(lines)


async def _require_platform_access(
    event: CallbackQuery | Message,
    session: AsyncSession,
    user: User,
    settings: Settings | None,
    *,
    state: FSMContext | None = None,
) -> bool:
    """Verify active platform SaaS access for channel-owner actions; show paywall otherwise."""
    if await db.has_platform_access(session, user.telegram_id, _get_root_admin_ids(settings)):
        return True

    if state is not None:
        await state.clear()

    text, markup = await build_platform_paywall_view(
        session,
        user.id,
        sbp_enabled=_is_sbp_enabled(settings),
    )
    if isinstance(event, CallbackQuery):
        if isinstance(event.message, Message):
            await safe_edit_text(event.message, text, reply_markup=markup)
        await safe_answer_callback(event)
    else:
        await event.answer(text, reply_markup=markup, disable_web_page_preview=True)
    return False


async def _get_cached_bot_username(bot: Bot, bot_username: str | None = None) -> str:
    """Return cached bot username via BotRuntime, falling back to bot.me()."""
    if bot_username:
        return bot_username
    from bot.runtime import get_runtime

    try:
        return await get_runtime().get_bot_username()
    except Exception:
        bot_info = await bot.me()
        return bot_info.username or ""


async def _render_channel_card(
    session: AsyncSession,
    bot: Bot,
    channel: Channel,
    *,
    bot_username: str | None = None,
    allow_stars: bool = True,
) -> tuple[str, list]:
    tariffs = await db.get_channel_tariffs(session, channel.id, active_only=False)
    active_subscribers = await db.count_active_subscribers(session, channel.id)
    resolved_username = await _get_cached_bot_username(bot, bot_username)
    deeplink = build_channel_deeplink(resolved_username, channel.id)

    status_text = "🟢 Активен" if channel.is_active else "⏸ Приостановлен"
    public_text = "Да (виден в каталоге)" if channel.is_public else "Нет (только по ссылке)"
    yookassa_text = (
        f"✅ Подключена (<code>{escape_html(channel.yookassa_shop_id or '')}</code>)"
        if channel.has_yookassa
        else "<i>Не подключена</i>"
    )
    description_text = (
        escape_html(channel.description) if channel.description else "<i>Не указано</i>"
    )

    if tariffs:
        tariff_lines = []
        for tariff in tariffs:
            state_badge = "✅" if tariff.is_active else "⏸"
            duration = format_duration(tariff.effective_duration_minutes)
            prices = format_tariff_prices(
                tariff.price_stars,
                tariff.price_rub,
                include_stars=allow_stars,
            )
            tariff_lines.append(
                f"  {state_badge} <b>{escape_html(tariff.name)}</b> — "
                f"{prices} ({duration})"
            )
        tariffs_block = "\n".join(tariff_lines)
    else:
        tariffs_block = "  <i>Тарифы ещё не добавлены</i>"

    text = (
        f"📢 <b>{escape_html(channel.title)}</b>\n"
        f"Статус: {status_text}\n"
        f"👁 В каталоге: <b>{public_text}</b>\n"
        f"💳 ЮKassa (СБП): {yookassa_text}\n"
        f"👥 Активных подписчиков: <b>{active_subscribers}</b>\n\n"
        f"📝 <b>Описание:</b>\n{description_text}\n\n"
        f"💳 <b>Тарифы</b> <i>(нажмите на тариф для управления)</i>:\n"
        f"{tariffs_block}\n\n"
        f"🔗 <b>Ссылка для подписчиков:</b>\n"
        f"<code>{escape_html(deeplink)}</code>"
    )
    return text, tariffs


async def _show_channel_card_message(
    message: Message,
    session: AsyncSession,
    bot: Bot,
    channel: Channel,
    *,
    edit: bool = True,
    prefix_notice: str | None = None,
    allow_stars: bool = True,
) -> None:
    text, tariffs = await _render_channel_card(
        session,
        bot,
        channel,
        allow_stars=allow_stars,
    )
    if prefix_notice:
        text = f"{prefix_notice}\n\n{text}"
    markup = channel_card_kb(channel, tariffs, allow_stars=allow_stars)
    if edit:
        await safe_edit_text(message, text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


def _format_user_label(user: User) -> str:
    safe_name = escape_html(user.full_name)
    if user.username:
        return f"@{escape_html(user.username)} ({safe_name})"
    return f"{safe_name} (<code>{user.telegram_id}</code>)"


async def _render_tariff_card(
    session: AsyncSession,
    channel: Channel,
    tariff: Tariff,
    *,
    allow_stars: bool = True,
) -> tuple[str, bool]:
    sub_count = await db.count_tariff_subscriptions(session, tariff.id)
    pay_count = await db.count_tariff_payments(session, tariff.id)
    can_delete = sub_count == 0 and pay_count == 0

    status_text = (
        "✅ Активен (виден подписчикам)"
        if tariff.is_active
        else "⏸ Скрыт от новых подписчиков"
    )
    duration = format_duration(tariff.effective_duration_minutes)
    stars_val = tariff.price_stars or 0
    rub_val = tariff.price_rub or 0
    stars_label = f"{stars_val} ⭐" if stars_val > 0 else "<i>отключено</i>"
    rub_label = f"{rub_val} ₽" if rub_val > 0 else "<i>отключено</i>"
    lines = [
        f"💳 <b>Тариф «{escape_html(tariff.name)}»</b>",
        f"📢 Канал: <b>{escape_html(channel.title)}</b>\n",
    ]
    if allow_stars:
        lines.append(f"⭐ Цена (Telegram Stars): <b>{stars_label}</b>")
    lines.extend(
        [
            f"📱 Цена (СБП RUB): <b>{rub_label}</b>",
            f"📅 Срок доступа: <b>{duration}</b>",
            f"📌 Статус: {status_text}",
            f"👥 Записей о подписках: <b>{sub_count}</b>",
        ]
    )
    if not can_delete:
        lines.append(
            "\nℹ️ <i>По этому тарифу уже есть записи в подписках/оплатах, поэтому "
            "удалить его нельзя — вы можете только скрыть его от новых покупателей.</i>"
        )
    return "\n".join(lines), can_delete


async def _show_tariff_card_message(
    message: Message,
    session: AsyncSession,
    channel: Channel,
    tariff: Tariff,
    *,
    edit: bool = True,
    prefix_notice: str | None = None,
    allow_stars: bool = True,
) -> None:
    text, can_delete = await _render_tariff_card(
        session,
        channel,
        tariff,
        allow_stars=allow_stars,
    )
    if prefix_notice:
        text = f"{prefix_notice}\n\n{text}"
    markup = tariff_card_kb(
        channel.id,
        tariff,
        can_delete=can_delete,
        allow_stars=allow_stars,
    )
    if edit:
        await safe_edit_text(message, text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


def _extract_chat_target(message: Message) -> tuple[int | str | None, str | None]:
    """Extract target chat ID or @username from forwarded message or text.

    Returns ``(target, error_hint)``.
    """
    origin = message.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return origin.chat.id, None
    if isinstance(origin, MessageOriginChat):
        return origin.sender_chat.id, None
    if isinstance(origin, (MessageOriginUser, MessageOriginHiddenUser)):
        return None, (
            "⚠️ Это сообщение переслано от обычного пользователя, поэтому Telegram "
            "скрывает ID канала/чата.\n\n"
            "• Для <b>канала</b> перешлите любой пост прямо из канала.\n"
            "• Для <b>закрытого чата (группы)</b> отправьте его числовой ID "
            "(например, <code>-1001234567890</code>)."
        )

    # Legacy Bot API field fallback
    legacy_chat = getattr(message, "forward_from_chat", None)
    if legacy_chat is not None:
        return legacy_chat.id, None

    if message.text:
        raw = message.text.strip()
        if raw.startswith("@") and len(raw) >= 5 and " " not in raw:
            return raw, None
        try:
            chat_id = int(raw)
        except ValueError:
            chat_id = None
        if chat_id is not None and chat_id < 0:
            return chat_id, None

    return None, (
        "⚠️ Не удалось определить канал или чат.\n\n"
        "Нажмите кнопку <b>«📢 Выбрать канал»</b> или <b>«👥 Выбрать группу / чат»</b> "
        "ниже, либо отправьте числовой ID (например, <code>-1001234567890</code>) или <code>@username</code>."
    )


# ---------------------------------------------------------------------------
# Main menu & navigation
# ---------------------------------------------------------------------------


@router.message(CommandStart())
async def cmd_start(
    message: Message,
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
    root_admin_ids = _get_root_admin_ids(settings)
    is_admin = await db.is_user_admin(session, user.telegram_id, root_admin_ids)
    menu_text = await _build_main_menu_text(session, user, is_admin=is_admin)
    webapp_url = settings.webapp_url if settings is not None else None
    await message.answer(
        menu_text,
        reply_markup=main_menu_kb(is_admin=is_admin, webapp_url=webapp_url),
    )


@router.callback_query(MenuCB.filter(F.action == "main"))
async def cb_main_menu(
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
    root_admin_ids = _get_root_admin_ids(settings)
    is_admin = await db.is_user_admin(session, user.telegram_id, root_admin_ids)
    menu_text = await _build_main_menu_text(session, user, is_admin=is_admin)
    webapp_url = settings.webapp_url if settings is not None else None
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            menu_text,
            reply_markup=main_menu_kb(is_admin=is_admin, webapp_url=webapp_url),
        )
    await safe_answer_callback(callback)


@router.callback_query(StateFilter("*"), MenuCB.filter(F.action == "cancel"))
async def cb_cancel_fsm(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    data = await state.get_data()
    channel_id = data.get("channel_id")
    tariff_id = data.get("tariff_id")
    await state.clear()

    if isinstance(callback.message, Message):
        user = await db.upsert_user(
            session,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            full_name=callback.from_user.full_name,
        )
        root_admin_ids = _get_root_admin_ids(settings)
        if isinstance(channel_id, int) and await db.has_platform_access(
            session,
            user.telegram_id,
            root_admin_ids,
        ):
            allow_stars = _is_super_admin(user.telegram_id, settings)
            channel = await db.get_owner_channel(session, channel_id, user.id)
            if channel is not None:
                if isinstance(tariff_id, int):
                    tariff = await db.get_tariff_by_id(
                        session,
                        tariff_id,
                        channel_id=channel.id,
                    )
                    if tariff is not None:
                        await _show_tariff_card_message(
                            callback.message,
                            session,
                            channel,
                            tariff,
                            edit=True,
                            allow_stars=allow_stars,
                        )
                        await safe_answer_callback(callback, "Действие отменено.")
                        return

                await _show_channel_card_message(
                    callback.message,
                    session,
                    bot,
                    channel,
                    edit=True,
                    allow_stars=allow_stars,
                )
                await safe_answer_callback(callback, "Действие отменено.")
                return

        is_admin = await db.is_user_admin(session, user.telegram_id, root_admin_ids)
        menu_text = await _build_main_menu_text(session, user, is_admin=is_admin)
        webapp_url = settings.webapp_url if settings is not None else None
        await safe_edit_text(
            callback.message,
            menu_text,
            reply_markup=main_menu_kb(is_admin=is_admin, webapp_url=webapp_url),
        )
    await safe_answer_callback(callback, "Действие отменено.")


# ---------------------------------------------------------------------------
# Scenario A.2: Connect channel (native picker, text ID/@username & auto-connect)
# ---------------------------------------------------------------------------


async def _connect_channel_by_target(
    message: Message,
    *,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    user: User,
    target: int | str,
    bot_username: str | None = None,
    allow_stars: bool = True,
) -> None:
    """Validate bot/user admin permissions for ``target`` and register/update the channel."""
    if message.from_user is None:
        return

    try:
        chat = await bot.get_chat(target)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.warning("get_chat failed for target=%s: %s", target, exc)
        await message.answer(
            "❌ Не удалось получить доступ к каналу/чату.\n"
            "Убедитесь, что бот добавлен в него как администратор, и попробуйте снова.",
            reply_markup=select_channel_reply_kb(),
        )
        return
    except TelegramAPIError as exc:
        logger.error("Unexpected Telegram API error during get_chat(%s): %s", target, exc)
        await message.answer(
            "❌ Временная ошибка Telegram API. Попробуйте ещё раз чуть позже.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP, ChatType.GROUP):
        await message.answer(
            "❌ Можно подключать только каналы, группы и супергруппы.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    # Verify bot is administrator with required rights
    try:
        bot_member = await bot.get_chat_member(chat_id=chat.id, user_id=bot.id)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.warning("get_chat_member(bot) failed for chat=%s: %s", chat.id, exc)
        await message.answer(
            "❌ Бот не состоит в этом канале/чате или не имеет прав администратора.\n"
            "Добавьте бота в администраторы и выберите канал снова.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    if not isinstance(bot_member, ChatMemberAdministrator):
        await message.answer(
            "❌ Бот не является администратором в этом канале/чате.\n"
            "Назначьте бота администратором с правами приглашения и удаления "
            "пользователей, затем выберите канал снова.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    missing_rights: list[str] = []
    if not bot_member.can_invite_users:
        missing_rights.append("• Приглашение пользователей (<code>can_invite_users</code>)")
    if not bot_member.can_restrict_members:
        missing_rights.append(
            "• Блокировка / удаление пользователей (<code>can_restrict_members</code>)"
        )

    if missing_rights:
        rights_text = "\n".join(missing_rights)
        await message.answer(
            "❌ У бота недостаточно прав в канале "
            f"<b>{escape_html(chat.title or str(chat.id))}</b>.\n\n"
            "Выдайте недостающие права администратора:\n"
            f"{rights_text}\n\n"
            "После выдачи прав выберите канал снова кнопкой ниже.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    # Verify that the requesting user is an owner/admin of the channel
    try:
        user_member = await bot.get_chat_member(
            chat_id=chat.id,
            user_id=message.from_user.id,
        )
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.warning(
            "get_chat_member(user=%s) failed for chat=%s: %s",
            message.from_user.id,
            chat.id,
            exc,
        )
        await message.answer(
            "❌ Не удалось проверить ваши права в этом канале/чате.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    if not isinstance(user_member, (ChatMemberOwner, ChatMemberAdministrator)):
        await message.answer(
            "❌ Подключить канал может только его владелец или администратор.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    chat_title = chat.title or f"Канал {chat.id}"
    existing = await db.get_channel_by_tg_id(session, chat.id)

    if existing is not None:
        if existing.owner_id != user.id:
            await message.answer(
                "❌ Этот канал/чат уже подключён другим владельцем.",
                reply_markup=select_channel_reply_kb(),
            )
            return

        updated = await db.update_channel(
            session,
            existing,
            title=chat_title,
            is_active=True,
        )
        await state.clear()
        await message.answer(
            "ℹ️ Этот канал уже был подключён — данные и права успешно обновлены!",
            reply_markup=ReplyKeyboardRemove(),
        )
        text, tariffs = await _render_channel_card(
            session,
            bot,
            updated,
            bot_username=bot_username,
            allow_stars=allow_stars,
        )
        await message.answer(
            text,
            reply_markup=channel_card_kb(updated, tariffs, allow_stars=allow_stars),
            disable_web_page_preview=True,
        )
        return

    channel = await db.create_channel(
        session,
        owner_id=user.id,
        tg_channel_id=chat.id,
        title=chat_title,
        description=chat.description,
    )
    await state.clear()

    await message.answer(
        f"✅ Канал <b>{escape_html(channel.title)}</b> успешно подключён!",
        reply_markup=ReplyKeyboardRemove(),
    )
    await message.answer(
        "Теперь создайте первый тариф и при необходимости подключите ЮKassa (СБП) "
        "в карточке канала:",
        reply_markup=channel_connected_kb(channel.id),
    )


@router.callback_query(MenuCB.filter(F.action == "connect_channel"))
async def cb_start_connect_channel(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    bot_username: str | None = None,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return

    resolved_username = await _get_cached_bot_username(bot, bot_username)
    bot_mention = f"@{resolved_username}" if resolved_username else "этого бота"

    await state.set_state(ConnectChannelStates.waiting_for_channel)
    text = (
        "➕ <b>Подключение закрытого канала или чата</b>\n\n"
        f"1. Добавьте <b>{escape_html(bot_mention)}</b> в ваш канал/чат как администратора.\n"
        "2. Выдайте боту права:\n"
        "   • <b>Приглашение пользователей</b> (<code>can_invite_users</code>)\n"
        "   • <b>Удаление / блокировка пользователей</b> (<code>can_restrict_members</code>)\n"
        "3. Нажмите кнопку <b>«📢 Выбрать канал»</b> или <b>«👥 Выбрать группу / чат»</b> ниже "
        "(работает даже если в канале запрещена пересылка контента).\n\n"
        "💡 <i>Канал также подключится автоматически сразу после назначения бота администратором. "
        "В качестве запасного варианта можно отправить ID (<code>-1001234567890</code>) или <code>@username</code>.</i>"
    )
    if isinstance(callback.message, Message):
        await callback.message.answer(
            text,
            reply_markup=select_channel_reply_kb(),
        )
    await safe_answer_callback(callback)


@router.message(ConnectChannelStates.waiting_for_channel, F.chat_shared)
async def process_connect_channel_shared(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    bot_username: str | None = None,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.chat_shared is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    await _connect_channel_by_target(
        message,
        bot=bot,
        session=session,
        state=state,
        user=user,
        target=message.chat_shared.chat_id,
        bot_username=bot_username,
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )


@router.message(
    ConnectChannelStates.waiting_for_channel,
    F.text == CONNECT_CHANNEL_CANCEL_TEXT,
)
async def process_connect_channel_cancel(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    await state.clear()
    await message.answer(
        "Подключение канала отменено.",
        reply_markup=ReplyKeyboardRemove(),
    )
    if message.from_user is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    root_admin_ids = _get_root_admin_ids(settings)
    is_admin = await db.is_user_admin(session, user.telegram_id, root_admin_ids)
    menu_text = await _build_main_menu_text(session, user, is_admin=is_admin)
    webapp_url = settings.webapp_url if settings is not None else None
    await message.answer(
        menu_text,
        reply_markup=main_menu_kb(is_admin=is_admin, webapp_url=webapp_url),
    )


@router.message(ConnectChannelStates.waiting_for_channel)
async def process_connect_channel(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    bot_username: str | None = None,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    target, error_hint = _extract_chat_target(message)
    if target is None:
        await message.answer(
            error_hint
            or "⚠️ Выберите канал кнопкой ниже или отправьте ID (-100...) / @username.",
            reply_markup=select_channel_reply_kb(),
        )
        return

    await _connect_channel_by_target(
        message,
        bot=bot,
        session=session,
        state=state,
        user=user,
        target=target,
        bot_username=bot_username,
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )


@router.my_chat_member()
async def on_bot_my_chat_member(
    event: ChatMemberUpdated,
    bot: Bot,
    session: AsyncSession,
    bot_username: str | None = None,
    settings: Settings | None = None,
) -> None:
    """Auto-connect or reactivate a channel/chat when the bot is promoted with required rights."""
    if event.chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP, ChatType.GROUP):
        return

    new_member = event.new_chat_member
    if not isinstance(new_member, ChatMemberAdministrator):
        return
    if not (new_member.can_invite_users and new_member.can_restrict_members):
        return

    actor = event.from_user
    if actor is None or actor.is_bot:
        return

    root_admin_ids = _get_root_admin_ids(settings)
    if not await db.has_platform_access(session, actor.id, root_admin_ids):
        logger.info(
            "Skipping auto-connect for chat=%s: actor=%s has no active platform access",
            event.chat.id,
            actor.id,
        )
        return

    old_member = event.old_chat_member
    already_had_rights = (
        isinstance(old_member, ChatMemberAdministrator)
        and bool(old_member.can_invite_users)
        and bool(old_member.can_restrict_members)
    )

    user = await db.upsert_user(
        session,
        telegram_id=actor.id,
        username=actor.username,
        full_name=actor.full_name,
    )
    chat_title = event.chat.title or f"Канал {event.chat.id}"
    existing = await db.get_channel_by_tg_id(session, event.chat.id)

    if existing is not None:
        if existing.owner_id != user.id:
            logger.warning(
                "Skipping auto-connect for chat=%s: already owned by user_id=%s (actor user_id=%s)",
                event.chat.id,
                existing.owner_id,
                user.id,
            )
            return
        if already_had_rights and existing.is_active and existing.title == chat_title:
            return

        channel = await db.update_channel(
            session,
            existing,
            title=chat_title,
            is_active=True,
        )
        prefix_notice = (
            "✅ <b>Канал автоматически активирован!</b>\n"
            "Права администратора бота подтверждены."
        )
    else:
        chat_description: str | None = None
        try:
            full_chat = await bot.get_chat(event.chat.id)
            chat_description = full_chat.description
            if full_chat.title:
                chat_title = full_chat.title
        except TelegramAPIError:
            pass

        channel = await db.create_channel(
            session,
            owner_id=user.id,
            tg_channel_id=event.chat.id,
            title=chat_title,
            description=chat_description,
        )
        prefix_notice = (
            "✅ <b>Канал автоматически подключён!</b>\n"
            "Бот получил права администратора — добавьте тарифы и при желании "
            "подключите ЮKassa (СБП)."
        )

    allow_stars = _is_super_admin(actor.id, settings)
    text, tariffs = await _render_channel_card(
        session,
        bot,
        channel,
        bot_username=bot_username,
        allow_stars=allow_stars,
    )
    try:
        await bot.send_message(
            chat_id=actor.id,
            text=f"{prefix_notice}\n\n{text}",
            reply_markup=channel_card_kb(channel, tariffs, allow_stars=allow_stars),
            disable_web_page_preview=True,
        )
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.warning(
            "Auto-connected channel=%s for actor=%s, but failed to send DM card: %s",
            channel.id,
            actor.id,
            exc,
        )


# ---------------------------------------------------------------------------
# Scenario A.3: My channels, Channel card, Stats, Description, Tariffs
# ---------------------------------------------------------------------------


@router.callback_query(MenuCB.filter(F.action == "my_channels"))
async def cb_my_channels(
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
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channels = await db.get_owner_channels(session, user.id)

    if channels:
        text = (
            "📢 <b>Мои каналы</b>\n\n"
            f"Подключено каналов: <b>{len(channels)}</b>\n"
            "Выберите канал для управления тарифами и просмотра статистики:"
        )
    else:
        text = (
            "📢 <b>Мои каналы</b>\n\n"
            "У вас пока нет подключённых каналов.\n"
            "Нажмите «➕ Подключить канал», чтобы добавить свой первый закрытый канал или чат."
        )

    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=my_channels_kb(channels),
        )
    await safe_answer_callback(callback)


@router.callback_query(OwnerChannelCB.filter(F.action == "view"))
async def cb_view_channel(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    bot: Bot,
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
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден или нет доступа.", show_alert=True)
        return

    if isinstance(callback.message, Message):
        await _show_channel_card_message(
            callback.message,
            session,
            bot,
            channel,
            edit=True,
            allow_stars=_is_super_admin(user.telegram_id, settings),
        )
    await safe_answer_callback(callback)


@router.callback_query(OwnerChannelCB.filter(F.action == "toggle_public"))
async def cb_toggle_channel_public(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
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
    if not await _require_platform_access(callback, session, user, settings):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    updated = await db.update_channel(session, channel, is_public=not channel.is_public)
    notice = (
        "Канал добавлен в общий каталог."
        if updated.is_public
        else "Канал скрыт из каталога (доступен только по прямой ссылке)."
    )

    if isinstance(callback.message, Message):
        await _show_channel_card_message(
            callback.message,
            session,
            bot,
            updated,
            edit=True,
            allow_stars=_is_super_admin(user.telegram_id, settings),
        )
    await safe_answer_callback(callback, notice)


@router.callback_query(OwnerChannelCB.filter(F.action == "toggle_active"))
async def cb_toggle_channel_active(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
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
    if not await _require_platform_access(callback, session, user, settings):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    updated = await db.update_channel(session, channel, is_active=not channel.is_active)
    status_notice = "Продажи возобновлены." if updated.is_active else "Продажи приостановлены."

    if isinstance(callback.message, Message):
        await _show_channel_card_message(
            callback.message,
            session,
            bot,
            updated,
            edit=True,
            allow_stars=_is_super_admin(user.telegram_id, settings),
        )
    await safe_answer_callback(callback, status_notice)


@router.callback_query(OwnerTariffCB.filter(F.action == "toggle"))
async def cb_toggle_tariff(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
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
    if not await _require_platform_access(callback, session, user, settings):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    updated = await db.toggle_tariff_active(session, tariff)
    notice = f"Тариф «{updated.name}» {'включён' if updated.is_active else 'скрыт'}."

    if isinstance(callback.message, Message):
        await _show_channel_card_message(
            callback.message,
            session,
            bot,
            channel,
            edit=True,
            allow_stars=_is_super_admin(user.telegram_id, settings),
        )
    await safe_answer_callback(callback, notice)


@router.callback_query(OwnerChannelCB.filter(F.action == "stats"))
async def cb_channel_stats(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    allow_stars = _is_super_admin(user.telegram_id, settings)
    stats = await db.get_channel_stats(session, channel.id)

    if stats.tariffs:
        tariff_lines = []
        for item in stats.tariffs:
            badge = "✅" if item.is_active else "⏸"
            prices = format_tariff_prices(
                item.price_stars,
                item.price_rub,
                include_stars=allow_stars,
            )
            tariff_lines.append(
                f"  {badge} <b>{escape_html(item.name)}</b> "
                f"({prices} / {format_duration(item.duration_minutes)}): "
                f"активных <b>{item.active_subscribers}</b>, всего <b>{item.total_subscriptions}</b>"
            )
        tariffs_section = "\n".join(tariff_lines)
    else:
        tariffs_section = "  <i>Тарифы ещё не созданы</i>"

    show_stars_revenue = allow_stars or stats.total_revenue_stars > 0
    if show_stars_revenue:
        revenue_all = f"<b>{stats.total_revenue_stars} ⭐</b> · <b>{stats.total_revenue_rub} ₽</b>"
        revenue_30d = f"<b>{stats.revenue_30d_stars} ⭐</b> · <b>{stats.revenue_30d_rub} ₽</b>"
    else:
        revenue_all = f"<b>{stats.total_revenue_rub} ₽</b>"
        revenue_30d = f"<b>{stats.revenue_30d_rub} ₽</b>"

    text = (
        f"📊 <b>Статистика канала «{escape_html(channel.title)}»</b>\n\n"
        f"💰 <b>Выручка:</b>\n"
        f"  • За всё время: {revenue_all}\n"
        f"  • За последние 30 дней: {revenue_30d}\n\n"
        f"👥 Активных подписчиков: <b>{stats.active_subscribers}</b>\n"
        f"♾ Из них бессрочных: <b>{stats.lifetime_subscribers}</b>\n"
        f"⏳ Истекают в ближайшие 3 дня: <b>{stats.expiring_soon_subscribers}</b>\n"
        f"🚫 Истёкших подписок: <b>{stats.expired_subscriptions}</b>\n"
        f"📈 Всего записей о подписках: <b>{stats.total_subscriptions}</b>\n\n"
        f"💳 <b>По тарифам:</b>\n{tariffs_section}"
    )

    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=channel_stats_kb(channel.id),
        )
    await safe_answer_callback(callback)


# ---------------------------------------------------------------------------
# Edit channel description (FSM)
# ---------------------------------------------------------------------------


@router.callback_query(OwnerChannelCB.filter(F.action == "edit_desc"))
async def cb_start_edit_description(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    await state.set_state(EditChannelStates.waiting_for_description)
    await state.update_data(channel_id=channel.id)

    text = (
        f"✏️ <b>Описание канала «{escape_html(channel.title)}»</b>\n\n"
        "Отправьте новое описание, которое увидят подписчики перед оплатой "
        f"(до {MAX_DESCRIPTION_LENGTH} символов).\n"
        "Отправьте <code>-</code>, чтобы очистить описание."
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(EditChannelStates.waiting_for_description, F.text)
async def process_edit_description(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    raw_text = message.text.strip()
    if len(raw_text) > MAX_DESCRIPTION_LENGTH:
        await message.answer(
            f"❌ Описание слишком длинное (максимум {MAX_DESCRIPTION_LENGTH} символов). "
            "Сократите текст и отправьте снова.",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    channel = (
        await db.get_owner_channel(session, channel_id, user.id)
        if isinstance(channel_id, int)
        else None
    )
    await state.clear()

    if channel is None:
        await message.answer("❌ Канал не найден.", reply_markup=main_menu_kb())
        return

    new_description = None if raw_text == "-" else raw_text
    updated = await db.update_channel(
        session,
        channel,
        description=new_description,
        set_description=True,
    )
    await _show_channel_card_message(
        message,
        session,
        bot,
        updated,
        edit=False,
        prefix_notice="✅ Описание канала обновлено.",
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )


@router.message(EditChannelStates.waiting_for_description)
async def process_edit_description_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Пожалуйста, отправьте текстовое описание или <code>-</code> для очистки.",
        reply_markup=cancel_fsm_kb(),
    )


# ---------------------------------------------------------------------------
# Create tariff (FSM): Name -> [Price in Stars (super-admin)] -> Price RUB -> Duration
# ---------------------------------------------------------------------------


@router.callback_query(OwnerChannelCB.filter(F.action == "add_tariff"))
async def cb_start_add_tariff(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    await state.set_state(CreateTariffStates.waiting_for_name)
    await state.update_data(channel_id=channel.id)

    total_steps = 4 if _is_super_admin(user.telegram_id, settings) else 3
    text = (
        f"➕ <b>Новый тариф для «{escape_html(channel.title)}»</b>\n\n"
        f"Шаг 1 из {total_steps}. Введите <b>название тарифа</b>\n"
        "<i>Например: «1 месяц», «Квартал VIP», «Доступ навсегда»</i>"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(CreateTariffStates.waiting_for_name, F.text)
async def process_tariff_name(
    message: Message,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.text is None:
        return

    name = message.text.strip()
    if not name or len(name) > MAX_TARIFF_NAME_LENGTH:
        await message.answer(
            f"❌ Название тарифа должно содержать от 1 до {MAX_TARIFF_NAME_LENGTH} символов. "
            "Попробуйте снова.",
            reply_markup=cancel_fsm_kb(),
        )
        return

    allow_stars = _is_super_admin(
        message.from_user.id if message.from_user is not None else None,
        settings,
    )
    if allow_stars:
        await state.update_data(tariff_name=name)
        await state.set_state(CreateTariffStates.waiting_for_price)
        await message.answer(
            f"Тариф: <b>{escape_html(name)}</b>\n\n"
            "Шаг 2 из 4. Введите <b>стоимость в Telegram Stars (⭐)</b> — целое число "
            f"от {MIN_STARS_PRICE} до {MAX_STARS_PRICE}.\n"
            "<i>Отправьте <code>0</code> или <code>-</code>, если хотите отключить оплату Stars для этого тарифа:</i>",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.update_data(tariff_name=name, price_stars=None)
    await state.set_state(CreateTariffStates.waiting_for_price_rub)
    await message.answer(
        f"Тариф: <b>{escape_html(name)}</b>\n\n"
        "Шаг 2 из 3. Введите <b>стоимость в рублях (₽) для СБП</b> — целое число "
        f"от {MIN_RUB_PRICE} до {MAX_RUB_PRICE}:",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(CreateTariffStates.waiting_for_name)
async def process_tariff_name_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Введите текстовое название тарифа.",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(CreateTariffStates.waiting_for_price, F.text)
async def process_tariff_price(
    message: Message,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.text is None:
        return

    allow_stars = _is_super_admin(
        message.from_user.id if message.from_user is not None else None,
        settings,
    )
    if not allow_stars:
        data = await state.get_data()
        tariff_name = str(data.get("tariff_name", ""))
        await state.update_data(price_stars=None)
        await state.set_state(CreateTariffStates.waiting_for_price_rub)
        await message.answer(
            f"Тариф: <b>{escape_html(tariff_name)}</b>\n\n"
            "Шаг 2 из 3. Введите <b>стоимость в рублях (₽) для СБП</b> — целое число "
            f"от {MIN_RUB_PRICE} до {MAX_RUB_PRICE}:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    price_stars = _parse_optional_price(
        message.text,
        min_price=MIN_STARS_PRICE,
        max_price=MAX_STARS_PRICE,
    )
    if price_stars is None:
        await message.answer(
            "❌ Цена должна быть целым числом от "
            f"<b>{MIN_STARS_PRICE}</b> до <b>{MAX_STARS_PRICE}</b> Telegram Stars "
            "(или <code>0</code> / <code>-</code> для отключения).\n"
            "Введите корректное значение:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    tariff_name = str(data.get("tariff_name", ""))
    await state.update_data(price_stars=price_stars)
    await state.set_state(CreateTariffStates.waiting_for_price_rub)

    stars_text = f"{price_stars} ⭐" if price_stars > 0 else "отключено"
    rub_hint = (
        "<i>Так как оплата Stars отключена, цена в рублях должна быть больше 0.</i>"
        if price_stars == 0
        else "<i>Отправьте <code>0</code> или <code>-</code>, если хотите отключить оплату по СБП.</i>"
    )
    await message.answer(
        f"Тариф: <b>{escape_html(tariff_name)}</b>\n"
        f"Цена в Stars: <b>{stars_text}</b>\n\n"
        f"Шаг 3 из 4. Введите <b>стоимость в рублях (₽) для СБП</b> — целое число "
        f"от {MIN_RUB_PRICE} до {MAX_RUB_PRICE}.\n{rub_hint}",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(CreateTariffStates.waiting_for_price)
async def process_tariff_price_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Введите цену целым числом в Telegram Stars (например, <code>250</code>) "
        "или <code>0</code> / <code>-</code> для отключения.",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(CreateTariffStates.waiting_for_price_rub, F.text)
async def process_tariff_price_rub(
    message: Message,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.text is None:
        return

    allow_stars = _is_super_admin(
        message.from_user.id if message.from_user is not None else None,
        settings,
    )
    price_rub = _parse_optional_price(
        message.text,
        min_price=MIN_RUB_PRICE,
        max_price=MAX_RUB_PRICE,
    )

    if not allow_stars:
        if price_rub is None or price_rub <= 0:
            await message.answer(
                "❌ Цена в рублях должна быть целым числом от "
                f"<b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b> ₽.\n"
                "Введите корректное значение:",
                reply_markup=cancel_fsm_kb(),
            )
            return

        data = await state.get_data()
        tariff_name = str(data.get("tariff_name", ""))
        await state.update_data(price_stars=None, price_rub=price_rub)
        await state.set_state(CreateTariffStates.waiting_for_duration)

        prices_label = format_tariff_prices(None, price_rub, include_stars=False)
        await message.answer(
            f"Тариф: <b>{escape_html(tariff_name)}</b>\n"
            f"Стоимость: <b>{prices_label}</b>\n\n"
            f"Шаг 3 из 3. Укажите <b>срок действия доступа</b>.\n{_DURATION_INPUT_HINT}",
            reply_markup=tariff_duration_kb(),
        )
        return

    if price_rub is None:
        await message.answer(
            "❌ Цена в рублях должна быть целым числом от "
            f"<b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b> ₽ "
            "(или <code>0</code> / <code>-</code> для отключения).\n"
            "Введите корректное значение:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    tariff_name = str(data.get("tariff_name", ""))
    raw_stars = data.get("price_stars")
    price_stars = int(raw_stars) if isinstance(raw_stars, int) else 0

    if price_stars <= 0 and price_rub <= 0:
        await message.answer(
            "❌ Нельзя отключить оба способа оплаты. Хотя бы одна цена "
            "(в ⭐ Stars или в ₽ для СБП) должна быть больше 0.\n"
            f"Введите цену в рублях от <b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b>:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.update_data(price_rub=price_rub)
    await state.set_state(CreateTariffStates.waiting_for_duration)

    prices_label = format_tariff_prices(price_stars, price_rub)
    await message.answer(
        f"Тариф: <b>{escape_html(tariff_name)}</b>\n"
        f"Стоимость: <b>{prices_label}</b>\n\n"
        f"Шаг 4 из 4. Укажите <b>срок действия доступа</b>.\n{_DURATION_INPUT_HINT}",
        reply_markup=tariff_duration_kb(),
    )


@router.message(CreateTariffStates.waiting_for_price_rub)
async def process_tariff_price_rub_invalid(
    message: Message,
    settings: Settings | None = None,
) -> None:
    allow_stars = _is_super_admin(
        message.from_user.id if message.from_user is not None else None,
        settings,
    )
    if allow_stars:
        hint = (
            "⚠️ Введите цену в рублях целым числом (например, <code>290</code>) "
            "или <code>0</code> / <code>-</code> для отключения."
        )
    else:
        hint = "⚠️ Введите цену в рублях целым числом (например, <code>290</code>)."
    await message.answer(hint, reply_markup=cancel_fsm_kb())


async def _finalize_tariff_creation(
    *,
    target_message: Message | None,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    user: User,
    duration_minutes: int,
    edit: bool,
    allow_stars: bool = True,
) -> tuple[bool, str]:
    data = await state.get_data()
    channel_id = data.get("channel_id")
    tariff_name = data.get("tariff_name")
    raw_stars = data.get("price_stars")
    raw_rub = data.get("price_rub")
    await state.clear()

    effective_stars = (
        raw_stars
        if allow_stars and isinstance(raw_stars, int) and raw_stars > 0
        else None
    )
    effective_rub = (
        raw_rub
        if isinstance(raw_rub, int) and raw_rub > 0
        else None
    )

    if not (
        isinstance(channel_id, int)
        and isinstance(tariff_name, str)
        and (effective_stars is not None or effective_rub is not None)
    ):
        return False, "Сессия создания тарифа устарела. Начните заново."

    channel = await db.get_owner_channel(session, channel_id, user.id)
    if channel is None:
        return False, "Канал не найден."

    tariff = await db.create_tariff(
        session,
        channel_id=channel.id,
        name=tariff_name,
        price_stars=effective_stars,
        price_rub=effective_rub,
        duration_minutes=duration_minutes,
    )

    prices_label = format_tariff_prices(
        tariff.price_stars,
        tariff.price_rub,
        include_stars=allow_stars,
    )
    notice = (
        f"✅ Тариф <b>{escape_html(tariff.name)}</b> "
        f"({prices_label} / {format_duration(tariff.effective_duration_minutes)}) успешно добавлен!"
    )
    if target_message is not None:
        await _show_channel_card_message(
            target_message,
            session,
            bot,
            channel,
            edit=edit,
            prefix_notice=notice,
            allow_stars=allow_stars,
        )
    return True, "Тариф создан!"


@router.callback_query(
    CreateTariffStates.waiting_for_duration,
    TariffDurationCB.filter(),
)
async def process_tariff_duration(
    callback: CallbackQuery,
    callback_data: TariffDurationCB,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if callback_data.minutes < 0:
        await safe_answer_callback(callback, "Недопустимый срок действия.", show_alert=True)
        return

    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return

    ok, feedback = await _finalize_tariff_creation(
        target_message=callback.message if isinstance(callback.message, Message) else None,
        bot=bot,
        session=session,
        state=state,
        user=user,
        duration_minutes=callback_data.minutes,
        edit=True,
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )
    await safe_answer_callback(callback, feedback, show_alert=not ok)


@router.message(CreateTariffStates.waiting_for_duration, F.text)
async def process_tariff_duration_text(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    total_minutes = parse_duration_input(message.text)
    if total_minutes is None:
        await message.answer(
            _DURATION_INVALID_HINT,
            reply_markup=tariff_duration_kb(),
        )
        return

    ok, feedback = await _finalize_tariff_creation(
        target_message=message,
        bot=bot,
        session=session,
        state=state,
        user=user,
        duration_minutes=total_minutes,
        edit=False,
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )
    if not ok:
        await message.answer(f"❌ {escape_html(feedback)}", reply_markup=main_menu_kb())


@router.message(CreateTariffStates.waiting_for_duration)
async def process_tariff_duration_text_fallback(message: Message) -> None:
    await message.answer(
        _DURATION_INVALID_HINT,
        reply_markup=tariff_duration_kb(),
    )


# ---------------------------------------------------------------------------
# Tariff management: view, toggle, edit name/price, delete
# ---------------------------------------------------------------------------


@router.callback_query(OwnerTariffCB.filter(F.action == "view"))
async def cb_view_tariff(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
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
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    if isinstance(callback.message, Message):
        await _show_tariff_card_message(
            callback.message,
            session,
            channel,
            tariff,
            edit=True,
            allow_stars=_is_super_admin(user.telegram_id, settings),
        )
    await safe_answer_callback(callback)


@router.callback_query(OwnerTariffCB.filter(F.action == "toggle_card"))
async def cb_toggle_tariff_in_card(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    updated = await db.toggle_tariff_active(session, tariff)
    notice = f"Тариф «{updated.name}» {'включён' if updated.is_active else 'скрыт'}."

    if isinstance(callback.message, Message):
        await _show_tariff_card_message(
            callback.message,
            session,
            channel,
            updated,
            edit=True,
            allow_stars=_is_super_admin(user.telegram_id, settings),
        )
    await safe_answer_callback(callback, notice)


@router.callback_query(OwnerTariffCB.filter(F.action == "edit_name"))
async def cb_start_edit_tariff_name(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(EditTariffStates.waiting_for_name)
    await state.update_data(channel_id=channel.id, tariff_id=tariff.id)

    text = (
        f"✏️ <b>Редактирование названия тарифа</b>\n\n"
        f"Текущее название: <b>{escape_html(tariff.name)}</b>\n"
        f"Отправьте новое название (от 1 до {MAX_TARIFF_NAME_LENGTH} символов):"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(EditTariffStates.waiting_for_name, F.text)
async def process_edit_tariff_name(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    new_name = message.text.strip()
    if not new_name or len(new_name) > MAX_TARIFF_NAME_LENGTH:
        await message.answer(
            f"❌ Название тарифа должно содержать от 1 до {MAX_TARIFF_NAME_LENGTH} символов. "
            "Попробуйте снова:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    tariff_id = data.get("tariff_id")
    await state.clear()

    channel = (
        await db.get_owner_channel(session, channel_id, user.id)
        if isinstance(channel_id, int)
        else None
    )
    tariff = (
        await db.get_tariff_by_id(session, tariff_id, channel_id=channel.id)
        if channel is not None and isinstance(tariff_id, int)
        else None
    )
    if channel is None or tariff is None:
        await message.answer("❌ Канал или тариф не найден.", reply_markup=main_menu_kb())
        return

    updated = await db.update_tariff(session, tariff, name=new_name)
    await _show_tariff_card_message(
        message,
        session,
        channel,
        updated,
        edit=False,
        prefix_notice="✅ Название тарифа обновлено.",
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )


@router.message(EditTariffStates.waiting_for_name)
async def process_edit_tariff_name_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Введите текстовое название тарифа.",
        reply_markup=cancel_fsm_kb(),
    )


@router.callback_query(OwnerTariffCB.filter(F.action == "edit_price"))
async def cb_start_edit_tariff_price(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    if not _is_super_admin(user.telegram_id, settings):
        await safe_answer_callback(
            callback,
            "Оплата через Telegram Stars недоступна для вашего аккаунта.",
            show_alert=True,
        )
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(EditTariffStates.waiting_for_price)
    await state.update_data(channel_id=channel.id, tariff_id=tariff.id)

    text = (
        f"⭐ <b>Редактирование цены Stars тарифа «{escape_html(tariff.name)}»</b>\n\n"
        f"Текущая цена: <b>{tariff.price_stars or 0} ⭐</b>\n"
        f"Введите новую стоимость в Telegram Stars — целое число от "
        f"<b>{MIN_STARS_PRICE}</b> до <b>{MAX_STARS_PRICE}</b> "
        "(или <code>0</code> / <code>-</code> для отключения):"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(EditTariffStates.waiting_for_price, F.text)
async def process_edit_tariff_price(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return
    if not _is_super_admin(user.telegram_id, settings):
        await state.clear()
        await message.answer(
            "❌ Оплата через Telegram Stars недоступна для вашего аккаунта.",
            reply_markup=main_menu_kb(),
        )
        return

    new_price = _parse_optional_price(
        message.text,
        min_price=MIN_STARS_PRICE,
        max_price=MAX_STARS_PRICE,
    )
    if new_price is None:
        await message.answer(
            "❌ Цена должна быть целым числом от "
            f"<b>{MIN_STARS_PRICE}</b> до <b>{MAX_STARS_PRICE}</b> Telegram Stars "
            "(или <code>0</code> / <code>-</code> для отключения).\n"
            "Введите корректное значение:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    tariff_id = data.get("tariff_id")

    channel = (
        await db.get_owner_channel(session, channel_id, user.id)
        if isinstance(channel_id, int)
        else None
    )
    tariff = (
        await db.get_tariff_by_id(session, tariff_id, channel_id=channel.id)
        if channel is not None and isinstance(tariff_id, int)
        else None
    )
    if channel is None or tariff is None:
        await state.clear()
        await message.answer("❌ Канал или тариф не найден.", reply_markup=main_menu_kb())
        return

    if new_price <= 0 and (tariff.price_rub or 0) <= 0:
        await message.answer(
            "❌ Нельзя отключить Stars, пока цена в рублях для СБП равна 0. "
            f"Введите цену в Stars от <b>{MIN_STARS_PRICE}</b> до <b>{MAX_STARS_PRICE}</b>:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.clear()
    updated = await db.update_tariff(session, tariff, price_stars=new_price)
    stars_notice = f"{updated.price_stars} ⭐" if (updated.price_stars or 0) > 0 else "отключено"
    await _show_tariff_card_message(
        message,
        session,
        channel,
        updated,
        edit=False,
        prefix_notice=f"✅ Цена тарифа (Stars) обновлена: <b>{stars_notice}</b>.",
        allow_stars=True,
    )


@router.message(EditTariffStates.waiting_for_price)
async def process_edit_tariff_price_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Введите цену целым числом в Telegram Stars (например, <code>250</code>) "
        "или <code>0</code> / <code>-</code> для отключения.",
        reply_markup=cancel_fsm_kb(),
    )


@router.callback_query(OwnerTariffCB.filter(F.action == "edit_price_rub"))
async def cb_start_edit_tariff_price_rub(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(EditTariffStates.waiting_for_price_rub)
    await state.update_data(channel_id=channel.id, tariff_id=tariff.id)

    allow_stars = _is_super_admin(user.telegram_id, settings)
    disable_hint = " (или <code>0</code> / <code>-</code> для отключения)" if allow_stars else ""
    text = (
        f"₽ <b>Редактирование цены СБП тарифа «{escape_html(tariff.name)}»</b>\n\n"
        f"Текущая цена: <b>{tariff.price_rub or 0} ₽</b>\n"
        f"Введите новую стоимость в рублях — целое число от "
        f"<b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b>{disable_hint}:"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(EditTariffStates.waiting_for_price_rub, F.text)
async def process_edit_tariff_price_rub(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    allow_stars = _is_super_admin(user.telegram_id, settings)
    new_price_rub = _parse_optional_price(
        message.text,
        min_price=MIN_RUB_PRICE,
        max_price=MAX_RUB_PRICE,
    )
    if not allow_stars:
        if new_price_rub is None or new_price_rub <= 0:
            await message.answer(
                "❌ Цена в рублях должна быть целым числом от "
                f"<b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b> ₽.\n"
                "Введите корректное значение:",
                reply_markup=cancel_fsm_kb(),
            )
            return
    elif new_price_rub is None:
        await message.answer(
            "❌ Цена в рублях должна быть целым числом от "
            f"<b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b> ₽ "
            "(или <code>0</code> / <code>-</code> для отключения).\n"
            "Введите корректное значение:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    tariff_id = data.get("tariff_id")

    channel = (
        await db.get_owner_channel(session, channel_id, user.id)
        if isinstance(channel_id, int)
        else None
    )
    tariff = (
        await db.get_tariff_by_id(session, tariff_id, channel_id=channel.id)
        if channel is not None and isinstance(tariff_id, int)
        else None
    )
    if channel is None or tariff is None:
        await state.clear()
        await message.answer("❌ Канал или тариф не найден.", reply_markup=main_menu_kb())
        return

    if allow_stars and new_price_rub <= 0 and (tariff.price_stars or 0) <= 0:
        await message.answer(
            "❌ Нельзя отключить СБП, пока цена в Telegram Stars равна 0. "
            f"Введите цену в рублях от <b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b>:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.clear()
    updated = await db.update_tariff(session, tariff, price_rub=new_price_rub)
    rub_notice = f"{updated.price_rub} ₽" if (updated.price_rub or 0) > 0 else "отключено"
    await _show_tariff_card_message(
        message,
        session,
        channel,
        updated,
        edit=False,
        prefix_notice=f"✅ Цена тарифа (СБП) обновлена: <b>{rub_notice}</b>.",
        allow_stars=allow_stars,
    )


@router.message(EditTariffStates.waiting_for_price_rub)
async def process_edit_tariff_price_rub_invalid(
    message: Message,
    settings: Settings | None = None,
) -> None:
    allow_stars = _is_super_admin(
        message.from_user.id if message.from_user is not None else None,
        settings,
    )
    if allow_stars:
        hint = (
            "⚠️ Введите цену в рублях целым числом (например, <code>290</code>) "
            "или <code>0</code> / <code>-</code> для отключения."
        )
    else:
        hint = "⚠️ Введите цену в рублях целым числом (например, <code>290</code>)."
    await message.answer(hint, reply_markup=cancel_fsm_kb())


@router.callback_query(OwnerTariffCB.filter(F.action == "edit_duration"))
async def cb_start_edit_tariff_duration(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(EditTariffStates.waiting_for_duration)
    await state.update_data(channel_id=channel.id, tariff_id=tariff.id)

    text = (
        f"📅 <b>Редактирование срока тарифа «{escape_html(tariff.name)}»</b>\n\n"
        f"Текущий срок: <b>{format_duration(tariff.effective_duration_minutes)}</b>\n\n"
        f"{_DURATION_INPUT_HINT}"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=tariff_duration_kb())
    await safe_answer_callback(callback)


async def _finalize_edit_tariff_duration(
    *,
    target_message: Message | None,
    session: AsyncSession,
    state: FSMContext,
    user: User,
    duration_minutes: int,
    edit: bool,
    allow_stars: bool = True,
) -> tuple[bool, str]:
    data = await state.get_data()
    channel_id = data.get("channel_id")
    tariff_id = data.get("tariff_id")
    await state.clear()

    channel = (
        await db.get_owner_channel(session, channel_id, user.id)
        if isinstance(channel_id, int)
        else None
    )
    tariff = (
        await db.get_tariff_by_id(session, tariff_id, channel_id=channel.id)
        if channel is not None and isinstance(tariff_id, int)
        else None
    )
    if channel is None or tariff is None:
        return False, "Канал или тариф не найден."

    updated = await db.update_tariff(session, tariff, duration_minutes=duration_minutes)
    notice = (
        f"✅ Срок тарифа обновлён: "
        f"<b>{format_duration(updated.effective_duration_minutes)}</b>."
    )
    if target_message is not None:
        await _show_tariff_card_message(
            target_message,
            session,
            channel,
            updated,
            edit=edit,
            prefix_notice=notice,
            allow_stars=allow_stars,
        )
    return True, "Срок обновлён."


@router.callback_query(
    EditTariffStates.waiting_for_duration,
    TariffDurationCB.filter(),
)
async def process_edit_tariff_duration_cb(
    callback: CallbackQuery,
    callback_data: TariffDurationCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if callback_data.minutes < 0:
        await safe_answer_callback(callback, "Недопустимый срок действия.", show_alert=True)
        return

    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return

    ok, feedback = await _finalize_edit_tariff_duration(
        target_message=callback.message if isinstance(callback.message, Message) else None,
        session=session,
        state=state,
        user=user,
        duration_minutes=callback_data.minutes,
        edit=True,
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )
    await safe_answer_callback(callback, feedback, show_alert=not ok)


@router.message(EditTariffStates.waiting_for_duration, F.text)
async def process_edit_tariff_duration_text(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    total_minutes = parse_duration_input(message.text)
    if total_minutes is None:
        await message.answer(
            _DURATION_INVALID_HINT,
            reply_markup=tariff_duration_kb(),
        )
        return

    ok, feedback = await _finalize_edit_tariff_duration(
        target_message=message,
        session=session,
        state=state,
        user=user,
        duration_minutes=total_minutes,
        edit=False,
        allow_stars=_is_super_admin(user.telegram_id, settings),
    )
    if not ok:
        await message.answer(f"❌ {escape_html(feedback)}", reply_markup=main_menu_kb())


@router.message(EditTariffStates.waiting_for_duration)
async def process_edit_tariff_duration_invalid(message: Message) -> None:
    await message.answer(
        _DURATION_INVALID_HINT,
        reply_markup=tariff_duration_kb(),
    )


@router.callback_query(OwnerTariffCB.filter(F.action == "delete"))
async def cb_request_delete_tariff(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    allow_stars = _is_super_admin(user.telegram_id, settings)
    sub_count = await db.count_tariff_subscriptions(session, tariff.id)
    pay_count = await db.count_tariff_payments(session, tariff.id)
    if sub_count > 0 or pay_count > 0:
        if isinstance(callback.message, Message):
            await _show_tariff_card_message(
                callback.message,
                session,
                channel,
                tariff,
                edit=True,
                allow_stars=allow_stars,
            )
        await safe_answer_callback(
            callback,
            "По этому тарифу уже есть подписки — удалить его нельзя. Вы можете только скрыть его.",
            show_alert=True,
        )
        return

    prices_label = format_tariff_prices(
        tariff.price_stars,
        tariff.price_rub,
        include_stars=allow_stars,
    )
    text = (
        f"🗑 <b>Удаление тарифа «{escape_html(tariff.name)}»</b>\n\n"
        f"Цена: <b>{prices_label}</b> · Срок: <b>{format_duration(tariff.effective_duration_minutes)}</b>\n\n"
        "Вы уверены, что хотите безвозвратно удалить этот тариф?"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=tariff_delete_confirm_kb(channel.id, tariff.id),
        )
    await safe_answer_callback(callback)


@router.callback_query(OwnerTariffCB.filter(F.action == "delete_confirm"))
async def cb_confirm_delete_tariff(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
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
    if not await _require_platform_access(callback, session, user, settings):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    allow_stars = _is_super_admin(user.telegram_id, settings)
    tariff = await db.get_tariff_by_id(
        session,
        callback_data.tariff_id,
        channel_id=channel.id,
    )
    if tariff is None:
        if isinstance(callback.message, Message):
            await _show_channel_card_message(
                callback.message,
                session,
                bot,
                channel,
                edit=True,
                allow_stars=allow_stars,
            )
        await safe_answer_callback(callback, "Тариф уже удалён.")
        return

    tariff_name = tariff.name
    deleted = await db.delete_tariff(session, tariff)
    if not deleted:
        if isinstance(callback.message, Message):
            await _show_tariff_card_message(
                callback.message,
                session,
                channel,
                tariff,
                edit=True,
                allow_stars=allow_stars,
            )
        await safe_answer_callback(
            callback,
            "Нельзя удалить тариф: по нему уже появились подписки. Вы можете только скрыть его.",
            show_alert=True,
        )
        return

    if isinstance(callback.message, Message):
        await _show_channel_card_message(
            callback.message,
            session,
            bot,
            channel,
            edit=True,
            prefix_notice=f"🗑 Тариф <b>{escape_html(tariff_name)}</b> удалён.",
            allow_stars=allow_stars,
        )
    await safe_answer_callback(callback, "Тариф удалён.")


# ---------------------------------------------------------------------------
# Active subscribers pagination (10 per page) & subscription revocation
# ---------------------------------------------------------------------------


async def _show_channel_subscribers_page(
    message: Message,
    session: AsyncSession,
    channel: Channel,
    *,
    page: int,
    prefix_notice: str | None = None,
) -> None:
    subscriptions, total, current_page = await db.get_channel_active_subscribers_page(
        session,
        channel.id,
        page=page,
        page_size=SUBSCRIBERS_PAGE_SIZE,
    )
    total_pages = max(1, (total + SUBSCRIBERS_PAGE_SIZE - 1) // SUBSCRIBERS_PAGE_SIZE)

    if total == 0:
        text = (
            f"👥 <b>Активные подписчики канала «{escape_html(channel.title)}»</b>\n\n"
            "Активных подписчиков пока нет."
        )
    else:
        start_index = (current_page - 1) * SUBSCRIBERS_PAGE_SIZE + 1
        lines = [
            f"👥 <b>Активные подписчики канала «{escape_html(channel.title)}»</b>",
            f"Всего активных: <b>{total}</b> · Стр. <b>{current_page}/{total_pages}</b>\n",
        ]
        for idx, sub in enumerate(subscriptions, start=start_index):
            user_label = (
                _format_user_label(sub.user)
                if sub.user is not None
                else f"Пользователь #{sub.user_id}"
            )
            tariff_name = (
                escape_html(sub.tariff.name)
                if sub.tariff is not None
                else f"Тариф #{sub.tariff_id}"
            )
            expiry_label = (
                "Навсегда"
                if sub.expires_at is None
                else f"до {format_datetime(sub.expires_at)}"
            )
            lines.append(
                f"{idx}. <b>{user_label}</b>\n"
                f"    💳 {tariff_name} · 📅 {expiry_label}"
            )
        lines.append("\nНажмите кнопку ниже, чтобы аннулировать подписку и удалить пользователя из канала:")
        text = "\n".join(lines)

    if prefix_notice:
        text = f"{prefix_notice}\n\n{text}"

    await safe_edit_text(
        message,
        text,
        reply_markup=channel_subscribers_kb(
            channel.id,
            subscriptions=subscriptions,
            page=current_page,
            total_pages=total_pages,
        ),
    )


@router.callback_query(OwnerSubscribersCB.filter())
async def cb_channel_subscribers(
    callback: CallbackQuery,
    callback_data: OwnerSubscribersCB,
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
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    if isinstance(callback.message, Message):
        await _show_channel_subscribers_page(
            callback.message,
            session,
            channel,
            page=callback_data.page,
        )
    await safe_answer_callback(callback)


@router.callback_query(RevokeSubCB.filter())
async def cb_revoke_subscription(
    callback: CallbackQuery,
    callback_data: RevokeSubCB,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    await state.clear()
    owner = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, owner, settings, state=state):
        return

    channel = await db.get_owner_channel(session, callback_data.channel_id, owner.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    subscription = await db.get_subscription_by_id(
        session,
        callback_data.subscription_id,
        channel_id=channel.id,
    )
    now = utcnow()
    is_active = (
        subscription is not None
        and subscription.status == SubscriptionStatus.ACTIVE.value
        and (subscription.expires_at is None or subscription.expires_at > now)
    )
    if not is_active or subscription is None:
        if isinstance(callback.message, Message):
            await _show_channel_subscribers_page(
                callback.message,
                session,
                channel,
                page=callback_data.page,
            )
        await safe_answer_callback(
            callback,
            "Подписка уже не активна или не найдена.",
            show_alert=True,
        )
        return

    user_label = (
        _format_user_label(subscription.user)
        if subscription.user is not None
        else f"Пользователь #{subscription.user_id}"
    )

    if not callback_data.confirm:
        expiry_label = (
            "Навсегда"
            if subscription.expires_at is None
            else f"до {format_datetime(subscription.expires_at)}"
        )
        text = (
            "⚠️ <b>Подтверждение аннулирования подписки</b>\n\n"
            f"Точно аннулировать подписку пользователя <b>{user_label}</b> "
            f"на канал «<b>{escape_html(channel.title)}</b>» ({expiry_label}) "
            "и удалить его из канала?"
        )
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                text,
                reply_markup=revoke_subscription_confirm_kb(
                    channel.id,
                    subscription.id,
                    page=callback_data.page,
                ),
            )
        await safe_answer_callback(callback)
        return

    target_user = subscription.user
    revoked = await db.revoke_subscription(
        session,
        callback_data.subscription_id,
        channel.id,
    )
    if revoked is None:
        if isinstance(callback.message, Message):
            await _show_channel_subscribers_page(
                callback.message,
                session,
                channel,
                page=callback_data.page,
            )
        await safe_answer_callback(callback, "Подписка не найдена.", show_alert=True)
        return

    if target_user is not None:
        await kick_user_from_channel(
            bot,
            tg_channel_id=channel.tg_channel_id,
            tg_user_id=target_user.telegram_id,
            subscription_id=revoked.id,
        )
        try:
            await bot.send_message(
                chat_id=target_user.telegram_id,
                text=(
                    f"🚫 Ваша подписка на канал «<b>{escape_html(channel.title)}</b>» "
                    "аннулирована администратором."
                ),
            )
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
            logger.warning(
                "Could not notify user=%s about revoked subscription=%s: %s",
                target_user.telegram_id,
                revoked.id,
                exc,
            )

    if isinstance(callback.message, Message):
        await _show_channel_subscribers_page(
            callback.message,
            session,
            channel,
            page=callback_data.page,
            prefix_notice=(
                f"🚫 Подписка пользователя <b>{user_label}</b> аннулирована, "
                "пользователь удалён из канала."
            ),
        )
    await safe_answer_callback(callback, "Подписка аннулирована.")


# ---------------------------------------------------------------------------
# Manual access grant (FSM): user -> tariff or days -> subscription + invite
# ---------------------------------------------------------------------------


async def _resolve_manual_grant_tariff(
    session: AsyncSession,
    *,
    channel_id: int,
    user_id: int,
    duration_days: int,
) -> Tariff:
    tariffs = await db.get_channel_tariffs(session, channel_id, active_only=False)
    target_minutes = duration_days * 1440

    active_match = next(
        (item for item in tariffs if item.is_active and item.effective_duration_minutes == target_minutes),
        None,
    )
    if active_match is not None:
        return active_match

    any_match = next(
        (item for item in tariffs if item.effective_duration_minutes == target_minutes),
        None,
    )
    if any_match is not None:
        return any_match

    existing_sub = await db.get_active_subscription(
        session,
        user_id=user_id,
        channel_id=channel_id,
    )
    if existing_sub is not None:
        existing_tariff = await db.get_tariff_by_id(
            session,
            existing_sub.tariff_id,
            channel_id=channel_id,
        )
        if existing_tariff is not None:
            return existing_tariff

    first_active = next((item for item in tariffs if item.is_active), None)
    if first_active is not None:
        return first_active

    if tariffs:
        return tariffs[0]

    return await db.create_manual_tariff(
        session,
        channel_id=channel_id,
        duration_days=duration_days,
    )


async def _complete_manual_access_grant(
    message: Message,
    *,
    bot: Bot,
    session: AsyncSession,
    channel: Channel,
    target_user: User,
    tariff: Tariff | None = None,
    duration_days: int | None = None,
    edit: bool,
    allow_stars: bool = True,
) -> None:
    if tariff is None:
        effective_days = 0 if duration_days is None else duration_days
        resolved_tariff = await _resolve_manual_grant_tariff(
            session,
            channel_id=channel.id,
            user_id=target_user.id,
            duration_days=effective_days,
        )
        duration_override: int | None = effective_days
    else:
        resolved_tariff = tariff
        duration_override = None

    subscription, is_extended = await db.create_or_extend_subscription(
        session,
        user_id=target_user.id,
        channel_id=channel.id,
        tariff=resolved_tariff,
        duration_days_override=duration_override,
    )

    action_word = "продлена" if is_extended else "выдана"
    expiry_short = (
        "навсегда"
        if subscription.expires_at is None
        else f"до {format_datetime(subscription.expires_at)}"
    )
    expiry_line = (
        "♾ <b>Срок доступа:</b> Навсегда"
        if subscription.expires_at is None
        else f"📅 <b>Доступ активен до:</b> {format_datetime(subscription.expires_at)}"
    )

    invite_url: str | None = None
    try:
        invite_link = await bot.create_chat_invite_link(
            chat_id=channel.tg_channel_id,
            member_limit=1,
            name=f"Gift #{subscription.id}"[:32],
        )
        invite_url = invite_link.invite_link
    except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
        logger.error(
            "Failed to create invite link for manual grant (channel=%s, sub=%s): %s",
            channel.id,
            subscription.id,
            exc,
        )

    dm_sent = False
    if invite_url is not None:
        try:
            await bot.send_message(
                chat_id=target_user.telegram_id,
                text=(
                    f"🎁 <b>Вам выдан доступ к каналу «{escape_html(channel.title)}»!</b>\n\n"
                    f"📌 Статус: подписка {action_word}\n"
                    f"{expiry_line}\n\n"
                    "👇 Нажмите кнопку ниже, чтобы перейти в канал. "
                    "<i>Ссылка одноразовая и действует только для одного входа.</i>"
                ),
                reply_markup=invite_link_kb(invite_url),
            )
            dm_sent = True
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
            logger.warning(
                "Could not deliver manual grant invite link to user=%s (sub=%s): %s",
                target_user.telegram_id,
                subscription.id,
                exc,
            )

    user_label = _format_user_label(target_user)
    notice_lines = [
        f"✅ Доступ для <b>{user_label}</b> оформлен (подписка {action_word}, {expiry_short})."
    ]
    if dm_sent:
        notice_lines.append(
            "📩 Одноразовая invite-ссылка отправлена пользователю в личные сообщения."
        )
    elif invite_url is not None:
        notice_lines.append(
            "⚠️ Не удалось отправить ссылку в личку (пользователь не запускал бота "
            "или заблокировал его).\n"
            f"🔗 Одноразовая ссылка для ручной передачи:\n<code>{escape_html(invite_url)}</code>"
        )
    else:
        notice_lines.append(
            "⚠️ Не удалось создать одноразовую invite-ссылку — проверьте права "
            "администратора бота в канале."
        )

    await _show_channel_card_message(
        message,
        session,
        bot,
        channel,
        edit=edit,
        prefix_notice="\n".join(notice_lines),
        allow_stars=allow_stars,
    )


@router.callback_query(OwnerChannelCB.filter(F.action == "grant_access"))
async def cb_start_grant_access(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    await state.clear()
    await state.set_state(GrantAccessStates.waiting_for_user)
    await state.update_data(channel_id=channel.id)

    text = (
        f"🎁 <b>Выдача доступа к каналу «{escape_html(channel.title)}»</b>\n\n"
        "Шаг 1 из 2. Введите <b>Telegram ID</b> (например, <code>123456789</code>) "
        "или <b>@username</b> пользователя:"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(GrantAccessStates.waiting_for_user, F.text)
async def process_grant_access_user(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    owner = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, owner, settings, state=state):
        return
    channel = (
        await db.get_owner_channel(session, channel_id, owner.id)
        if isinstance(channel_id, int)
        else None
    )
    if channel is None:
        await state.clear()
        await message.answer("❌ Канал не найден.", reply_markup=main_menu_kb())
        return

    raw_input = message.text.strip()
    target_user: User | None = None

    if raw_input.isdigit():
        target_tg_id = int(raw_input)
        if target_tg_id <= 0:
            await message.answer(
                "❌ Telegram ID должен быть положительным числом. Попробуйте снова:",
                reply_markup=cancel_fsm_kb(),
            )
            return

        target_user = await db.get_user_by_telegram_id(session, target_tg_id)
        if target_user is None:
            resolved_username: str | None = None
            resolved_full_name = f"User {target_tg_id}"
            try:
                chat = await bot.get_chat(target_tg_id)
                resolved_username = chat.username
                name_parts = [part for part in (chat.first_name, chat.last_name) if part]
                if name_parts:
                    resolved_full_name = " ".join(name_parts)
            except TelegramAPIError:
                pass

            target_user = await db.upsert_user(
                session,
                telegram_id=target_tg_id,
                username=resolved_username,
                full_name=resolved_full_name,
            )
    elif _USERNAME_RE.fullmatch(raw_input):
        target_user = await db.get_user_by_username(session, raw_input)
        if target_user is None:
            await message.answer(
                f"❌ Пользователь <b>{escape_html(raw_input)}</b> не найден в базе бота.\n\n"
                "Попросите его сначала запустить бота командой <code>/start</code> "
                "или введите его числовой <b>Telegram ID</b>:",
                reply_markup=cancel_fsm_kb(),
            )
            return
    else:
        await message.answer(
            "❌ Некорректный формат.\n"
            "Введите числовой <b>Telegram ID</b> (например, <code>123456789</code>) "
            "или <b>@username</b> (например, <code>@username</code>):",
            reply_markup=cancel_fsm_kb(),
        )
        return

    tariffs = await db.get_channel_tariffs(session, channel.id, active_only=False)
    await state.update_data(target_user_id=target_user.id)
    await state.set_state(GrantAccessStates.waiting_for_tariff_or_days)

    await message.answer(
        f"🎁 <b>Выдача доступа к каналу «{escape_html(channel.title)}»</b>\n"
        f"👤 Пользователь: <b>{_format_user_label(target_user)}</b>\n\n"
        "Шаг 2 из 2. Выберите <b>тариф</b> или <b>срок действия</b> ниже "
        "(либо отправьте число дней сообщением, <code>0</code> — навсегда):",
        reply_markup=grant_access_options_kb(
            channel.id,
            tariffs,
            allow_stars=_is_super_admin(owner.telegram_id, settings),
        ),
    )


@router.message(GrantAccessStates.waiting_for_user)
async def process_grant_access_user_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Отправьте числовой <b>Telegram ID</b> или <b>@username</b> пользователя текстом.",
        reply_markup=cancel_fsm_kb(),
    )


@router.callback_query(GrantAccessTariffCB.filter())
async def cb_grant_access_by_tariff(
    callback: CallbackQuery,
    callback_data: GrantAccessTariffCB,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    owner = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, owner, settings, state=state):
        return

    current_state = await state.get_state()
    data = await state.get_data()
    channel_id = data.get("channel_id")
    target_user_id = data.get("target_user_id")

    if (
        current_state != GrantAccessStates.waiting_for_tariff_or_days.state
        or channel_id != callback_data.channel_id
        or not isinstance(target_user_id, int)
    ):
        await safe_answer_callback(
            callback,
            "Сессия выдачи доступа устарела. Начните заново.",
            show_alert=True,
        )
        return

    channel = await db.get_owner_channel(session, callback_data.channel_id, owner.id)
    target_user = await db.get_user_by_id(session, target_user_id)
    tariff = (
        await db.get_tariff_by_id(
            session,
            callback_data.tariff_id,
            channel_id=channel.id,
        )
        if channel is not None
        else None
    )

    await state.clear()
    if channel is None or target_user is None or tariff is None:
        await safe_answer_callback(
            callback,
            "Не удалось найти канал, тариф или пользователя.",
            show_alert=True,
        )
        return

    if isinstance(callback.message, Message):
        await _complete_manual_access_grant(
            callback.message,
            bot=bot,
            session=session,
            channel=channel,
            target_user=target_user,
            tariff=tariff,
            edit=True,
            allow_stars=_is_super_admin(owner.telegram_id, settings),
        )
    await safe_answer_callback(callback, "Доступ выдан!")


@router.callback_query(GrantAccessDaysCB.filter())
async def cb_grant_access_by_days(
    callback: CallbackQuery,
    callback_data: GrantAccessDaysCB,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    owner = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, owner, settings, state=state):
        return

    current_state = await state.get_state()
    data = await state.get_data()
    channel_id = data.get("channel_id")
    target_user_id = data.get("target_user_id")

    if (
        current_state != GrantAccessStates.waiting_for_tariff_or_days.state
        or channel_id != callback_data.channel_id
        or not isinstance(target_user_id, int)
    ):
        await safe_answer_callback(
            callback,
            "Сессия выдачи доступа устарела. Начните заново.",
            show_alert=True,
        )
        return

    if not (0 <= callback_data.days <= MAX_GRANT_DAYS):
        await safe_answer_callback(callback, "Недопустимое количество дней.", show_alert=True)
        return

    channel = await db.get_owner_channel(session, callback_data.channel_id, owner.id)
    target_user = await db.get_user_by_id(session, target_user_id)

    await state.clear()
    if channel is None or target_user is None:
        await safe_answer_callback(
            callback,
            "Не удалось найти канал или пользователя.",
            show_alert=True,
        )
        return

    if isinstance(callback.message, Message):
        await _complete_manual_access_grant(
            callback.message,
            bot=bot,
            session=session,
            channel=channel,
            target_user=target_user,
            duration_days=callback_data.days,
            edit=True,
            allow_stars=_is_super_admin(owner.telegram_id, settings),
        )
    await safe_answer_callback(callback, "Доступ выдан!")


@router.callback_query(GrantAccessActionCB.filter(F.action == "custom_days"))
async def cb_grant_access_custom_days(
    callback: CallbackQuery,
    callback_data: GrantAccessActionCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    owner = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, owner, settings, state=state):
        return

    current_state = await state.get_state()
    data = await state.get_data()
    channel_id = data.get("channel_id")
    target_user_id = data.get("target_user_id")

    if (
        current_state != GrantAccessStates.waiting_for_tariff_or_days.state
        or channel_id != callback_data.channel_id
        or not isinstance(target_user_id, int)
    ):
        await safe_answer_callback(
            callback,
            "Сессия выдачи доступа устарела. Начните заново.",
            show_alert=True,
        )
        return

    target_user = await db.get_user_by_id(session, target_user_id)
    if target_user is None:
        await state.clear()
        await safe_answer_callback(callback, "Пользователь не найден.", show_alert=True)
        return

    await state.set_state(GrantAccessStates.waiting_for_custom_days)
    text = (
        f"✏️ <b>Укажите срок доступа для {_format_user_label(target_user)}</b>\n\n"
        f"Введите количество дней (целое число от <code>1</code> до <code>{MAX_GRANT_DAYS}</code>) "
        "или <code>0</code> для бессрочного доступа:"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(
    StateFilter(
        GrantAccessStates.waiting_for_tariff_or_days,
        GrantAccessStates.waiting_for_custom_days,
    ),
    F.text,
)
async def process_grant_access_days_text(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    owner = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, owner, settings, state=state):
        return

    raw_days = message.text.strip()
    try:
        days = int(raw_days)
    except ValueError:
        days = -1

    if not (0 <= days <= MAX_GRANT_DAYS):
        await message.answer(
            "❌ Введите целое число дней от "
            f"<b>1</b> до <b>{MAX_GRANT_DAYS}</b> или <code>0</code> для доступа навсегда:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    target_user_id = data.get("target_user_id")
    await state.clear()

    channel = (
        await db.get_owner_channel(session, channel_id, owner.id)
        if isinstance(channel_id, int)
        else None
    )
    target_user = (
        await db.get_user_by_id(session, target_user_id)
        if isinstance(target_user_id, int)
        else None
    )

    if channel is None or target_user is None:
        await message.answer("❌ Канал или пользователь не найден.", reply_markup=main_menu_kb())
        return

    await _complete_manual_access_grant(
        message,
        bot=bot,
        session=session,
        channel=channel,
        target_user=target_user,
        duration_days=days,
        edit=False,
        allow_stars=_is_super_admin(owner.telegram_id, settings),
    )


@router.message(
    StateFilter(
        GrantAccessStates.waiting_for_tariff_or_days,
        GrantAccessStates.waiting_for_custom_days,
    )
)
async def process_grant_access_days_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Выберите тариф/срок кнопкой выше или введите число дней текстом "
        "(<code>0</code> — навсегда).",
        reply_markup=cancel_fsm_kb(),
    )


# ---------------------------------------------------------------------------
# Per-channel YooKassa (SBP) integration setup (FSM)
# ---------------------------------------------------------------------------


def _build_channel_yookassa_webhook_url(
    channel_id: int,
    settings: Settings | None,
) -> str:
    if settings is not None:
        return f"{settings.yookassa_webhook_endpoint}?channel_id={channel_id}"
    return f"https://<WEBHOOK_URL>/api/payments/yookassa/webhook?channel_id={channel_id}"


def _render_yookassa_settings(
    channel: Channel,
    settings: Settings | None,
    *,
    masked_key_override: str | None = None,
    notice: str | None = None,
) -> str:
    webhook_url = _build_channel_yookassa_webhook_url(channel.id, settings)
    lines = [f"💳 <b>ЮKassa (СБП) — «{escape_html(channel.title)}»</b>"]
    if notice:
        lines.append(f"\n{notice}")

    if channel.has_yookassa:
        masked_key = masked_key_override
        if masked_key is None:
            if settings is not None and settings.ENCRYPTION_KEY and channel.yookassa_secret_key_enc:
                try:
                    decrypted = decrypt_secret(
                        channel.yookassa_secret_key_enc,
                        settings.ENCRYPTION_KEY,
                    )
                    masked_key = mask_secret(decrypted)
                except CryptoError:
                    masked_key = None
        masked_display = (
            f"<code>{escape_html(masked_key)}</code>"
            if masked_key
            else "<i>зашифрован (проверьте ENCRYPTION_KEY)</i>"
        )
        lines.extend(
            [
                "\n📌 Статус: <b>✅ Подключено</b>",
                f"🏪 <b>shopId:</b> <code>{escape_html(channel.yookassa_shop_id or '')}</code>",
                f"🔑 <b>Секретный ключ:</b> {masked_display}",
                "",
                "⚙️ <b>Настройка HTTP-уведомлений в личном кабинете ЮKassa:</b>",
                "1. Откройте <i>Интеграция → HTTP-уведомления</i> в ЛК ЮKassa.",
                "2. Укажите URL для уведомлений:",
                f"<code>{escape_html(webhook_url)}</code>",
                "3. Отметьте событие: <code>payment.succeeded</code> (и при желании <code>payment.canceled</code>).",
                "4. Нажмите «Сохранить».",
            ]
        )
    else:
        lines.extend(
            [
                "\n📌 Статус: <b>⚪ Не подключено</b>",
                "",
                "Подключите свой магазин ЮKassa (<code>shopId</code> + <code>secretKey</code>), "
                "чтобы принимать оплату за подписку на этот канал напрямую по <b>СБП (₽)</b>.",
                "<i>Секретный ключ проверяется через API ЮKassa, шифруется перед записью в БД "
                "и никогда не отображается в открытом виде.</i>",
            ]
        )

    return "\n".join(lines)


@router.callback_query(OwnerChannelCB.filter(F.action == "yookassa"))
async def cb_channel_yookassa(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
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
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return

    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    text = _render_yookassa_settings(channel, settings)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=channel_yookassa_kb(channel),
        )
    await safe_answer_callback(callback)


@router.callback_query(OwnerChannelCB.filter(F.action == "yookassa_setup"))
async def cb_start_yookassa_setup(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return

    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    if settings is None:
        await safe_answer_callback(
            callback,
            "Конфигурация бота недоступна. Обратитесь к администратору.",
            show_alert=True,
        )
        return

    try:
        settings.require_encryption_key()
    except CryptoError as exc:
        await safe_answer_callback(
            callback,
            f"Невозможно сохранить ключ: {exc}"[:195],
            show_alert=True,
        )
        return

    await state.clear()
    await state.set_state(ChannelYooKassaStates.waiting_for_shop_id)
    await state.update_data(channel_id=channel.id)

    text = (
        f"🔌 <b>Подключение ЮKassa для «{escape_html(channel.title)}»</b>\n\n"
        "Шаг 1 из 2. Введите <b>shopId</b> вашего магазина ЮKassa\n"
        "<i>(его можно найти в личном кабинете ЮKassa в разделе «Настройки → Магазин», "
        "например <code>123456</code>):</i>"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(ChannelYooKassaStates.waiting_for_shop_id, F.text)
async def process_yookassa_shop_id(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    shop_id = message.text.strip()
    if not _YOOKASSA_SHOP_ID_RE.fullmatch(shop_id):
        await message.answer(
            "❌ Некорректный <b>shopId</b>. Введите идентификатор магазина без пробелов "
            "(от 3 до 64 символов, например <code>123456</code>):",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.update_data(yookassa_shop_id=shop_id)
    await state.set_state(ChannelYooKassaStates.waiting_for_secret_key)
    await message.answer(
        f"🏪 shopId: <code>{escape_html(shop_id)}</code>\n\n"
        "Шаг 2 из 2. Отправьте <b>секретный ключ (secretKey)</b> из раздела "
        "<i>«Интеграция → Ключи API»</i> личного кабинета ЮKassa.\n\n"
        "🔒 <i>Для безопасности бот сразу удалит ваше сообщение с ключом из чата "
        "и сохранит ключ в БД в зашифрованном виде.</i>",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(ChannelYooKassaStates.waiting_for_shop_id)
async def process_yookassa_shop_id_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Отправьте <b>shopId</b> магазина ЮKassa текстовым сообщением.",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(ChannelYooKassaStates.waiting_for_secret_key, F.text)
async def process_yookassa_secret_key(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return

    secret_key = message.text.strip()
    try:
        await message.delete()
    except TelegramAPIError:
        pass

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    if not await _require_platform_access(message, session, user, settings, state=state):
        return

    if len(secret_key) < 10 or any(ch.isspace() for ch in secret_key):
        await message.answer(
            "❌ Некорректный <b>secretKey</b> (слишком короткий или содержит пробелы).\n"
            "Отправьте корректный секретный ключ ЮKassa:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    shop_id = data.get("yookassa_shop_id")
    if not isinstance(channel_id, int) or not isinstance(shop_id, str) or not shop_id:
        await state.clear()
        await message.answer(
            "❌ Сессия настройки ЮKassa устарела. Откройте карточку канала и начните заново.",
            reply_markup=main_menu_kb(),
        )
        return

    channel = await db.get_owner_channel(session, channel_id, user.id)
    if channel is None:
        await state.clear()
        await message.answer("❌ Канал не найден.", reply_markup=main_menu_kb())
        return

    if settings is None:
        await state.clear()
        await message.answer(
            "❌ Конфигурация бота недоступна. Обратитесь к администратору.",
            reply_markup=channel_yookassa_kb(channel),
        )
        return

    try:
        encryption_key = settings.require_encryption_key()
    except CryptoError as exc:
        await state.clear()
        await message.answer(
            f"❌ <b>Не удалось сохранить платёжный ключ:</b>\n{escape_html(str(exc))}",
            reply_markup=channel_yookassa_kb(channel),
        )
        return

    try:
        client = YooKassaClient(shop_id=shop_id, secret_key=secret_key)
        is_valid, account_info, error_msg = await client.verify_credentials()
    except SBPProviderError as exc:
        is_valid, account_info, error_msg = False, None, str(exc)

    if not is_valid:
        await message.answer(
            "❌ <b>Не удалось проверить ключи ЮKassa</b>\n\n"
            f"{escape_html(error_msg or 'Проверьте shopId и secretKey и попробуйте снова.')}\n\n"
            "Отправьте корректный <b>secretKey</b> или нажмите «❌ Отмена»:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    encrypted_key = encrypt_secret(secret_key, encryption_key)
    masked_key = mask_secret(secret_key)
    updated = await db.update_channel_yookassa(
        session,
        channel,
        shop_id=shop_id,
        secret_key_enc=encrypted_key,
    )
    await state.clear()

    mode_badge = (
        " <i>(тестовый магазин)</i>"
        if account_info is not None and account_info.test
        else ""
    )
    notice = f"✅ <b>Ключи ЮKassa проверены и сохранены{mode_badge}!</b>"
    text = _render_yookassa_settings(
        updated,
        settings,
        masked_key_override=masked_key,
        notice=notice,
    )
    await message.answer(
        text,
        reply_markup=channel_yookassa_kb(updated),
        disable_web_page_preview=True,
    )


@router.message(ChannelYooKassaStates.waiting_for_secret_key)
async def process_yookassa_secret_key_invalid(message: Message) -> None:
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    await message.answer(
        "⚠️ Отправьте <b>secretKey</b> текстовым сообщением (оно будет сразу удалено).",
        reply_markup=cancel_fsm_kb(),
    )


@router.callback_query(OwnerChannelCB.filter(F.action == "yookassa_disconnect"))
async def cb_yookassa_disconnect(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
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
    if not await _require_platform_access(callback, session, user, settings, state=state):
        return

    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    updated = await db.update_channel_yookassa(
        session,
        channel,
        shop_id=None,
        secret_key_enc=None,
    )
    text = _render_yookassa_settings(
        updated,
        settings,
        notice="🗑 ЮKassa отключена. Оплата по СБП для этого канала больше недоступна.",
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=channel_yookassa_kb(updated),
        )
    await safe_answer_callback(callback, "ЮKassa отключена.")
