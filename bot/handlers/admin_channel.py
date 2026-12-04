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
    Message,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
)
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import Settings
from bot.database import requests as db
from bot.database.models import Channel, Tariff, User
from bot.keyboards import (
    GrantAccessActionCB,
    GrantAccessDaysCB,
    GrantAccessTariffCB,
    MenuCB,
    OwnerChannelCB,
    OwnerSubscribersCB,
    OwnerTariffCB,
    TariffDurationCB,
    cancel_fsm_kb,
    channel_card_kb,
    channel_connected_kb,
    channel_stats_kb,
    channel_subscribers_kb,
    grant_access_options_kb,
    invite_link_kb,
    main_menu_kb,
    my_channels_kb,
    tariff_card_kb,
    tariff_delete_confirm_kb,
    tariff_duration_kb,
)
from bot.states import (
    ConnectChannelStates,
    CreateTariffStates,
    EditChannelStates,
    EditTariffStates,
    GrantAccessStates,
)
from bot.utils import (
    build_channel_deeplink,
    escape_html,
    format_datetime,
    format_duration,
    format_tariff_prices,
    safe_answer_callback,
    safe_edit_text,
)

logger = logging.getLogger(__name__)

router = Router(name="admin_channel")

ALLOWED_TARIFF_DURATIONS = {0, 7, 30, 90}
MAX_TARIFF_NAME_LENGTH = 64
MIN_STARS_PRICE = 1
MAX_STARS_PRICE = 100_000
MIN_RUB_PRICE = 1
MAX_RUB_PRICE = 1_000_000
MAX_DESCRIPTION_LENGTH = 500
SUBSCRIBERS_PAGE_SIZE = 10
MAX_GRANT_DAYS = 3650
_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$")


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


def _main_menu_text(full_name: str) -> str:
    safe_name = escape_html(full_name)
    return (
        f"👋 Привет, <b>{safe_name}</b>!\n\n"
        "Это SaaS-платформа для монетизации закрытых Telegram-каналов и чатов "
        "с оплатой через <b>Telegram Stars (⭐)</b>.\n\n"
        "Выберите действие:"
    )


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
) -> tuple[str, list]:
    tariffs = await db.get_channel_tariffs(session, channel.id, active_only=False)
    active_subscribers = await db.count_active_subscribers(session, channel.id)
    resolved_username = await _get_cached_bot_username(bot, bot_username)
    deeplink = build_channel_deeplink(resolved_username, channel.id)

    status_text = "🟢 Активен" if channel.is_active else "⏸ Приостановлен"
    public_text = "Да (виден в каталоге)" if channel.is_public else "Нет (только по ссылке)"
    description_text = (
        escape_html(channel.description) if channel.description else "<i>Не указано</i>"
    )

    if tariffs:
        tariff_lines = []
        for tariff in tariffs:
            state_badge = "✅" if tariff.is_active else "⏸"
            duration = format_duration(tariff.duration_days)
            prices = format_tariff_prices(tariff.price_stars, tariff.price_rub)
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
) -> None:
    text, tariffs = await _render_channel_card(session, bot, channel)
    if prefix_notice:
        text = f"{prefix_notice}\n\n{text}"
    markup = channel_card_kb(channel, tariffs)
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
) -> tuple[str, bool]:
    sub_count = await db.count_tariff_subscriptions(session, tariff.id)
    pay_count = await db.count_tariff_payments(session, tariff.id)
    can_delete = sub_count == 0 and pay_count == 0

    status_text = (
        "✅ Активен (виден подписчикам)"
        if tariff.is_active
        else "⏸ Скрыт от новых подписчиков"
    )
    duration = format_duration(tariff.duration_days)
    stars_val = tariff.price_stars or 0
    rub_val = tariff.price_rub or 0
    stars_label = f"{stars_val} ⭐" if stars_val > 0 else "<i>отключено</i>"
    rub_label = f"{rub_val} ₽" if rub_val > 0 else "<i>отключено</i>"
    lines = [
        f"💳 <b>Тариф «{escape_html(tariff.name)}»</b>",
        f"📢 Канал: <b>{escape_html(channel.title)}</b>\n",
        f"⭐ Цена (Telegram Stars): <b>{stars_label}</b>",
        f"📱 Цена (СБП RUB): <b>{rub_label}</b>",
        f"📅 Срок доступа: <b>{duration}</b>",
        f"📌 Статус: {status_text}",
        f"👥 Записей о подписках: <b>{sub_count}</b>",
    ]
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
) -> None:
    text, can_delete = await _render_tariff_card(session, channel, tariff)
    if prefix_notice:
        text = f"{prefix_notice}\n\n{text}"
    markup = tariff_card_kb(channel.id, tariff, can_delete=can_delete)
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
        "Перешлите любое сообщение из нужного канала или отправьте числовой ID "
        "чата (например, <code>-1001234567890</code>)."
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
    root_admin_ids = settings.ADMIN_IDS if settings is not None else []
    is_admin = await db.is_user_admin(session, user.telegram_id, root_admin_ids)
    await message.answer(
        _main_menu_text(user.full_name),
        reply_markup=main_menu_kb(is_admin=is_admin),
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
    root_admin_ids = settings.ADMIN_IDS if settings is not None else []
    is_admin = await db.is_user_admin(session, user.telegram_id, root_admin_ids)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _main_menu_text(user.full_name),
            reply_markup=main_menu_kb(is_admin=is_admin),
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
        if isinstance(channel_id, int):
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
                        )
                        await safe_answer_callback(callback, "Действие отменено.")
                        return

                await _show_channel_card_message(
                    callback.message,
                    session,
                    bot,
                    channel,
                    edit=True,
                )
                await safe_answer_callback(callback, "Действие отменено.")
                return

        root_admin_ids = settings.ADMIN_IDS if settings is not None else []
        is_admin = await db.is_user_admin(session, user.telegram_id, root_admin_ids)
        await safe_edit_text(
            callback.message,
            _main_menu_text(user.full_name),
            reply_markup=main_menu_kb(is_admin=is_admin),
        )
    await safe_answer_callback(callback, "Действие отменено.")


