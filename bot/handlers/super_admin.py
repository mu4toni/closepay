from __future__ import annotations

import logging
import re

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.config import Settings
from bot.database import requests as db
from bot.database.models import PlatformSubscription, PlatformTariff, SubscriptionStatus, User
from bot.keyboards import (
    MenuCB,
    RevokePlatformSubCB,
    SuperAdminCB,
    TariffDurationCB,
    cancel_fsm_kb,
    renew_platform_access_kb,
    super_admin_admins_kb,
    super_admin_channels_kb,
    super_admin_kb,
    super_admin_revoke_platform_confirm_kb,
    super_admin_saas_owners_kb,
    super_admin_saas_tariff_card_kb,
    super_admin_saas_tariffs_kb,
    super_admin_stats_kb,
    tariff_duration_kb,
)
from bot.services import SubscriptionCheckResult, check_subscriptions
from bot.states import (
    AdminManageStates,
    PlatformGrantAccessStates,
    PlatformRevokeAccessStates,
    PlatformTariffCreateStates,
    PlatformTariffEditStates,
)
from bot.utils import (
    escape_html,
    format_datetime,
    format_duration,
    format_tariff_prices,
    parse_duration_input,
    safe_answer_callback,
    safe_edit_text,
    utcnow,
)

logger = logging.getLogger(__name__)

router = Router(name="super_admin")

