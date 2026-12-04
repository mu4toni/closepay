from __future__ import annotations

import logging
import re

from aiogram import Bot, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.config import Settings
from bot.database import requests as db
from bot.database.models import User
from bot.keyboards import (
    MenuCB,
    SuperAdminCB,
    cancel_fsm_kb,
    super_admin_admins_kb,
    super_admin_channels_kb,
    super_admin_kb,
    super_admin_stats_kb,
)
from bot.services import SubscriptionCheckResult, check_subscriptions
from bot.states import AdminManageStates
from bot.utils import escape_html, safe_answer_callback, safe_edit_text

logger = logging.getLogger(__name__)

router = Router(name="super_admin")

CHANNELS_PAGE_SIZE = 20
_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$")


def _get_root_admin_ids(settings: Settings | None) -> list[int]:
    return list(settings.ADMIN_IDS) if settings is not None else []


def _is_root_admin(user_id: int | None, settings: Settings | None) -> bool:
    if user_id is None or settings is None:
        return False
    return user_id in settings.ADMIN_IDS


async def _has_admin_access(
    session: AsyncSession,
    user_id: int | None,
    settings: Settings | None,
) -> bool:
    if user_id is None:
        return False
    return await db.is_user_admin(session, user_id, _get_root_admin_ids(settings))


def _format_admin_user_line(user: User, *, is_root: bool) -> str:
    root_badge = " <b>[Root]</b>" if is_root else ""
    safe_name = escape_html(user.full_name)
    if user.username:
        identity = f"@{escape_html(user.username)} ({safe_name})"
    else:
        identity = safe_name
    return f"• {identity} — <code>{user.telegram_id}</code>{root_badge}"


def _render_admin_home(
    *,
    is_root: bool,
    check_result: SubscriptionCheckResult | None = None,
    notice: str | None = None,
) -> str:
    role_label = "Root-суперадмин" if is_root else "Администратор"
    lines = [
        "🛡 <b>Панель супер-админа</b>",
        f"Уровень доступа: <b>{role_label}</b>\n",
        "Выберите раздел для управления платформой:",
    ]
    if check_result is not None:
        lines.extend(
            [
                "\n🔄 <b>Результат проверки подписок:</b>",
                f"• Время (UTC): <code>{escape_html(check_result.checked_at_utc)}</code>",
                f"• Истёкших найдено / обработано: "
                f"<b>{check_result.expired_found}</b> / <b>{check_result.expired_processed}</b>",
                f"• Напоминаний (3 дня) найдено / отправлено: "
                f"<b>{check_result.reminders_found}</b> / <b>{check_result.reminders_sent}</b>",
                f"• Ошибок: <b>{check_result.errors}</b>",
            ]
        )
    if notice:
        lines.append(f"\n{notice}")
    return "\n".join(lines)


def _render_platform_stats(stats: dict[str, int]) -> str:
    return (
        "📊 <b>Статистика платформы</b>\n\n"
        f"👤 Всего пользователей: <b>{stats['total_users']}</b>\n"
        f"📢 Каналов всего: <b>{stats['total_channels']}</b> "
        f"(активных: <b>{stats['active_channels']}</b>)\n"
        f"🟢 Активных подписок: <b>{stats['active_subscriptions']}</b>\n"
        f"🚫 Истёкших подписок: <b>{stats['expired_subscriptions']}</b>\n\n"
        f"💰 <b>Выручка (всего):</b> "
        f"<b>{stats['total_revenue_stars']} ⭐</b> · <b>{stats['total_revenue_rub']} ₽</b>\n"
        f"📅 <b>Выручка (30 дней):</b> "
        f"<b>{stats['revenue_30d_stars']} ⭐</b> · <b>{stats['revenue_30d_rub']} ₽</b>"
    )