# ---------------------------------------------------------------------------
# Scenario A.2: Connect channel (FSM)
# ---------------------------------------------------------------------------


@router.callback_query(MenuCB.filter(F.action == "connect_channel"))
async def cb_start_connect_channel(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    bot_username: str | None = None,
) -> None:
    resolved_username = await _get_cached_bot_username(bot, bot_username)
    bot_mention = f"@{resolved_username}" if resolved_username else "этого бота"

    await state.set_state(ConnectChannelStates.waiting_for_channel)
    text = (
        "➕ <b>Подключение закрытого канала или чата</b>\n\n"
        f"1. Добавьте <b>{escape_html(bot_mention)}</b> в ваш канал/чат как администратора.\n"
        "2. Выдайте боту права:\n"
        "   • <b>Приглашение пользователей</b> (<code>can_invite_users</code>)\n"
        "   • <b>Удаление / блокировка пользователей</b> (<code>can_restrict_members</code>)\n"
        "3. Перешлите сюда любое сообщение из канала\n"
        "   <i>(для закрытого чата можно отправить его ID, например <code>-1001234567890</code>)</i>."
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(ConnectChannelStates.waiting_for_channel)
async def process_connect_channel(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    if message.from_user is None:
        return

    target, error_hint = _extract_chat_target(message)
    if target is None:
        await message.answer(
            error_hint or "⚠️ Перешлите сообщение из канала или укажите ID чата.",
            reply_markup=cancel_fsm_kb(),
        )
        return

    try:
        chat = await bot.get_chat(target)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.warning("get_chat failed for target=%s: %s", target, exc)
        await message.answer(
            "❌ Не удалось получить доступ к каналу/чату.\n"
            "Убедитесь, что бот добавлен в него как администратор, и попробуйте снова.",
            reply_markup=cancel_fsm_kb(),
        )
        return
    except TelegramAPIError as exc:
        logger.error("Unexpected Telegram API error during get_chat(%s): %s", target, exc)
        await message.answer(
            "❌ Временная ошибка Telegram API. Попробуйте ещё раз чуть позже.",
            reply_markup=cancel_fsm_kb(),
        )
        return

    if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP, ChatType.GROUP):
        await message.answer(
            "❌ Можно подключать только каналы, группы и супергруппы.",
            reply_markup=cancel_fsm_kb(),
        )
        return

    # Verify bot is administrator with required rights
    try:
        bot_member = await bot.get_chat_member(chat_id=chat.id, user_id=bot.id)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logger.warning("get_chat_member(bot) failed for chat=%s: %s", chat.id, exc)
        await message.answer(
            "❌ Бот не состоит в этом канале/чате или не имеет прав администратора.\n"
            "Добавьте бота в администраторы и отправьте сообщение снова.",
            reply_markup=cancel_fsm_kb(),
        )
        return

    if not isinstance(bot_member, ChatMemberAdministrator):
        await message.answer(
            "❌ Бот не является администратором в этом канале/чате.\n"
            "Назначьте бота администратором с правами приглашения и удаления "
            "пользователей, затем попробуйте снова.",
            reply_markup=cancel_fsm_kb(),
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
            "После выдачи прав снова перешлите сообщение из канала.",
            reply_markup=cancel_fsm_kb(),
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
            reply_markup=cancel_fsm_kb(),
        )
        return

    if not isinstance(user_member, (ChatMemberOwner, ChatMemberAdministrator)):
        await message.answer(
            "❌ Подключить канал может только его владелец или администратор.",
            reply_markup=cancel_fsm_kb(),
        )
        return

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )

    chat_title = chat.title or f"Канал {chat.id}"
    existing = await db.get_channel_by_tg_id(session, chat.id)

    if existing is not None:
        if existing.owner_id != user.id:
            await message.answer(
                "❌ Этот канал/чат уже подключён другим владельцем.",
                reply_markup=cancel_fsm_kb(),
            )
            return

        updated = await db.update_channel(
            session,
            existing,
            title=chat_title,
            is_active=True,
        )
        await state.clear()
        await _show_channel_card_message(
            message,
            session,
            bot,
            updated,
            edit=False,
            prefix_notice="ℹ️ Этот канал уже был подключён. Данные и права успешно обновлены!",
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
        f"✅ Канал <b>{escape_html(channel.title)}</b> успешно подключён!\n\n"
        "Теперь создайте первый тариф, чтобы подписчики могли оплачивать доступ "
        "через Telegram Stars.",
        reply_markup=channel_connected_kb(channel.id),
    )