CHANNELS_PAGE_SIZE = 20
OWNERS_PAGE_SIZE = 10
MAX_SAAS_TARIFF_NAME_LENGTH = 128
MIN_SAAS_RUB_PRICE = 1
MAX_SAAS_RUB_PRICE = 1_000_000
MIN_SAAS_STARS_PRICE = 1
MAX_SAAS_STARS_PRICE = 100_000
MAX_SAAS_DURATION_DAYS = 3650
_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$")
_SAAS_DURATION_INPUT_HINT = (
    "Выберите быстрый вариант кнопкой ниже или отправьте срок текстом в формате:\n"
    "<code>00м 00д 00м</code> — например, <code>1 10 10</code> (1 месяц, 10 дней, 10 минут), "
    "<code>0 0 15</code> (15 минут) или <code>0</code> (навсегда)."
)
_SAAS_DURATION_INVALID_HINT = (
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
                f"• Каналы — истёкших найдено / обработано: "
                f"<b>{check_result.expired_found}</b> / <b>{check_result.expired_processed}</b>",
                f"• Каналы — напоминаний (3 дня): "
                f"<b>{check_result.reminders_found}</b> / <b>{check_result.reminders_sent}</b>",
                f"• SaaS-доступ — истёкших найдено / обработано: "
                f"<b>{check_result.platform_expired_found}</b> / "
                f"<b>{check_result.platform_expired_processed}</b> "
                f"(каналов приостановлено: <b>{check_result.platform_channels_paused}</b>)",
                f"• SaaS-доступ — напоминаний (3 дня): "
                f"<b>{check_result.platform_reminders_found}</b> / "
                f"<b>{check_result.platform_reminders_sent}</b>",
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
        f"🟢 Активных подписок на каналы: <b>{stats['active_subscriptions']}</b>\n"
        f"🚫 Истёкших подписок на каналы: <b>{stats['expired_subscriptions']}</b>\n"
        f"💼 Активных подписок на бот (SaaS): <b>{stats.get('active_platform_subscriptions', 0)}</b>\n\n"
        f"💼 <b>Выручка платформы (SaaS — доступ к боту):</b>\n"
        f"  • За всё время: <b>{stats.get('platform_revenue_rub', 0)} ₽</b> · "
        f"<b>{stats.get('platform_revenue_stars', 0)} ⭐</b>\n"
        f"  • За 30 дней: <b>{stats.get('platform_revenue_30d_rub', 0)} ₽</b> · "
        f"<b>{stats.get('platform_revenue_30d_stars', 0)} ⭐</b>\n\n"
        f"💰 <b>Общий оборот платформы (все платежи):</b>\n"
        f"  • За всё время: <b>{stats['total_revenue_rub']} ₽</b> · "
        f"<b>{stats['total_revenue_stars']} ⭐</b>\n"
        f"  • За 30 дней: <b>{stats['revenue_30d_rub']} ₽</b> · "
        f"<b>{stats['revenue_30d_stars']} ⭐</b>"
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
            root_admin_ids=_get_root_admin_ids(settings),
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


# ---------------------------------------------------------------------------
# 5. Platform SaaS Tariffs & Manual Platform Access Grant
# ---------------------------------------------------------------------------


def _render_saas_tariffs_list(
    tariffs: list[PlatformTariff],
    *,
    notice: str | None = None,
) -> str:
    lines = ["💼 <b>Тарифы бота (SaaS — доступ для владельцев каналов)</b>\n"]
    if notice:
        lines.append(f"{notice}\n")

    if not tariffs:
        lines.append("<i>Тарифы доступа к боту пока не созданы.</i>")
    else:
        for tariff in tariffs:
            badge = "✅" if tariff.is_active else "⏸"
            prices = format_tariff_prices(tariff.price_stars, tariff.price_rub)
            duration = format_duration(tariff.effective_duration_minutes)
            lines.append(
                f"• {badge} <b>{escape_html(tariff.name)}</b> — {prices} ({duration})"
            )
        lines.append("\nНажмите на тариф ниже для редактирования или удаления:")
    return "\n".join(lines)


def _render_saas_tariff_card(
    tariff: PlatformTariff,
    *,
    notice: str | None = None,
) -> str:
    rub_val = tariff.price_rub or 0
    stars_val = tariff.price_stars or 0
    rub_label = f"{rub_val} ₽" if rub_val > 0 else "<i>отключено</i>"
    stars_label = f"{stars_val} ⭐" if stars_val > 0 else "<i>отключено</i>"
    status_label = "✅ Активен" if tariff.is_active else "⏸ Выключен"
    duration_label = format_duration(tariff.effective_duration_minutes)

    lines = []
    if notice:
        lines.append(f"{notice}\n")
    lines.extend(
        [
            f"💼 <b>SaaS-тариф «{escape_html(tariff.name)}»</b>\n",
            f"💰 Цена (СБП ₽): <b>{rub_label}</b>",
            f"⭐ Цена (Stars): <b>{stars_label}</b>",
            f"📅 Срок доступа: <b>{duration_label}</b>",
            f"📌 Статус: {status_label}",
        ]
    )
    if tariff.description:
        lines.append(f"\n📝 Описание:\n{escape_html(tariff.description)}")
    return "\n".join(lines)


@router.callback_query(SuperAdminCB.filter(F.action == "saas_tariffs"))
async def cb_saas_tariffs_list(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    tariffs = await db.get_platform_tariffs(session, active_only=False)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_saas_tariffs_list(tariffs),
            reply_markup=super_admin_saas_tariffs_kb(tariffs),
        )
    await safe_answer_callback(callback)


@router.callback_query(SuperAdminCB.filter(F.action == "saas_tariff_view"))
async def cb_saas_tariff_view(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    tariff = await db.get_platform_tariff_by_id(session, callback_data.target_id)
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_saas_tariff_card(tariff),
            reply_markup=super_admin_saas_tariff_card_kb(tariff),
        )
    await safe_answer_callback(callback)


@router.callback_query(
    StateFilter(
        PlatformTariffCreateStates.waiting_for_name,
        PlatformTariffCreateStates.waiting_for_price_rub,
        PlatformTariffCreateStates.waiting_for_price_stars,
        PlatformTariffCreateStates.waiting_for_duration,
        PlatformTariffEditStates.waiting_for_name,
        PlatformTariffEditStates.waiting_for_price_rub,
        PlatformTariffEditStates.waiting_for_price_stars,
        PlatformTariffEditStates.waiting_for_duration,
        PlatformGrantAccessStates.waiting_for_user,
        PlatformGrantAccessStates.waiting_for_days,
        PlatformRevokeAccessStates.waiting_for_user,
    ),
    MenuCB.filter(F.action == "cancel"),
)
async def cb_cancel_saas_fsm(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    data = await state.get_data()
    tariff_id = data.get("saas_tariff_id")
    return_to = data.get("saas_return_to")
    await state.clear()

    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "Действие отменено.")
        return

    if isinstance(callback.message, Message):
        if return_to == "owners":
            text, subs, safe_offset, total_count = await _render_saas_owners_view(
                session,
                offset=0,
            )
            await safe_edit_text(
                callback.message,
                text,
                reply_markup=super_admin_saas_owners_kb(
                    subs,
                    offset=safe_offset,
                    total_count=total_count,
                    page_size=OWNERS_PAGE_SIZE,
                ),
            )
            await safe_answer_callback(callback, "Действие отменено.")
            return

        if isinstance(tariff_id, int):
            tariff = await db.get_platform_tariff_by_id(session, tariff_id)
            if tariff is not None:
                await safe_edit_text(
                    callback.message,
                    _render_saas_tariff_card(tariff),
                    reply_markup=super_admin_saas_tariff_card_kb(tariff),
                )
                await safe_answer_callback(callback, "Действие отменено.")
                return

        tariffs = await db.get_platform_tariffs(session, active_only=False)
        await safe_edit_text(
            callback.message,
            _render_saas_tariffs_list(tariffs),
            reply_markup=super_admin_saas_tariffs_kb(tariffs),
        )
    await safe_answer_callback(callback, "Действие отменено.")


# --- Create PlatformTariff FSM ---


@router.callback_query(SuperAdminCB.filter(F.action == "saas_tariff_create"))
async def cb_saas_tariff_create_start(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    await state.set_state(PlatformTariffCreateStates.waiting_for_name)
    text = (
        "➕ <b>Новый тариф бота (SaaS)</b>\n\n"
        "Шаг 1 из 4. Введите <b>название тарифа</b>\n"
        "<i>Например: «1 месяц», «Квартал», «Год PRO», «Навсегда»</i>:"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(PlatformTariffCreateStates.waiting_for_name, F.text)
async def process_saas_create_name(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    name = message.text.strip()
    if not name or len(name) > MAX_SAAS_TARIFF_NAME_LENGTH:
        await message.answer(
            f"❌ Название должно содержать от 1 до {MAX_SAAS_TARIFF_NAME_LENGTH} символов:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.update_data(saas_name=name)
    await state.set_state(PlatformTariffCreateStates.waiting_for_price_rub)
    await message.answer(
        f"Тариф: <b>{escape_html(name)}</b>\n\n"
        f"Шаг 2 из 4. Введите <b>цену в рублях (₽)</b> от {MIN_SAAS_RUB_PRICE} до {MAX_SAAS_RUB_PRICE}\n"
        "<i>Отправьте <code>0</code> или <code>-</code>, чтобы отключить оплату в рублях:</i>",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(PlatformTariffCreateStates.waiting_for_price_rub, F.text)
async def process_saas_create_rub(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    price_rub = _parse_optional_price(
        message.text,
        min_price=MIN_SAAS_RUB_PRICE,
        max_price=MAX_SAAS_RUB_PRICE,
    )
    if price_rub is None:
        await message.answer(
            f"❌ Введите целое число от <b>{MIN_SAAS_RUB_PRICE}</b> до <b>{MAX_SAAS_RUB_PRICE}</b> ₽ "
            "(или <code>0</code> / <code>-</code>):",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    name = str(data.get("saas_name", ""))
    await state.update_data(saas_price_rub=price_rub)
    await state.set_state(PlatformTariffCreateStates.waiting_for_price_stars)

    rub_str = f"{price_rub} ₽" if price_rub > 0 else "отключено"
    hint = (
        "<i>Так как цена в ₽ отключена, цена в Stars должна быть больше 0.</i>"
        if price_rub == 0
        else "<i>Отправьте <code>0</code> или <code>-</code>, чтобы отключить Stars.</i>"
    )
    await message.answer(
        f"Тариф: <b>{escape_html(name)}</b>\n"
        f"Цена ₽: <b>{rub_str}</b>\n\n"
        f"Шаг 3 из 4. Введите <b>цену в Telegram Stars (⭐)</b> от {MIN_SAAS_STARS_PRICE} до {MAX_SAAS_STARS_PRICE}.\n"
        f"{hint}",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(PlatformTariffCreateStates.waiting_for_price_stars, F.text)
async def process_saas_create_stars(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    price_stars = _parse_optional_price(
        message.text,
        min_price=MIN_SAAS_STARS_PRICE,
        max_price=MAX_SAAS_STARS_PRICE,
    )
    if price_stars is None:
        await message.answer(
            f"❌ Введите целое число от <b>{MIN_SAAS_STARS_PRICE}</b> до <b>{MAX_SAAS_STARS_PRICE}</b> ⭐ "
            "(или <code>0</code> / <code>-</code>):",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    name = str(data.get("saas_name", ""))
    price_rub = int(data.get("saas_price_rub", 0))
    if price_rub <= 0 and price_stars <= 0:
        await message.answer(
            "❌ Хотя бы одна цена (в ₽ или в ⭐) должна быть больше 0. "
            f"Введите цену в Stars от <b>{MIN_SAAS_STARS_PRICE}</b> до <b>{MAX_SAAS_STARS_PRICE}</b>:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.update_data(saas_price_stars=price_stars)
    await state.set_state(PlatformTariffCreateStates.waiting_for_duration)
    prices = format_tariff_prices(price_stars, price_rub)
    await message.answer(
        f"Тариф: <b>{escape_html(name)}</b>\n"
        f"Стоимость: <b>{prices}</b>\n\n"
        f"Шаг 4 из 4. Укажите <b>срок доступа</b>.\n{_SAAS_DURATION_INPUT_HINT}",
        reply_markup=tariff_duration_kb(),
    )


async def _finalize_saas_create(
    *,
    target_message: Message | None,
    session: AsyncSession,
    state: FSMContext,
    duration_minutes: int,
    edit: bool,
) -> tuple[bool, str]:
    data = await state.get_data()
    name = str(data.get("saas_name", "")).strip()
    price_rub = int(data.get("saas_price_rub", 0))
    price_stars = int(data.get("saas_price_stars", 0))
    await state.clear()

    if not name or (price_rub <= 0 and price_stars <= 0):
        return False, "Сессия создания тарифа устарела. Начните заново."

    created = await db.create_platform_tariff(
        session,
        name=name,
        price_rub=price_rub if price_rub > 0 else None,
        price_stars=price_stars if price_stars > 0 else None,
        duration_minutes=duration_minutes,
    )
    tariffs = await db.get_platform_tariffs(session, active_only=False)
    notice = (
        f"✅ SaaS-тариф <b>{escape_html(created.name)}</b> "
        f"({format_tariff_prices(created.price_stars, created.price_rub)} / "
        f"{format_duration(created.effective_duration_minutes)}) создан."
    )
    if target_message is not None:
        text = _render_saas_tariffs_list(tariffs, notice=notice)
        markup = super_admin_saas_tariffs_kb(tariffs)
        if edit:
            await safe_edit_text(target_message, text, reply_markup=markup)
        else:
            await target_message.answer(text, reply_markup=markup)
    return True, "SaaS-тариф создан!"


@router.callback_query(
    PlatformTariffCreateStates.waiting_for_duration,
    TariffDurationCB.filter(),
)
async def process_saas_create_duration_cb(
    callback: CallbackQuery,
    callback_data: TariffDurationCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await state.clear()
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    if callback_data.minutes < 0:
        await safe_answer_callback(callback, "Недопустимый срок действия.", show_alert=True)
        return

    ok, feedback = await _finalize_saas_create(
        target_message=callback.message if isinstance(callback.message, Message) else None,
        session=session,
        state=state,
        duration_minutes=callback_data.minutes,
        edit=True,
    )
    await safe_answer_callback(callback, feedback, show_alert=not ok)


@router.message(PlatformTariffCreateStates.waiting_for_duration, F.text)
async def process_saas_create_duration(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    total_minutes = parse_duration_input(message.text)
    if total_minutes is None:
        await message.answer(
            _SAAS_DURATION_INVALID_HINT,
            reply_markup=tariff_duration_kb(),
        )
        return

    ok, feedback = await _finalize_saas_create(
        target_message=message,
        session=session,
        state=state,
        duration_minutes=total_minutes,
        edit=False,
    )
    if not ok:
        await message.answer(f"❌ {escape_html(feedback)}")


@router.message(PlatformTariffCreateStates.waiting_for_duration)
async def process_saas_create_duration_invalid(message: Message) -> None:
    await message.answer(
        _SAAS_DURATION_INVALID_HINT,
        reply_markup=tariff_duration_kb(),
    )


# --- Edit / Toggle / Delete PlatformTariff ---


@router.callback_query(SuperAdminCB.filter(F.action == "saas_toggle_tariff"))
async def cb_saas_toggle_tariff(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    tariff = await db.get_platform_tariff_by_id(session, callback_data.target_id)
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    updated = await db.update_platform_tariff(session, tariff, is_active=not tariff.is_active)
    status_notice = f"Тариф «{updated.name}» {'включён' if updated.is_active else 'выключен'}."
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_saas_tariff_card(updated),
            reply_markup=super_admin_saas_tariff_card_kb(updated),
        )
    await safe_answer_callback(callback, status_notice)


@router.callback_query(SuperAdminCB.filter(F.action == "saas_delete_tariff"))
async def cb_saas_delete_tariff(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    tariff = await db.get_platform_tariff_by_id(session, callback_data.target_id)
    if tariff is None:
        await safe_answer_callback(callback, "Тариф уже удалён.", show_alert=True)
        return

    tariff_name = tariff.name
    deleted = await db.delete_platform_tariff(session, tariff)
    if not deleted:
        await safe_answer_callback(callback, "Не удалось удалить тариф.", show_alert=True)
        return

    tariffs = await db.get_platform_tariffs(session, active_only=False)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_saas_tariffs_list(
                tariffs,
                notice=f"🗑 Тариф <b>{escape_html(tariff_name)}</b> удалён.",
            ),
            reply_markup=super_admin_saas_tariffs_kb(tariffs),
        )
    await safe_answer_callback(callback, "Тариф удалён.")


@router.callback_query(SuperAdminCB.filter(F.action == "saas_edit_name"))
async def cb_saas_edit_name_start(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    tariff = await db.get_platform_tariff_by_id(session, callback_data.target_id)
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(PlatformTariffEditStates.waiting_for_name)
    await state.update_data(saas_tariff_id=tariff.id)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            f"✏️ Текущее название: <b>{escape_html(tariff.name)}</b>\n"
            f"Введите новое название (от 1 до {MAX_SAAS_TARIFF_NAME_LENGTH} символов):",
            reply_markup=cancel_fsm_kb(),
        )
    await safe_answer_callback(callback)


@router.message(PlatformTariffEditStates.waiting_for_name, F.text)
async def process_saas_edit_name(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    new_name = message.text.strip()
    if not new_name or len(new_name) > MAX_SAAS_TARIFF_NAME_LENGTH:
        await message.answer(
            f"❌ Название должно содержать от 1 до {MAX_SAAS_TARIFF_NAME_LENGTH} символов:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    tariff_id = data.get("saas_tariff_id")
    await state.clear()
    tariff = (
        await db.get_platform_tariff_by_id(session, tariff_id)
        if isinstance(tariff_id, int)
        else None
    )
    if tariff is None:
        await message.answer("❌ Тариф не найден.")
        return

    updated = await db.update_platform_tariff(session, tariff, name=new_name)
    await message.answer(
        _render_saas_tariff_card(updated, notice="✅ Название обновлено."),
        reply_markup=super_admin_saas_tariff_card_kb(updated),
    )


@router.callback_query(SuperAdminCB.filter(F.action == "saas_edit_rub"))
async def cb_saas_edit_rub_start(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    tariff = await db.get_platform_tariff_by_id(session, callback_data.target_id)
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(PlatformTariffEditStates.waiting_for_price_rub)
    await state.update_data(saas_tariff_id=tariff.id)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            f"💰 Текущая цена в ₽: <b>{tariff.price_rub or 0} ₽</b>\n"
            f"Введите новую цену в рублях ({MIN_SAAS_RUB_PRICE}–{MAX_SAAS_RUB_PRICE}) "
            "или <code>0</code> / <code>-</code> для отключения:",
            reply_markup=cancel_fsm_kb(),
        )
    await safe_answer_callback(callback)


@router.message(PlatformTariffEditStates.waiting_for_price_rub, F.text)
async def process_saas_edit_rub(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    new_rub = _parse_optional_price(
        message.text,
        min_price=MIN_SAAS_RUB_PRICE,
        max_price=MAX_SAAS_RUB_PRICE,
    )
    if new_rub is None:
        await message.answer(
            f"❌ Введите целое число от <b>{MIN_SAAS_RUB_PRICE}</b> до <b>{MAX_SAAS_RUB_PRICE}</b> ₽ "
            "(или <code>0</code> / <code>-</code>):",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    tariff_id = data.get("saas_tariff_id")
    tariff = (
        await db.get_platform_tariff_by_id(session, tariff_id)
        if isinstance(tariff_id, int)
        else None
    )
    if tariff is None:
        await state.clear()
        await message.answer("❌ Тариф не найден.")
        return

    if new_rub <= 0 and (tariff.price_stars or 0) <= 0:
        await message.answer(
            "❌ Нельзя отключить рубли, пока цена в Stars не задана. Введите цену > 0:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.clear()
    updated = await db.update_platform_tariff(session, tariff, price_rub=new_rub)
    await message.answer(
        _render_saas_tariff_card(updated, notice="✅ Цена в ₽ обновлена."),
        reply_markup=super_admin_saas_tariff_card_kb(updated),
    )


@router.callback_query(SuperAdminCB.filter(F.action == "saas_edit_stars"))
async def cb_saas_edit_stars_start(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    tariff = await db.get_platform_tariff_by_id(session, callback_data.target_id)
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(PlatformTariffEditStates.waiting_for_price_stars)
    await state.update_data(saas_tariff_id=tariff.id)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            f"⭐ Текущая цена в Stars: <b>{tariff.price_stars or 0} ⭐</b>\n"
            f"Введите новую цену в Stars ({MIN_SAAS_STARS_PRICE}–{MAX_SAAS_STARS_PRICE}) "
            "или <code>0</code> / <code>-</code> для отключения:",
            reply_markup=cancel_fsm_kb(),
        )
    await safe_answer_callback(callback)


@router.message(PlatformTariffEditStates.waiting_for_price_stars, F.text)
async def process_saas_edit_stars(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    new_stars = _parse_optional_price(
        message.text,
        min_price=MIN_SAAS_STARS_PRICE,
        max_price=MAX_SAAS_STARS_PRICE,
    )
    if new_stars is None:
        await message.answer(
            f"❌ Введите целое число от <b>{MIN_SAAS_STARS_PRICE}</b> до <b>{MAX_SAAS_STARS_PRICE}</b> ⭐ "
            "(или <code>0</code> / <code>-</code>):",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    tariff_id = data.get("saas_tariff_id")
    tariff = (
        await db.get_platform_tariff_by_id(session, tariff_id)
        if isinstance(tariff_id, int)
        else None
    )
    if tariff is None:
        await state.clear()
        await message.answer("❌ Тариф не найден.")
        return

    if new_stars <= 0 and (tariff.price_rub or 0) <= 0:
        await message.answer(
            "❌ Нельзя отключить Stars, пока цена в ₽ не задана. Введите цену > 0:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.clear()
    updated = await db.update_platform_tariff(session, tariff, price_stars=new_stars)
    await message.answer(
        _render_saas_tariff_card(updated, notice="✅ Цена в Stars обновлена."),
        reply_markup=super_admin_saas_tariff_card_kb(updated),
    )


@router.callback_query(SuperAdminCB.filter(F.action == "saas_edit_days"))
async def cb_saas_edit_days_start(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    tariff = await db.get_platform_tariff_by_id(session, callback_data.target_id)
    if tariff is None:
        await safe_answer_callback(callback, "Тариф не найден.", show_alert=True)
        return

    await state.set_state(PlatformTariffEditStates.waiting_for_duration)
    await state.update_data(saas_tariff_id=tariff.id)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            f"📅 Текущий срок: <b>{format_duration(tariff.effective_duration_minutes)}</b>\n\n"
            f"{_SAAS_DURATION_INPUT_HINT}",
            reply_markup=tariff_duration_kb(),
        )
    await safe_answer_callback(callback)


async def _finalize_saas_edit_duration(
    *,
    target_message: Message | None,
    session: AsyncSession,
    state: FSMContext,
    duration_minutes: int,
    edit: bool,
) -> tuple[bool, str]:
    data = await state.get_data()
    tariff_id = data.get("saas_tariff_id")
    await state.clear()
    tariff = (
        await db.get_platform_tariff_by_id(session, tariff_id)
        if isinstance(tariff_id, int)
        else None
    )
    if tariff is None:
        return False, "Тариф не найден."

    updated = await db.update_platform_tariff(
        session,
        tariff,
        duration_minutes=duration_minutes,
    )
    if target_message is not None:
        text = _render_saas_tariff_card(updated, notice="✅ Срок действия обновлён.")
        markup = super_admin_saas_tariff_card_kb(updated)
        if edit:
            await safe_edit_text(target_message, text, reply_markup=markup)
        else:
            await target_message.answer(text, reply_markup=markup)
    return True, "Срок обновлён."


@router.callback_query(
    PlatformTariffEditStates.waiting_for_duration,
    TariffDurationCB.filter(),
)
async def process_saas_edit_days_cb(
    callback: CallbackQuery,
    callback_data: TariffDurationCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await state.clear()
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    if callback_data.minutes < 0:
        await safe_answer_callback(callback, "Недопустимый срок действия.", show_alert=True)
        return

    ok, feedback = await _finalize_saas_edit_duration(
        target_message=callback.message if isinstance(callback.message, Message) else None,
        session=session,
        state=state,
        duration_minutes=callback_data.minutes,
        edit=True,
    )
    await safe_answer_callback(callback, feedback, show_alert=not ok)


@router.message(PlatformTariffEditStates.waiting_for_duration, F.text)
async def process_saas_edit_days(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    total_minutes = parse_duration_input(message.text)
    if total_minutes is None:
        await message.answer(
            _SAAS_DURATION_INVALID_HINT,
            reply_markup=tariff_duration_kb(),
        )
        return

    ok, feedback = await _finalize_saas_edit_duration(
        target_message=message,
        session=session,
        state=state,
        duration_minutes=total_minutes,
        edit=False,
    )
    if not ok:
        await message.answer(f"❌ {escape_html(feedback)}")


@router.message(PlatformTariffEditStates.waiting_for_duration)
async def process_saas_edit_days_invalid(message: Message) -> None:
    await message.answer(
        _SAAS_DURATION_INVALID_HINT,
        reply_markup=tariff_duration_kb(),
    )


# --- Manual Platform SaaS Access Grant FSM ---


@router.callback_query(SuperAdminCB.filter(F.action == "saas_grant_access"))
async def cb_saas_grant_access_start(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    await state.set_state(PlatformGrantAccessStates.waiting_for_user)
    text = (
        "🎁 <b>Выдача доступа к боту (SaaS) вручную</b>\n\n"
        "Шаг 1 из 2. Введите <b>Telegram ID</b> (например, <code>123456789</code>) "
        "или <b>@username</b> пользователя:"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(PlatformGrantAccessStates.waiting_for_user, F.text)
async def process_saas_grant_user(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    raw_input = message.text.strip()
    target_user: User | None = None

    if raw_input.isdigit() and int(raw_input) > 0:
        tg_id = int(raw_input)
        target_user = await db.get_user_by_telegram_id(session, tg_id)
        if target_user is None:
            resolved_username: str | None = None
            resolved_full_name = f"User {tg_id}"
            try:
                chat = await bot.get_chat(tg_id)
                resolved_username = chat.username
                parts = [p for p in (chat.first_name, chat.last_name) if p]
                if parts:
                    resolved_full_name = " ".join(parts)
            except Exception:
                pass
            target_user = await db.upsert_user(
                session,
                telegram_id=tg_id,
                username=resolved_username,
                full_name=resolved_full_name,
            )
    elif _USERNAME_RE.fullmatch(raw_input):
        target_user = await db.get_user_by_username(session, raw_input)
        if target_user is None:
            await message.answer(
                f"❌ Пользователь <b>{escape_html(raw_input)}</b> не найден в базе бота.\n"
                "Попросите его запустить бота командой <code>/start</code> или введите его Telegram ID:",
                reply_markup=cancel_fsm_kb(),
            )
            return
    else:
        await message.answer(
            "❌ Введите числовой <b>Telegram ID</b> или <b>@username</b> пользователя:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.update_data(saas_grant_user_id=target_user.id)
    await state.set_state(PlatformGrantAccessStates.waiting_for_days)
    identity = (
        f"@{escape_html(target_user.username)} ({escape_html(target_user.full_name)})"
        if target_user.username
        else f"{escape_html(target_user.full_name)} (<code>{target_user.telegram_id}</code>)"
    )
    await message.answer(
        f"👤 Пользователь: <b>{identity}</b>\n\n"
        f"Шаг 2 из 2. Введите <b>количество дней доступа</b> "
        f"(от <code>1</code> до <code>{MAX_SAAS_DURATION_DAYS}</code>, или <code>0</code> — навсегда):",
        reply_markup=cancel_fsm_kb(),
    )


@router.message(PlatformGrantAccessStates.waiting_for_days, F.text)
async def process_saas_grant_days(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    try:
        days = int(message.text.strip())
    except ValueError:
        days = -1

    if not (0 <= days <= MAX_SAAS_DURATION_DAYS):
        await message.answer(
            f"❌ Введите целое число дней от <b>0</b> (навсегда) до <b>{MAX_SAAS_DURATION_DAYS}</b>:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    data = await state.get_data()
    target_user_id = data.get("saas_grant_user_id")
    await state.clear()

    target_user = (
        await db.get_user_by_id(session, target_user_id)
        if isinstance(target_user_id, int)
        else None
    )
    if target_user is None:
        await message.answer("❌ Пользователь не найден.")
        return

    platform_sub = await db.grant_or_extend_platform_access(
        session,
        user_id=target_user.id,
        duration_days=days,
    )
    expiry_text = (
        "Навсегда"
        if platform_sub.expires_at is None
        else f"до {format_datetime(platform_sub.expires_at)}"
    )
    notice = (
        f"✅ Доступ к функциям владельца выдан пользователю "
        f"<b>{escape_html(target_user.full_name)}</b> "
        f"(<code>{target_user.telegram_id}</code>) — <b>{expiry_text}</b>."
    )
    tariffs = await db.get_platform_tariffs(session, active_only=False)
    await message.answer(
        _render_saas_tariffs_list(tariffs, notice=notice),
        reply_markup=super_admin_saas_tariffs_kb(tariffs),
    )


# --- Active Platform SaaS Owners & Revoke Platform Access ---


def _format_owner_label(user: User) -> str:
    safe_name = escape_html(user.full_name)
    if user.username:
        return f"@{escape_html(user.username)} ({safe_name}, <code>{user.telegram_id}</code>)"
    return f"{safe_name} (<code>{user.telegram_id}</code>)"


async def _render_saas_owners_view(
    session: AsyncSession,
    *,
    offset: int = 0,
    notice: str | None = None,
) -> tuple[str, list[PlatformSubscription], int, int]:
    safe_offset = max(0, offset)
    total_count = await db.count_active_platform_subscriptions(session)
    if total_count > 0 and safe_offset >= total_count:
        safe_offset = max(0, ((total_count - 1) // OWNERS_PAGE_SIZE) * OWNERS_PAGE_SIZE)

    subscriptions = await db.get_active_platform_subscriptions(
        session,
        limit=OWNERS_PAGE_SIZE,
        offset=safe_offset,
    )

    lines = ["👥 <b>Активные владельцы с SaaS-доступом</b>"]
    if notice:
        lines.append(f"\n{notice}")

    if total_count == 0:
        lines.append("\nАктивных платных/выданных подписок на доступ к боту сейчас нет.")
    else:
        current_page = (safe_offset // OWNERS_PAGE_SIZE) + 1
        total_pages = max(1, (total_count + OWNERS_PAGE_SIZE - 1) // OWNERS_PAGE_SIZE)
        lines.append(
            f"Всего активных: <b>{total_count}</b> · Стр. <b>{current_page}/{total_pages}</b>\n"
        )
        for idx, sub in enumerate(subscriptions, start=safe_offset + 1):
            owner_label = (
                _format_owner_label(sub.user)
                if sub.user is not None
                else f"Пользователь #{sub.user_id}"
            )
            tariff_label = (
                escape_html(sub.tariff.name)
                if sub.tariff is not None
                else "Выдано вручную"
            )
            expiry_label = (
                "Навсегда"
                if sub.expires_at is None
                else f"до {format_datetime(sub.expires_at)}"
            )
            lines.append(
                f"{idx}. <b>{owner_label}</b>\n"
                f"    💼 {tariff_label} · 📅 {expiry_label}"
            )
        lines.append(
            "\nНажмите на владельца ниже, чтобы аннулировать его доступ к функциям бота:"
        )

    return "\n".join(lines), subscriptions, safe_offset, total_count


def _build_revoke_platform_confirm_text(
    target_user: User | None,
    user_id: int,
    platform_sub: PlatformSubscription,
    *,
    is_privileged: bool,
) -> str:
    owner_label = _format_owner_label(target_user) if target_user is not None else f"Пользователь #{user_id}"
    expiry_label = (
        "Навсегда"
        if platform_sub.expires_at is None
        else f"до {format_datetime(platform_sub.expires_at)}"
    )
    extra_note = (
        "\n\nℹ️ <i>Этот пользователь является администратором платформы — его каналы не будут "
        "приостановлены, а права администратора нужно при необходимости снять отдельно в разделе «👮 Админы».</i>"
        if is_privileged
        else "\n\n<i>Все активные каналы владельца будут автоматически приостановлены.</i>"
    )
    return (
        "⚠️ <b>Подтверждение аннулирования SaaS-доступа</b>\n\n"
        f"👤 Владелец: <b>{owner_label}</b>\n"
        f"📅 Текущий доступ: <b>{expiry_label}</b>\n\n"
        "Точно аннулировать доступ этого владельца к функциям бота?"
        f"{extra_note}"
    )


@router.callback_query(SuperAdminCB.filter(F.action == "saas_owners"))
async def cb_saas_owners_list(
    callback: CallbackQuery,
    callback_data: SuperAdminCB,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    text, subscriptions, safe_offset, total_count = await _render_saas_owners_view(
        session,
        offset=callback_data.target_id,
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=super_admin_saas_owners_kb(
                subscriptions,
                offset=safe_offset,
                total_count=total_count,
                page_size=OWNERS_PAGE_SIZE,
            ),
        )
    await safe_answer_callback(callback)


@router.callback_query(RevokePlatformSubCB.filter())
async def cb_saas_revoke_platform_access(
    callback: CallbackQuery,
    callback_data: RevokePlatformSubCB,
    bot: Bot,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    target_user = await db.get_user_by_id(session, callback_data.user_id)
    platform_sub = await db.get_platform_subscription(session, callback_data.user_id)
    now = utcnow()
    is_active = (
        platform_sub is not None
        and platform_sub.status == SubscriptionStatus.ACTIVE.value
        and (platform_sub.expires_at is None or platform_sub.expires_at > now)
    )
    if not is_active or platform_sub is None:
        text, subscriptions, safe_offset, total_count = await _render_saas_owners_view(
            session,
            offset=callback_data.offset,
        )
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                text,
                reply_markup=super_admin_saas_owners_kb(
                    subscriptions,
                    offset=safe_offset,
                    total_count=total_count,
                    page_size=OWNERS_PAGE_SIZE,
                ),
            )
        await safe_answer_callback(
            callback,
            "Активный SaaS-доступ этого пользователя не найден.",
            show_alert=True,
        )
        return

    root_admin_ids = set(_get_root_admin_ids(settings))
    is_privileged = bool(
        target_user is not None
        and (target_user.is_admin or target_user.telegram_id in root_admin_ids)
    )

    if not callback_data.confirm:
        confirm_text = _build_revoke_platform_confirm_text(
            target_user,
            callback_data.user_id,
            platform_sub,
            is_privileged=is_privileged,
        )
        if isinstance(callback.message, Message):
            await safe_edit_text(
                callback.message,
                confirm_text,
                reply_markup=super_admin_revoke_platform_confirm_kb(
                    callback_data.user_id,
                    offset=callback_data.offset,
                ),
            )
        await safe_answer_callback(callback)
        return

    revoked_sub, paused_count = await db.revoke_platform_access(
        session,
        callback_data.user_id,
        pause_channels=not is_privileged,
    )
    if revoked_sub is None:
        await safe_answer_callback(callback, "Подписка не найдена.", show_alert=True)
        return

    owner_label = (
        _format_owner_label(target_user)
        if target_user is not None
        else f"Пользователь #{callback_data.user_id}"
    )

    if target_user is not None:
        dm_lines = [
            "🚫 <b>Ваш доступ владельца к функциям бота аннулирован администратором.</b>"
        ]
        if paused_count > 0:
            dm_lines.append(
                f"⏸ Ваши подключённые каналы (<b>{paused_count}</b>) временно приостановлены."
            )
        dm_lines.append(
            "\nВы можете снова оформить доступ владельца в любое время:"
        )
        try:
            await bot.send_message(
                chat_id=target_user.telegram_id,
                text="\n".join(dm_lines),
                reply_markup=renew_platform_access_kb(),
            )
        except (TelegramForbiddenError, TelegramBadRequest, TelegramAPIError) as exc:
            logger.warning(
                "Could not notify user=%s about revoked platform access: %s",
                target_user.telegram_id,
                exc,
            )

    notice = f"🚫 SaaS-доступ пользователя <b>{owner_label}</b> аннулирован."
    if paused_count > 0:
        notice += f" Приостановлено каналов: <b>{paused_count}</b>."

    text, subscriptions, safe_offset, total_count = await _render_saas_owners_view(
        session,
        offset=callback_data.offset,
        notice=notice,
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=super_admin_saas_owners_kb(
                subscriptions,
                offset=safe_offset,
                total_count=total_count,
                page_size=OWNERS_PAGE_SIZE,
            ),
        )
    await safe_answer_callback(callback, "Доступ аннулирован.")


@router.callback_query(SuperAdminCB.filter(F.action == "saas_revoke_manual"))
async def cb_saas_revoke_manual_start(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if not await _has_admin_access(session, callback.from_user.id, settings):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await state.clear()
    await state.set_state(PlatformRevokeAccessStates.waiting_for_user)
    await state.update_data(saas_return_to="owners")
    text = (
        "🚫 <b>Аннулирование SaaS-доступа владельца</b>\n\n"
        "Введите <b>Telegram ID</b> (например, <code>123456789</code>) "
        "или <b>@username</b> владельца канала:"
    )
    if isinstance(callback.message, Message):
        await safe_edit_text(callback.message, text, reply_markup=cancel_fsm_kb())
    await safe_answer_callback(callback)


@router.message(PlatformRevokeAccessStates.waiting_for_user, F.text)
async def process_saas_revoke_user(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or message.text is None:
        return
    if not await _has_admin_access(session, message.from_user.id, settings):
        await state.clear()
        return

    raw_input = message.text.strip()
    target_user: User | None = None

    if raw_input.isdigit() and int(raw_input) > 0:
        target_user = await db.get_user_by_telegram_id(session, int(raw_input))
    elif _USERNAME_RE.fullmatch(raw_input):
        target_user = await db.get_user_by_username(session, raw_input)
    else:
        await message.answer(
            "❌ Введите числовой <b>Telegram ID</b> или <b>@username</b> пользователя:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    if target_user is None:
        await message.answer(
            f"❌ Пользователь <b>{escape_html(raw_input)}</b> не найден в базе бота. "
            "Попробуйте другой Telegram ID или @username:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    platform_sub = await db.get_platform_subscription(session, target_user.id)
    now = utcnow()
    is_active = (
        platform_sub is not None
        and platform_sub.status == SubscriptionStatus.ACTIVE.value
        and (platform_sub.expires_at is None or platform_sub.expires_at > now)
    )
    if not is_active or platform_sub is None:
        await message.answer(
            f"ℹ️ У пользователя <b>{_format_owner_label(target_user)}</b> нет активной "
            "SaaS-подписки на доступ к боту.\n"
            "Введите другого пользователя или нажмите «❌ Отмена»:",
            reply_markup=cancel_fsm_kb(),
        )
        return

    await state.clear()
    root_admin_ids = set(_get_root_admin_ids(settings))
    is_privileged = target_user.is_admin or target_user.telegram_id in root_admin_ids
    confirm_text = _build_revoke_platform_confirm_text(
        target_user,
        target_user.id,
        platform_sub,
        is_privileged=is_privileged,
    )
    await message.answer(
        confirm_text,
        reply_markup=super_admin_revoke_platform_confirm_kb(target_user.id, offset=0),
    )


@router.message(PlatformRevokeAccessStates.waiting_for_user)
async def process_saas_revoke_user_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ Отправьте числовой <b>Telegram ID</b> или <b>@username</b> пользователя текстом.",
        reply_markup=cancel_fsm_kb(),
    )
