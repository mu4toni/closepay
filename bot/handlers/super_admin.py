from __future__ import annotations

import logging
from collections.abc import Collection

from aiogram import Bot, F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.config import Settings
from bot.database import requests as db
from bot.keyboards import SuperAdminCB, super_admin_kb
from bot.services import SubscriptionCheckResult, check_subscriptions
from bot.utils import escape_html, safe_answer_callback, safe_edit_text

logger = logging.getLogger(__name__)

router = Router(name="super_admin")


def _is_super_admin(
    user_id: int | None,
    *,
    settings: Settings | None = None,
    admin_ids: Collection[int] | None = None,
) -> bool:
    if user_id is None:
        return False
    if admin_ids is not None:
        return user_id in admin_ids
    if settings is not None:
        return user_id in settings.ADMIN_IDS
    return False


class IsSuperAdminFilter(BaseFilter):
    """Allow access only to platform super-admins listed in ``ADMIN_IDS``."""

    async def __call__(
        self,
        event: Message | CallbackQuery,
        settings: Settings | None = None,
        admin_ids: Collection[int] | None = None,
    ) -> bool:
        from_user = event.from_user
        return _is_super_admin(
            from_user.id if from_user is not None else None,
            settings=settings,
            admin_ids=admin_ids,
        )


def _render_platform_summary(
    stats: db.PlatformStats,
    *,
    check_result: SubscriptionCheckResult | None = None,
) -> str:
    lines = [
        "🛡 <b>Панель суперадминистратора</b>\n",
        f"👤 Всего пользователей: <b>{stats.total_users}</b>",
        f"📢 Каналов: <b>{stats.total_channels}</b> (активных: <b>{stats.active_channels}</b>)",
        f"👥 Активных подписок: <b>{stats.active_subscriptions}</b>",
        f"⭐ Общая выручка: <b>{stats.total_revenue_stars} ⭐</b>",
        f"📅 Выручка за 30 дней: <b>{stats.revenue_30d_stars} ⭐</b>",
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
    return "\n".join(lines)


@router.message(Command("admin"), IsSuperAdminFilter())
async def cmd_super_admin(
    message: Message,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    await state.clear()
    stats = await db.get_platform_stats(session)
    await message.answer(
        _render_platform_summary(stats),
        reply_markup=super_admin_kb(),
    )


@router.callback_query(SuperAdminCB.filter(F.action == "refresh"))
async def cb_super_admin_refresh(
    callback: CallbackQuery,
    session: AsyncSession,
    settings: Settings | None = None,
    admin_ids: Collection[int] | None = None,
) -> None:
    if not _is_super_admin(
        callback.from_user.id,
        settings=settings,
        admin_ids=admin_ids,
    ):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    stats = await db.get_platform_stats(session)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_platform_summary(stats),
            reply_markup=super_admin_kb(),
        )
    await safe_answer_callback(callback, "Сводка обновлена.")


@router.callback_query(SuperAdminCB.filter(F.action == "run_check"))
async def cb_super_admin_run_check(
    callback: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    session_maker: async_sessionmaker[AsyncSession],
    settings: Settings | None = None,
    admin_ids: Collection[int] | None = None,
) -> None:
    if not _is_super_admin(
        callback.from_user.id,
        settings=settings,
        admin_ids=admin_ids,
    ):
        await safe_answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return

    await safe_answer_callback(callback, "⏳ Запускаю проверку подписок...")

    try:
        result = await check_subscriptions(
            bot=bot,
            session_maker=session_maker,
        )
    except Exception as exc:
        logger.exception("Manual subscription check failed (admin=%s): %s", callback.from_user.id, exc)
        if isinstance(callback.message, Message):
            stats = await db.get_platform_stats(session)
            error_notice = (
                "⚠️ <b>Ошибка при запуске проверки подписок:</b> "
                f"<code>{escape_html(type(exc).__name__)}</code>"
            )
            await safe_edit_text(
                callback.message,
                f"{_render_platform_summary(stats)}\n\n{error_notice}",
                reply_markup=super_admin_kb(),
            )
        return

    stats = await db.get_platform_stats(session)
    if isinstance(callback.message, Message):
        await safe_edit_text(
            callback.message,
            _render_platform_summary(stats, check_result=result),
            reply_markup=super_admin_kb(),
        )