# ---------------------------------------------------------------------------
# Scenario A.3: My channels, Channel card, Stats, Description, Tariffs
# ---------------------------------------------------------------------------


@router.callback_query(MenuCB.filter(F.action == "my_channels"))
async def cb_my_channels(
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
) -> None:
    await state.clear()
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback)


@router.callback_query(OwnerChannelCB.filter(F.action == "toggle_public"))
async def cb_toggle_channel_public(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    bot: Bot,
    session: AsyncSession,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback, notice)


@router.callback_query(OwnerChannelCB.filter(F.action == "toggle_active"))
async def cb_toggle_channel_active(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    bot: Bot,
    session: AsyncSession,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback, status_notice)


@router.callback_query(OwnerTariffCB.filter(F.action == "toggle"))
async def cb_toggle_tariff(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    bot: Bot,
    session: AsyncSession,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback, notice)


@router.callback_query(OwnerChannelCB.filter(F.action == "stats"))
async def cb_channel_stats(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    stats = await db.get_channel_stats(session, channel.id)

    if stats.tariffs:
        tariff_lines = []
        for item in stats.tariffs:
            badge = "✅" if item.is_active else "⏸"
            prices = format_tariff_prices(item.price_stars, item.price_rub)
            tariff_lines.append(
                f"  {badge} <b>{escape_html(item.name)}</b> "
                f"({prices} / {format_duration(item.duration_days)}): "
                f"активных <b>{item.active_subscribers}</b>, всего <b>{item.total_subscriptions}</b>"
            )
        tariffs_section = "\n".join(tariff_lines)
    else:
        tariffs_section = "  <i>Тарифы ещё не созданы</i>"

    text = (
        f"📊 <b>Статистика канала «{escape_html(channel.title)}»</b>\n\n"
        f"💰 <b>Выручка:</b>\n"
        f"  • За всё время: <b>{stats.total_revenue_stars} ⭐</b> · <b>{stats.total_revenue_rub} ₽</b>\n"
        f"  • За последние 30 дней: <b>{stats.revenue_30d_stars} ⭐</b> · <b>{stats.revenue_30d_rub} ₽</b>\n\n"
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
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
) -> None:
    if message.from_user is None or message.text is None:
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
    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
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
    )


@router.message(EditChannelStates.waiting_for_description)
async def process_edit_description_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Пожалуйста, отправьте текстовое описание или <code>-</code> для очистки.",
        reply_markup=cancel_fsm_kb(),
    )