async def _render_channels_view(
    session: AsyncSession,
    *,
    offset: int = 0,
) -> tuple[str, list, int, int]:
    safe_offset = max(0, offset)
    total_count = await db.count_all_channels(session)
    if total_count > 0 and safe_offset >= total_count:
        safe_offset = max(0, ((total_count - 1) // CHANNELS_PAGE_SIZE) * CHANNELS_PAGE_SIZE)

    channels = await db.get_all_channels(
        session,
        limit=CHANNELS_PAGE_SIZE,
        offset=safe_offset,
    )

    if total_count == 0:
        text = "📢 <b>Каналы платформы</b>\n\nНа платформе пока нет подключённых каналов."
    else:
        current_page = (safe_offset // CHANNELS_PAGE_SIZE) + 1
        total_pages = max(1, (total_count + CHANNELS_PAGE_SIZE - 1) // CHANNELS_PAGE_SIZE)
        lines = [
            f"📢 <b>Каналы платформы</b> (всего: <b>{total_count}</b>, "
            f"стр. <b>{current_page}/{total_pages}</b>)\n"
        ]
        for idx, ch in enumerate(channels, start=safe_offset + 1):
            status_icon = "🟢" if ch.is_active else "⏸"
            if ch.owner is not None:
                owner_label = (
                    f"@{escape_html(ch.owner.username)}"
                    if ch.owner.username
                    else f"{escape_html(ch.owner.full_name)} (<code>{ch.owner.telegram_id}</code>)"
                )
            else:
                owner_label = f"User #{ch.owner_id}"
            lines.append(
                f"{idx}. {status_icon} <b>{escape_html(ch.title)}</b> "
                f"(<code>#{ch.id}</code>)\n"
                f"    👤 Владелец: {owner_label}"
            )
        lines.append("\nНажмите на канал ниже, чтобы приостановить или включить его:")
        text = "\n".join(lines)

    return text, channels, safe_offset, total_count


async def _render_admins_view(
    session: AsyncSession,
    settings: Settings | None,
    *,
    notice: str | None = None,
) -> tuple[str, list[User], list[int]]:
    root_ids = _get_root_admin_ids(settings)
    root_set = set(root_ids)
    admins = await db.get_admin_users(session, root_ids)
    seen_tg_ids = {item.telegram_id for item in admins}

    lines = ["👮 <b>Администраторы платформы</b>\n"]
    if notice:
        lines.append(f"{notice}\n")

    for admin_user in admins:
        lines.append(
            _format_admin_user_line(
                admin_user,
                is_root=admin_user.telegram_id in root_set,
            )
        )

    for root_id in root_ids:
        if root_id not in seen_tg_ids:
            lines.append(f"• <code>{root_id}</code> <i>(не запускал бота)</i> <b>[Root]</b>")

    lines.append(
        "\n<i>Root-админы задаются в ADMIN_IDS и не могут быть удалены из бота.</i>"
    )
    return "\n".join(lines), admins, root_ids


# ---------------------------------------------------------------------------
# Entry points: /admin and MenuCB(action="admin_panel")
# ---------------------------------------------------------------------------


@router.message(Command("admin"))
async def cmd_super_admin(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        return

    await state.clear()
    is_root = _is_root_admin(message.from_user.id, settings)
    await message.answer(
        _render_admin_home(is_root=is_root),
        reply_markup=super_admin_kb(is_root=is_root),
    )


@router.callback_query(MenuCB.filter(F.action == "admin_panel"))
async def cb_admin_panel(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    is_root = _is_root_admin(callback.from_user.id, settings)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_admin_home(is_root=is_root),
            reply_markup=super_admin_kb(is_root=is_root),
        )
    await safe_answer_callback(callback)


# ---------------------------------------------------------------------------
# 1. Platform statistics
# ---------------------------------------------------------------------------


@router.callback_query(SuperAdminCB.filter(F.action == "stats"))
async def cb_super_admin_stats(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    stats = await db.get_platform_stats(session)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_platform_stats(stats),
            reply_markup=super_admin_stats_kb(),
        )
    await safe_answer_callback(callback)


# ---------------------------------------------------------------------------
# 2. Platform channels list & toggle
# ---------------------------------------------------------------------------


@router.callback_query(SuperAdminCB.filter(F.action == "channels"))
async def cb_super_admin_channels(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    text, channels, safe_offset, total_count = await _render_channels_view(
        session,
        offset=callback_data.target_id,
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=super_admin_channels_kb(
                channels,
                offset=safe_offset,
                total_count=total_count,
                page_size=CHANNELS_PAGE_SIZE,
            ),
        )
    await safe_answer_callback(callback)


@router.callback_query(SuperAdminCB.filter(F.action == "toggle_channel"))
async def cb_super_admin_toggle_channel(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    channel = await db.get_channel_by_id(session, callback_data.target_id)
    if channel is None:
        await safe_answer_callback(callback, "Канал не найден.", show_alert=True)
        return

    updated = await db.update_channel(session, channel, is_active=not channel.is_active)
    notice = (
        f"Канал «{updated.title}» включён."
        if updated.is_active
        else f"Канал «{updated.title}» приостановлен."
    )

    text, channels, safe_offset, total_count = await _render_channels_view(session, offset=0)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=super_admin_channels_kb(
                channels,
                offset=safe_offset,
                total_count=total_count,
                page_size=CHANNELS_PAGE_SIZE,
            ),
        )
    await safe_answer_callback(callback, notice)


# ---------------------------------------------------------------------------
# 3. Admin management (root super-admins from ADMIN_IDS only)
# ---------------------------------------------------------------------------


@router.callback_query(SuperAdminCB.filter(F.action == "admins"))
async def cb_super_admin_admins(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not _is_root_admin(callback.from_user.id, settings):
        await safe_answer_callback(
            callback,
            "⛔ Управление админами доступно только Root-суперадминам.",
            show_alert=True,
        )
        return

    await state.clear()
    text, admins, root_ids = await _render_admins_view(session, settings)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=super_admin_admins_kb(admins, root_ids),
        )
    await safe_answer_callback(callback)


@router.callback_query(SuperAdminCB.filter(F.action == "add_admin"))
async def cb_super_admin_add_admin(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not _is_root_admin(callback.from_user.id, settings):
        await safe_answer_callback(
            callback,
            "⛔ Управление админами доступно только Root-суперадминам.",
            show_alert=True,
        )
        return

    await state.set_state(AdminManageStates.waiting_for_admin_identifier)
    text = (
        "👮 <b>Добавление администратора</b>\n\n"
        "Введите <b>Telegram ID</b> (например, <code>123456789</code>) "
        "или <b>@username</b> пользователя.\n\n"
        "<i>Пользователь должен предварительно запустить бота командой /start.</i>"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.callback_query(
    StateFilter(AdminManageStates.waiting_for_admin_identifier),
    MenuCB.filter(F.action == "cancel"),
)
async def cb_cancel_admin_add(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    await state.clear()
    if not _is_root_admin(callback.from_user.id, settings):
        await safe_answer_callback(callback, "Действие отменено.")
        return

    text, admins, root_ids = await _render_admins_view(session, settings)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=super_admin_admins_kb(admins, root_ids),
        )
    await safe_answer_callback(callback, "Действие отменено.")


@router.message(AdminManageStates.waiting_for_admin_identifier, F.text)
async def process_add_admin_identifier(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not _is_root_admin(message.from_user.id, settings):
        await state.clear()
        return

    raw_input = message.text.strip()
    is_valid_id = raw_input.isdigit() and int(raw_input) > 0
    is_valid_username = bool(_USERNAME_RE.fullmatch(raw_input))

    if not is_valid_id and not is_valid_username:
        await message.answer(
            "❌ Некорректный формат.\n"
            "Отправьте числовой <b>Telegram ID</b> (например, <code>123456789</code>) "
            "или <b>@username</b> (например, <code>@username</code>):",
            reply_markup=cancel_fsm_kb(),
        )
        return

    updated_user = await db.set_user_admin_status(session, raw_input, True)
    if updated_user is None:
        await message.answer(
            f"❌ Пользователь <b>{escape_html(raw_input)}</b> не найден в базе бота.\n\n"
            "Попросите его сначала запустить бота командой <code>/start</code>, "
            "а затем отправьте его Telegram ID или @username снова:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.clear()
    notice = (
        f"✅ Пользователь <b>{escape_html(updated_user.full_name)}</b> "
        f"(<code>{updated_user.telegram_id}</code>) назначен администратором."
    )
    text, admins, root_ids = await _render_admins_view(session, settings, notice=notice)
    await message.answer(
        text,
        reply_markup=super_admin_admins_kb(admins, root_ids),
    )


@router.message(AdminManageStates.waiting_for_admin_identifier)
async def process_add_admin_identifier_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Отправьте числовой <b>Telegram ID</b> или <b>@username</b> пользователя текстом.",
        reply_markup=cancel_fsm_kb(),
    )


@router.callback_query(SuperAdminCB.filter(F.action == "remove_admin"))
async def cb_super_admin_remove_admin(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    if not _is_root_admin(callback.from_user.id, settings):
        await safe_answer_callback(
            callback,
            "⛔ Управление админами доступно только Root-суперадминам.",
            show_alert=True,
        )
        return

    target_tg_id = callback_data.target_id
    if target_tg_id in _get_root_admin_ids(settings):
        await safe_answer_callback(
            callback,
            "⛔ Root-админа из ADMIN_IDS нельзя удалить из бота.",
            show_alert=True,
        )
        return

    updated_user = await db.set_user_admin_status(session, str(target_tg_id), False)
    if updated_user is None:
        await safe_answer_callback(callback, "Пользователь не найден.", show_alert=True)
        return

    notice = (
        f"🗑 Права администратора сняты с <b>{escape_html(updated_user.full_name)}</b> "
        f"(<code>{updated_user.telegram_id}</code>)."
    )
    text, admins, root_ids = await _render_admins_view(session, settings, notice=notice)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=super_admin_admins_kb(admins, root_ids),
        )
    await safe_answer_callback(callback, "Права сняты.")


# ---------------------------------------------------------------------------
# 4. Manual subscription audit check
# ---------------------------------------------------------------------------


@router.callback_query(SuperAdminCB.filter(F.action == "run_check"))
async def cb_super_admin_run_check(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await safe_answer_callback(callback, "⏳ Запускаю проверку подписок...")
    is_root = _is_root_admin(callback.from_user.id, settings)

    try:
        result = await check_subscriptions(
            bot=bot,
            session_maker=session_maker,
        )
    except Exception as exc:
        logger.exception("Manual subscription check failed (admin=%s): %s", callback.from_user.id, exc)
        if isinstance(callback.message, Message):
            error_notice = (
                "⚠️ <b>Ошибка при запуске проверки подписок:</b> "
                f"<code>{escape_html(type(exc).__name__)}</code>"
            )
            await safe_edit_text(
                callback.message,
                _render_admin_home(is_root=is_root, notice=error_notice),
                reply_markup=super_admin_kb(is_root=is_root),
            )
        return

    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_admin_home(is_root=is_root, check_result=result),
            reply_markup=super_admin_kb(is_root=is_root),
        )
