from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.database.models import Channel, Subscription, SubscriptionStatus, Tariff
from bot.keyboards.callbacks import (
    BuyTariffCB,
    GrantAccessActionCB,
    GrantAccessDaysCB,
    GrantAccessTariffCB,
    MenuCB,
    OwnerChannelCB,
    OwnerSubscribersCB,
    OwnerTariffCB,
    SubscriberChannelCB,
    SubscriberInviteCB,
    SuperAdminCB,
    TariffDurationCB,
)
from bot.utils.formatting import format_duration, utcnow


def main_menu_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="➕ Подключить канал",
        callback_data=MenuCB(action="connect_channel"),
    )
    builder.button(
        text="📢 Мои каналы",
        callback_data=MenuCB(action="my_channels"),
    )
    builder.button(
        text="🎫 Мои подписки",
        callback_data=MenuCB(action="my_subscriptions"),
    )
    builder.adjust(1)
    return builder.as_markup()


def back_to_main_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🏠 Главное меню", callback_data=MenuCB(action="main"))
    return builder.as_markup()


def cancel_fsm_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="❌ Отмена", callback_data=MenuCB(action="cancel"))
    return builder.as_markup()


def channel_connected_kb(channel_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="➕ Создать первый тариф",
        callback_data=OwnerChannelCB(action="add_tariff", channel_id=channel_id),
    )
    builder.button(
        text="📢 Открыть карточку канала",
        callback_data=OwnerChannelCB(action="view", channel_id=channel_id),
    )
    builder.button(text="🏠 Главное меню", callback_data=MenuCB(action="main"))
    builder.adjust(1)
    return builder.as_markup()


def my_channels_kb(channels: list[Channel]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for channel in channels:
        status_icon = "🟢" if channel.is_active else "⏸"
        builder.button(
            text=f"{status_icon} {channel.title[:48]}",
            callback_data=OwnerChannelCB(action="view", channel_id=channel.id),
        )
    builder.button(
        text="➕ Подключить канал",
        callback_data=MenuCB(action="connect_channel"),
    )
    builder.button(text="🏠 Главное меню", callback_data=MenuCB(action="main"))
    builder.adjust(1)
    return builder.as_markup()


def channel_card_kb(channel: Channel, tariffs: list[Tariff]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ Добавить тариф",
                callback_data=OwnerChannelCB(
                    action="add_tariff",
                    channel_id=channel.id,
                ).pack(),
            )
        ]
    ]

    for tariff in tariffs:
        status_icon = "✅" if tariff.is_active else "⏸"
        duration = format_duration(tariff.duration_days)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status_icon} {tariff.name[:24]} ({duration}) — {tariff.price_stars} ⭐",
                    callback_data=OwnerTariffCB(
                        action="view",
                        channel_id=channel.id,
                        tariff_id=tariff.id,
                    ).pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="👥 Подписчики",
                callback_data=OwnerSubscribersCB(
                    channel_id=channel.id,
                    page=1,
                ).pack(),
            ),
            InlineKeyboardButton(
                text="🎁 Выдать доступ",
                callback_data=OwnerChannelCB(
                    action="grant_access",
                    channel_id=channel.id,
                ).pack(),
            ),
        ]
    )

    rows.append(
        [
            InlineKeyboardButton(
                text="📊 Статистика",
                callback_data=OwnerChannelCB(
                    action="stats",
                    channel_id=channel.id,
                ).pack(),
            ),
            InlineKeyboardButton(
                text="✏️ Описание",
                callback_data=OwnerChannelCB(
                    action="edit_desc",
                    channel_id=channel.id,
                ).pack(),
            ),
        ]
    )

    toggle_label = "⏸ Приостановить продажи" if channel.is_active else "▶️ Возобновить продажи"
    rows.append(
        [
            InlineKeyboardButton(
                text=toggle_label,
                callback_data=OwnerChannelCB(
                    action="toggle_active",
                    channel_id=channel.id,
                ).pack(),
            )
        ]
    )

    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Мои каналы",
                callback_data=MenuCB(action="my_channels").pack(),
            ),
            InlineKeyboardButton(
                text="🏠 Меню",
                callback_data=MenuCB(action="main").pack(),
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def channel_stats_kb(channel_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🔄 Обновить",
        callback_data=OwnerChannelCB(action="stats", channel_id=channel_id),
    )
    builder.button(
        text="⬅️ Назад к каналу",
        callback_data=OwnerChannelCB(action="view", channel_id=channel_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def tariff_card_kb(
    channel_id: int,
    tariff: Tariff,
    *,
    can_delete: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✏️ Название",
                callback_data=OwnerTariffCB(
                    action="edit_name",
                    channel_id=channel_id,
                    tariff_id=tariff.id,
                ).pack(),
            ),
            InlineKeyboardButton(
                text="⭐ Цена",
                callback_data=OwnerTariffCB(
                    action="edit_price",
                    channel_id=channel_id,
                    tariff_id=tariff.id,
                ).pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="⏸ Скрыть тариф" if tariff.is_active else "✅ Включить тариф",
                callback_data=OwnerTariffCB(
                    action="toggle_card",
                    channel_id=channel_id,
                    tariff_id=tariff.id,
                ).pack(),
            )
        ],
    ]

    if can_delete:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Удалить тариф",
                    callback_data=OwnerTariffCB(
                        action="delete",
                        channel_id=channel_id,
                        tariff_id=tariff.id,
                    ).pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Назад к каналу",
                callback_data=OwnerChannelCB(
                    action="view",
                    channel_id=channel_id,
                ).pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tariff_delete_confirm_kb(channel_id: int, tariff_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🗑 Да, удалить тариф",
        callback_data=OwnerTariffCB(
            action="delete_confirm",
            channel_id=channel_id,
            tariff_id=tariff_id,
        ),
    )
    builder.button(
        text="⬅️ Отмена",
        callback_data=OwnerTariffCB(
            action="view",
            channel_id=channel_id,
            tariff_id=tariff_id,
        ),
    )
    builder.adjust(1)
    return builder.as_markup()


def channel_subscribers_kb(
    channel_id: int,
    *,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=OwnerSubscribersCB(
                        channel_id=channel_id,
                        page=page - 1,
                    ).pack(),
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"{page}/{total_pages}",
                callback_data=OwnerSubscribersCB(
                    channel_id=channel_id,
                    page=page,
                ).pack(),
            )
        )
        if page < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=OwnerSubscribersCB(
                        channel_id=channel_id,
                        page=page + 1,
                    ).pack(),
                )
            )
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Обновить",
                callback_data=OwnerSubscribersCB(
                    channel_id=channel_id,
                    page=page,
                ).pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Назад к каналу",
                callback_data=OwnerChannelCB(
                    action="view",
                    channel_id=channel_id,
                ).pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def grant_access_options_kb(
    channel_id: int,
    tariffs: list[Tariff],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    for tariff in tariffs:
        status_icon = "✅" if tariff.is_active else "⏸"
        duration = format_duration(tariff.duration_days)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status_icon} {tariff.name[:24]} ({duration}) — {tariff.price_stars} ⭐",
                    callback_data=GrantAccessTariffCB(
                        channel_id=channel_id,
                        tariff_id=tariff.id,
                    ).pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="📅 7 дней",
                callback_data=GrantAccessDaysCB(channel_id=channel_id, days=7).pack(),
            ),
            InlineKeyboardButton(
                text="📅 30 дней",
                callback_data=GrantAccessDaysCB(channel_id=channel_id, days=30).pack(),
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="📅 90 дней",
                callback_data=GrantAccessDaysCB(channel_id=channel_id, days=90).pack(),
            ),
            InlineKeyboardButton(
                text="♾ Навсегда",
                callback_data=GrantAccessDaysCB(channel_id=channel_id, days=0).pack(),
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="✏️ Ввести кол-во дней вручную",
                callback_data=GrantAccessActionCB(
                    action="custom_days",
                    channel_id=channel_id,
                ).pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Отмена",
                callback_data=MenuCB(action="cancel").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tariff_duration_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="7 дней", callback_data=TariffDurationCB(days=7))
    builder.button(text="30 дней", callback_data=TariffDurationCB(days=30))
    builder.button(text="90 дней", callback_data=TariffDurationCB(days=90))
    builder.button(text="♾ Навсегда", callback_data=TariffDurationCB(days=0))
    builder.button(text="❌ Отмена", callback_data=MenuCB(action="cancel"))
    builder.adjust(2, 2, 1)
    return builder.as_markup()