# ---------------------------------------------------------------------------
# Create tariff (FSM): Name -> Price in Stars -> Duration
# ---------------------------------------------------------------------------


@router.callback_query(OwnerChannelCB.filter(F.action == "add_tariff"))
async def cb_start_add_tariff(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    await state.set_state(CreateTariffStates.waiting_for_name)
    await state.update_data(channel_id=channel.id)

    text = (
        f"➕ <b>Новый тариф для «{escape_html(channel.title)}»</b>\n\n"
        "Шаг 1 из 3. Введите <b>название тарифа</b>\n"
        "<i>Например: «1 месяц», «Квартал VIP», «Доступ навсегда»</i>"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(CreateTariffStates.waiting_for_name, F.text)
async def process_tariff_name(message: Message, state: FSMContext) -> None:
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

    await state.update_data(tariff_name=name)
    await state.set_state(CreateTariffStates.waiting_for_price)
    await message.answer(
        f"Тариф: <b>{escape_html(name)}</b>\n\n"
        "Шаг 2 из 4. Введите <b>стоимость в Telegram Stars (⭐)</b> — целое число "
        f"от {MIN_STARS_PRICE} до {MAX_STARS_PRICE}.\n"
        "<i>Отправьте <code>0</code> или <code>-</code>, если хотите отключить оплату Stars для этого тарифа:</i>",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(CreateTariffStates.waiting_for_name)
async def process_tariff_name_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Введите текстовое название тарифа.",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(CreateTariffStates.waiting_for_price, F.text)
async def process_tariff_price(message: Message, state: FSMContext) -> None:
    if message.text is None:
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
async def process_tariff_price_rub(message: Message, state: FSMContext) -> None:
    if message.text is None:
        return

    price_rub = _parse_optional_price(
        message.text,
        min_price=MIN_RUB_PRICE,
        max_price=MAX_RUB_PRICE,
    )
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
    price_stars = int(data.get("price_stars", 0))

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
        "Шаг 4 из 4. Выберите <b>срок действия доступа</b>:",
        reply_markup=tariff_duration_kb(),
    )


@router.message(CreateTariffStates.waiting_for_price_rub)
async def process_tariff_price_rub_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Введите цену в рублях целым числом (например, <code>290</code>) "
        "или <code>0</code> / <code>-</code> для отключения.",
        reply_markup=cancel_fsm_kb(),
    )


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
) -> None:
    if callback_data.days not in ALLOWED_TARIFF_DURATIONS:
        await safe_answer_callback(callback, "Недопустимый срок действия.", show_alert=True)
        return

    data = await state.get_data()
    channel_id = data.get("channel_id")
    tariff_name = data.get("tariff_name")
    price_stars = data.get("price_stars")
    price_rub = data.get("price_rub", 0)
    await state.clear()

    if not (
        isinstance(channel_id, int)
        and isinstance(tariff_name, str)
        and isinstance(price_stars, int)
        and isinstance(price_rub, int)
        and (price_stars > 0 or price_rub > 0)
    ):
        await safe_answer_callback(
            callback,
            "Сессия создания тарифа устарела. Начните заново.",
            show_alert=True,
        )
        return

    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
    channel = await db.get_owner_channel(session, channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    tariff = await db.create_tariff(
        session,
        channel_id=channel.id,
        name=tariff_name,
        price_stars=price_stars,
        price_rub=price_rub,
        duration_days=callback_data.days,
    )

    prices_label = format_tariff_prices(tariff.price_stars, tariff.price_rub)
    notice = (
        f"✅ Тариф <b>{escape_html(tariff.name)}</b> "
        f"({prices_label} / {format_duration(tariff.duration_days)}) успешно добавлен!"
    )
    if isinstance(callback.message, Message):
        await _show_channel_card_message(
            callback.message,
            session,
            bot,
            channel,
            edit=True,
            prefix_notice=notice,
        )
    await safe_answer_callback(callback, "Тариф создан!")


@router.message(CreateTariffStates.waiting_for_duration)
async def process_tariff_duration_text_fallback(message: Message) -> None:
    await message.answer(
        "⚠️ Выберите срок действия с помощью кнопок ниже:",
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
) -> None:
    await state.clear()
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback)


@router.callback_query(OwnerTariffCB.filter(F.action == "toggle_card"))
async def cb_toggle_tariff_in_card(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback, notice)