def subscriber_tariffs_kb(
    channel_id: int,
    tariffs: list[Tariff],
    *,
    has_active_subscription: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if has_active_subscription:
        builder.button(
            text="🔗 Получить ссылку для входа",
            callback_data=SubscriberInviteCB(channel_id=channel_id),
        )
    for tariff in tariffs:
        duration = format_duration(tariff.duration_days)
        builder.button(
            text=f"⭐ {tariff.name[:26]} ({duration}) — {tariff.price_stars} XTR",
            callback_data=BuyTariffCB(channel_id=channel_id, tariff_id=tariff.id),
        )
    if has_active_subscription:
        builder.button(
            text="⬅️ Мои подписки",
            callback_data=MenuCB(action="my_subscriptions"),
        )
    builder.adjust(1)
    return builder.as_markup()


def invoice_pay_kb(price_stars: int, channel_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"⭐ Оплатить {price_stars} XTR",
                    pay=True,
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К выбору тарифов",
                    callback_data=SubscriberChannelCB(channel_id=channel_id).pack(),
                )
            ],
        ]
    )


def invite_link_kb(invite_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Перейти в канал", url=invite_url)],
            [
                InlineKeyboardButton(
                    text="🎫 Мои подписки",
                    callback_data=MenuCB(action="my_subscriptions").pack(),
                )
            ],
        ]
    )


def renew_subscription_kb(
    channel_id: int,
    *,
    button_text: str = "🔄 Продлить подписку",
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=button_text,
        callback_data=SubscriberChannelCB(channel_id=channel_id),
    )
    return builder.as_markup()


def my_subscriptions_kb(subscriptions: list[Subscription]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    now = utcnow()
    seen_channels: set[int] = set()
    for sub in subscriptions:
        if sub.channel is None or sub.channel_id in seen_channels:
            continue
        is_active = sub.status == SubscriptionStatus.ACTIVE.value and (
            sub.expires_at is None or sub.expires_at > now
        )
        if not is_active and not sub.channel.is_active:
            continue
        seen_channels.add(sub.channel_id)
        icon = "🟢" if is_active else "🔄"
        builder.button(
            text=f"{icon} {sub.channel.title[:42]}",
            callback_data=SubscriberChannelCB(channel_id=sub.channel_id),
        )
    builder.button(text="🏠 Главное меню", callback_data=MenuCB(action="main"))
    builder.adjust(1)
    return builder.as_markup()


def super_admin_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🔄 Запустить проверку подписок сейчас",
        callback_data=SuperAdminCB(action="run_check"),
    )
    builder.button(
        text="📊 Обновить сводку",
        callback_data=SuperAdminCB(action="refresh"),
    )
    builder.button(
        text="🏠 Главное меню",
        callback_data=MenuCB(action="main"),
    )
    builder.adjust(1)
    return builder.as_markup()