@router.callback_query(OwnerTariffCB.filter(F.action == "edit_name"))
async def cb_start_edit_tariff_name(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
) -> None:
    if message.from_user is None or message.text is None:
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

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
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
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
) -> None:
    if message.from_user is None or message.text is None:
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

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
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
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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

    text = (
        f"₽ <b>Редактирование цены СБП тарифа «{escape_html(tariff.name)}»</b>\n\n"
        f"Текущая цена: <b>{tariff.price_rub or 0} ₽</b>\n"
        f"Введите новую стоимость в рублях — целое число от "
        f"<b>{MIN_RUB_PRICE}</b> до <b>{MAX_RUB_PRICE}</b> "
        "(или <code>0</code> / <code>-</code> для отключения):"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(EditTariffStates.waiting_for_price_rub, F.text)
async def process_edit_tariff_price_rub(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    if message.from_user is None or message.text is None:
        return

    new_price_rub = _parse_optional_price(
        message.text,
        min_price=MIN_RUB_PRICE,
        max_price=MAX_RUB_PRICE,
    )
    if new_price_rub is None:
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

    user = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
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

    if new_price_rub <= 0 and (tariff.price_stars or 0) <= 0:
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
    )


@router.message(EditTariffStates.waiting_for_price_rub)
async def process_edit_tariff_price_rub_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Введите цену в рублях целым числом (например, <code>290</code>) "
        "или <code>0</code> / <code>-</code> для отключения.",
        reply_markup=cancel_fsm_kb(),
    )


@router.callback_query(OwnerTariffCB.filter(F.action == "delete"))
async def cb_request_delete_tariff(
    callback: CallbackQuery,
    callback_data: OwnerTariffCB,
    session: AsyncSession,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
            )
        await safe_answer_callback(
            callback,
            "По этому тарифу уже есть подписки — удалить его нельзя. Вы можете только скрыть его.",
            show_alert=True,
        )
        return

    text = (
        f"🗑 <b>Удаление тарифа «{escape_html(tariff.name)}»</b>\n\n"
        f"Цена: <b>{tariff.price_stars} ⭐</b> · Срок: <b>{format_duration(tariff.duration_days)}</b>\n\n"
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
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        if isinstance(callback.message, Message):
            await _show_channel_card_message(
                callback.message,
                session,
                bot,
                channel,
                edit=True,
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
        )
    await safe_answer_callback(callback, "Тариф удалён.")


# ---------------------------------------------------------------------------
# Active subscribers pagination (10 per page)
# ---------------------------------------------------------------------------


@router.callback_query(OwnerSubscribersCB.filter())
async def cb_channel_subscribers(
    callback: CallbackQuery,
    callback_data: OwnerSubscribersCB,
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
    channel = await db.get_owner_channel(session, callback_data.channel_id, user.id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    subscriptions, total, current_page = await db.get_channel_active_subscribers_page(
        session,
        channel.id,
        page=callback_data.page,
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
        text = "\n".join(lines)

    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=channel_subscribers_kb(
                channel.id,
                page=current_page,
                total_pages=total_pages,
            ),
        )
    await safe_answer_callback(callback)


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

    active_match = next(
        (item for item in tariffs if item.is_active and item.duration_days == duration_days),
        None,
    )
    if active_match is not None:
        return active_match

    any_match = next((item for item in tariffs if item.duration_days == duration_days), None)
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
    )


@router.callback_query(OwnerChannelCB.filter(F.action == "grant_access"))
async def cb_start_grant_access(
    callback: CallbackQuery,
    callback_data: OwnerChannelCB,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    user = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        reply_markup=grant_access_options_kb(channel.id, tariffs),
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
) -> None:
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

    owner = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback, "Доступ выдан!")


@router.callback_query(GrantAccessDaysCB.filter())
async def cb_grant_access_by_days(
    callback: CallbackQuery,
    callback_data: GrantAccessDaysCB,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
) -> None:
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

    owner = await db.upsert_user(
        session,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        full_name=callback.from_user.full_name,
    )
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
        )
    await safe_answer_callback(callback, "Доступ выдан!")


@router.callback_query(GrantAccessActionCB.filter(F.action == "custom_days"))
async def cb_grant_access_custom_days(
    callback: CallbackQuery,
    callback_data: GrantAccessActionCB,
    session: AsyncSession,
    state: FSMContext,
) -> None:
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
) -> None:
    if message.from_user is None or message.text is None:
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

    owner = await db.upsert_user(
        session,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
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
