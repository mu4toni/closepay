from __future__ import annotations

import os
from collections.abc import Collection

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.database.models import (
    Channel,
    PlatformSubscription,
    PlatformTariff,
    Subscription,
    SubscriptionStatus,
    Tariff,
    User,
)
from bot.keyboards.callbacks import (
    BuyPlatformTariffCB,
    BuyTariffCB,
    CatalogPageCB,
    CheckPaymentCB,
    CheckPlatformPaymentCB,
    GrantAccessActionCB,
    GrantAccessDaysCB,
    GrantAccessTariffCB,
    MenuCB,
    OwnerChannelCB,
    OwnerSubscribersCB,
    OwnerTariffCB,
    PayMethodCB,
    PlatformPayMethodCB,
    RevokePlatformSubCB,
    RevokeSubCB,
    SubscriberChannelCB,
    SubscriberInviteCB,
    SuperAdminCB,
    TariffDurationCB,
)
from bot.utils.formatting import (
    MINUTES_PER_DAY,
    format_duration,
    format_tariff_prices,
    utcnow,
)


def _resolve_webapp_url(webapp_url: str | None) -> str | None:
    if webapp_url:
        cleaned = webapp_url.strip().rstrip("/")
        return cleaned if cleaned.startswith("https://") else None
    raw_webhook = (os.getenv("WEBHOOK_URL") or "").strip()
    if not raw_webhook.startswith("https://"):
        return None
    base = raw_webhook.removesuffix("/api/webhook").rstrip("/")
    return f"{base}/webapp"


def main_menu_kb(
    *,
    is_admin: bool = False,
    webapp_url: str | None = None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    resolved_webapp_url = _resolve_webapp_url(webapp_url)
    if resolved_webapp_url:
        builder.button(
            text="◼️ Открыть приложение",
            web_app=WebAppInfo(url=resolved_webapp_url),
        )
    builder.button(
        text="🛍 Каталог каналов",
        callback_data=MenuCB(action="catalog"),
    )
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
    if is_admin:
        builder.button(
            text="🛡 Админ-панель",
            callback_data=MenuCB(action="admin_panel"),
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


def channel_card_kb(
    channel: Channel,
    tariffs: list[Tariff],
    *,
    allow_stars: bool = True,
) -> InlineKeyboardMarkup:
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
        duration = format_duration(tariff.effective_duration_minutes)
        prices = format_tariff_prices(
            tariff.price_stars,
            tariff.price_rub,
            include_stars=allow_stars,
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status_icon} {tariff.name[:20]} — {prices} ({duration})",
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

    rows.append(
        [
            InlineKeyboardButton(
                text="💳 ЮKassa (СБП)",
                callback_data=OwnerChannelCB(
                    action="yookassa",
                    channel_id=channel.id,
                ).pack(),
            )
        ]
    )

    public_label = "👁 В каталоге: Да" if channel.is_public else "👁 В каталоге: Нет"
    rows.append(
        [
            InlineKeyboardButton(
                text=public_label,
                callback_data=OwnerChannelCB(
                    action="toggle_public",
                    channel_id=channel.id,
                ).pack(),
            )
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


def channel_yookassa_kb(channel: Channel) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if channel.has_yookassa:
        builder.button(
            text="🔄 Обновить ключи ЮKassa",
            callback_data=OwnerChannelCB(action="yookassa_setup", channel_id=channel.id),
        )
        builder.button(
            text="🗑 Отключить ЮKassa",
            callback_data=OwnerChannelCB(action="yookassa_disconnect", channel_id=channel.id),
        )
    else:
        builder.button(
            text="🔌 Подключить ЮKassa",
            callback_data=OwnerChannelCB(action="yookassa_setup", channel_id=channel.id),
        )
    builder.button(
        text="⬅️ Назад к каналу",
        callback_data=OwnerChannelCB(action="view", channel_id=channel.id),
    )
    builder.adjust(1)
    return builder.as_markup()


def tariff_card_kb(
    channel_id: int,
    tariff: Tariff,
    *,
    can_delete: bool,
    allow_stars: bool = True,
) -> InlineKeyboardMarkup:
    price_row: list[InlineKeyboardButton] = []
    if allow_stars:
        price_row.append(
            InlineKeyboardButton(
                text="⭐ Цена (Stars)",
                callback_data=OwnerTariffCB(
                    action="edit_price",
                    channel_id=channel_id,
                    tariff_id=tariff.id,
                ).pack(),
            )
        )
    price_row.append(
        InlineKeyboardButton(
            text="₽ Цена (СБП)",
            callback_data=OwnerTariffCB(
                action="edit_price_rub",
                channel_id=channel_id,
                tariff_id=tariff.id,
            ).pack(),
        )
    )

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
                text="📅 Срок",
                callback_data=OwnerTariffCB(
                    action="edit_duration",
                    channel_id=channel_id,
                    tariff_id=tariff.id,
                ).pack(),
            ),
        ],
        price_row,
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
    subscriptions: list[Subscription] | tuple[Subscription, ...] = (),
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    for sub in subscriptions:
        if sub.user is not None:
            user_short = (
                f"@{sub.user.username}"
                if sub.user.username
                else f"{sub.user.full_name[:18]} ({sub.user.telegram_id})"
            )
        else:
            user_short = f"Подписка #{sub.id}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🚫 Аннулировать: {user_short[:34]}",
                    callback_data=RevokeSubCB(
                        channel_id=channel_id,
                        subscription_id=sub.id,
                        confirm=False,
                        page=page,
                    ).pack(),
                )
            ]
        )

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


def revoke_subscription_confirm_kb(
    channel_id: int,
    subscription_id: int,
    *,
    page: int = 1,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✅ Да, аннулировать",
        callback_data=RevokeSubCB(
            channel_id=channel_id,
            subscription_id=subscription_id,
            confirm=True,
            page=page,
        ),
    )
    builder.button(
        text="⬅️ Назад",
        callback_data=OwnerSubscribersCB(
            channel_id=channel_id,
            page=page,
        ),
    )
    builder.adjust(1)
    return builder.as_markup()


def grant_access_options_kb(
    channel_id: int,
    tariffs: list[Tariff],
    *,
    allow_stars: bool = True,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    for tariff in tariffs:
        status_icon = "✅" if tariff.is_active else "⏸"
        duration = format_duration(tariff.effective_duration_minutes)
        prices = format_tariff_prices(
            tariff.price_stars,
            tariff.price_rub,
            include_stars=allow_stars,
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status_icon} {tariff.name[:20]} — {prices} ({duration})",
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
    builder.button(text="7 дн.", callback_data=TariffDurationCB(minutes=7 * MINUTES_PER_DAY))
    builder.button(text="30 дн.", callback_data=TariffDurationCB(minutes=30 * MINUTES_PER_DAY))
    builder.button(text="90 дн.", callback_data=TariffDurationCB(minutes=90 * MINUTES_PER_DAY))
    builder.button(text="♾ Навсегда", callback_data=TariffDurationCB(minutes=0))
    builder.button(text="❌ Отмена", callback_data=MenuCB(action="cancel"))
    builder.adjust(2, 2, 1)
    return builder.as_markup()


def subscriber_tariffs_kb(
    channel_id: int,
    tariffs: list[Tariff],
    *,
    has_active_subscription: bool = False,
    sbp_enabled: bool = False,
    stars_enabled: bool = True,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if has_active_subscription:
        builder.button(
            text="🔗 Получить ссылку для входа",
            callback_data=SubscriberInviteCB(channel_id=channel_id),
        )
    for tariff in tariffs:
        has_sbp = sbp_enabled and (tariff.price_rub or 0) > 0
        has_stars = stars_enabled and (tariff.price_stars or 0) > 0
        if not has_sbp and not has_stars:
            continue
        duration = format_duration(tariff.effective_duration_minutes)
        prices = format_tariff_prices(
            tariff.price_stars,
            tariff.price_rub,
            include_sbp=sbp_enabled,
            include_stars=stars_enabled,
        )
        builder.button(
            text=f"💳 {tariff.name[:22]} — {prices} ({duration})",
            callback_data=BuyTariffCB(channel_id=channel_id, tariff_id=tariff.id),
        )
    if has_active_subscription:
        builder.button(
            text="⬅️ Мои подписки",
            callback_data=MenuCB(action="my_subscriptions"),
        )
    builder.adjust(1)
    return builder.as_markup()


def payment_method_kb(
    channel_id: int,
    tariff: Tariff,
    *,
    sbp_enabled: bool = True,
    stars_enabled: bool = True,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if sbp_enabled and (tariff.price_rub or 0) > 0:
        builder.button(
            text=f"📱 Оплатить по СБП ({tariff.price_rub} ₽)",
            callback_data=PayMethodCB(
                channel_id=channel_id,
                tariff_id=tariff.id,
                method="sbp",
            ),
        )
    if stars_enabled and (tariff.price_stars or 0) > 0:
        builder.button(
            text=f"⭐ Оплатить Stars ({tariff.price_stars} XTR)",
            callback_data=PayMethodCB(
                channel_id=channel_id,
                tariff_id=tariff.id,
                method="stars",
            ),
        )
    builder.button(
        text="⬅️ Назад к тарифам",
        callback_data=SubscriberChannelCB(channel_id=channel_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def sbp_payment_kb(
    payment_url: str,
    payment_id: int,
    channel_id: int,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔗 Перейти к оплате по СБП",
                    url=payment_url,
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Я оплатил — проверить",
                    callback_data=CheckPaymentCB(payment_id=payment_id).pack(),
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


def catalog_channels_kb(
    channels: list[Channel],
    *,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for channel in channels:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📢 {channel.title[:44]}",
                    callback_data=SubscriberChannelCB(channel_id=channel.id).pack(),
                )
            ]
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=CatalogPageCB(page=page - 1).pack(),
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"{page}/{total_pages}",
                callback_data=CatalogPageCB(page=page).pack(),
            )
        )
        if page < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=CatalogPageCB(page=page + 1).pack(),
                )
            )
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🏠 Главное меню",
                callback_data=MenuCB(action="main").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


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


def super_admin_kb(*, is_root: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="📊 Статистика платформы",
        callback_data=SuperAdminCB(action="stats"),
    )
    builder.button(
        text="💼 Тарифы бота (SaaS)",
        callback_data=SuperAdminCB(action="saas_tariffs"),
    )
    builder.button(
        text="📢 Каналы платформы",
        callback_data=SuperAdminCB(action="channels", target_id=0),
    )
    if is_root:
        builder.button(
            text="👮 Админы",
            callback_data=SuperAdminCB(action="admins"),
        )
    builder.button(
        text="🔄 Проверить подписки сейчас",
        callback_data=SuperAdminCB(action="run_check"),
    )
    builder.button(
        text="🏠 Главное меню",
        callback_data=MenuCB(action="main"),
    )
    builder.adjust(1)
    return builder.as_markup()


def super_admin_saas_tariffs_kb(
    tariffs: list[PlatformTariff],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ Создать тариф",
                callback_data=SuperAdminCB(action="saas_tariff_create").pack(),
            ),
            InlineKeyboardButton(
                text="🎁 Выдать доступ вручную",
                callback_data=SuperAdminCB(action="saas_grant_access").pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="👥 Активные владельцы / Аннулировать",
                callback_data=SuperAdminCB(action="saas_owners", target_id=0).pack(),
            )
        ],
    ]

    for tariff in tariffs:
        status_icon = "✅" if tariff.is_active else "⏸"
        prices = format_tariff_prices(tariff.price_stars, tariff.price_rub)
        duration = format_duration(tariff.effective_duration_minutes)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status_icon} {tariff.name[:20]} — {prices} ({duration})",
                    callback_data=SuperAdminCB(
                        action="saas_tariff_view",
                        target_id=tariff.id,
                    ).pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Назад в админ-панель",
                callback_data=MenuCB(action="admin_panel").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def super_admin_saas_tariff_card_kb(tariff: PlatformTariff) -> InlineKeyboardMarkup:
    toggle_label = "⏸ Выключить" if tariff.is_active else "✅ Включить"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ Название",
                    callback_data=SuperAdminCB(
                        action="saas_edit_name",
                        target_id=tariff.id,
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text="📅 Срок",
                    callback_data=SuperAdminCB(
                        action="saas_edit_days",
                        target_id=tariff.id,
                    ).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💰 Цена ₽",
                    callback_data=SuperAdminCB(
                        action="saas_edit_rub",
                        target_id=tariff.id,
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text="⭐ Цена Stars",
                    callback_data=SuperAdminCB(
                        action="saas_edit_stars",
                        target_id=tariff.id,
                    ).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=toggle_label,
                    callback_data=SuperAdminCB(
                        action="saas_toggle_tariff",
                        target_id=tariff.id,
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=SuperAdminCB(
                        action="saas_delete_tariff",
                        target_id=tariff.id,
                    ).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К тарифам бота",
                    callback_data=SuperAdminCB(action="saas_tariffs").pack(),
                )
            ],
        ]
    )


def super_admin_stats_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🔄 Обновить статистику",
        callback_data=SuperAdminCB(action="stats"),
    )
    builder.button(
        text="⬅️ Назад в админ-панель",
        callback_data=MenuCB(action="admin_panel"),
    )
    builder.adjust(1)
    return builder.as_markup()


def super_admin_channels_kb(
    channels: list[Channel],
    *,
    offset: int,
    total_count: int,
    page_size: int = 20,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for ch in channels:
        action_label = "⏸ Приостановить" if ch.is_active else "▶️ Включить"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{action_label}: {ch.title[:26]}",
                    callback_data=SuperAdminCB(
                        action="toggle_channel",
                        target_id=ch.id,
                    ).pack(),
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if offset > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Пред.",
                callback_data=SuperAdminCB(
                    action="channels",
                    target_id=max(0, offset - page_size),
                ).pack(),
            )
        )
    if offset + page_size < total_count:
        nav_row.append(
            InlineKeyboardButton(
                text="След. ➡️",
                callback_data=SuperAdminCB(
                    action="channels",
                    target_id=offset + page_size,
                ).pack(),
            )
        )
    if nav_row:
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Назад в админ-панель",
                callback_data=MenuCB(action="admin_panel").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def super_admin_admins_kb(
    admins: list[User],
    root_admin_ids: Collection[int],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ Добавить админа",
                callback_data=SuperAdminCB(action="add_admin").pack(),
            )
        ]
    ]

    root_set = set(root_admin_ids)
    for admin_user in admins:
        if admin_user.telegram_id in root_set:
            continue
        label = (
            f"@{admin_user.username}"
            if admin_user.username
            else f"{admin_user.full_name[:20]} ({admin_user.telegram_id})"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"❌ Снять права: {label}",
                    callback_data=SuperAdminCB(
                        action="remove_admin",
                        target_id=admin_user.telegram_id,
                    ).pack(),
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Назад в админ-панель",
                callback_data=MenuCB(action="admin_panel").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def platform_tariffs_kb(
    tariffs: list[PlatformTariff],
    *,
    sbp_enabled: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for tariff in tariffs:
        has_sbp = sbp_enabled and (tariff.price_rub or 0) > 0
        has_stars = (tariff.price_stars or 0) > 0
        if not has_sbp and not has_stars:
            continue
        duration = format_duration(tariff.effective_duration_minutes)
        prices = format_tariff_prices(
            tariff.price_stars,
            tariff.price_rub,
            include_sbp=sbp_enabled,
            include_stars=True,
        )
        builder.button(
            text=f"💼 {tariff.name[:22]} — {prices} ({duration})",
            callback_data=BuyPlatformTariffCB(tariff_id=tariff.id),
        )
    builder.button(
        text="🏠 Главное меню",
        callback_data=MenuCB(action="main"),
    )
    builder.adjust(1)
    return builder.as_markup()


def platform_payment_method_kb(tariff: PlatformTariff) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if (tariff.price_rub or 0) > 0:
        builder.button(
            text=f"📱 Оплатить по СБП ({tariff.price_rub} ₽)",
            callback_data=PlatformPayMethodCB(tariff_id=tariff.id, method="sbp"),
        )
    if (tariff.price_stars or 0) > 0:
        builder.button(
            text=f"⭐ Оплатить Stars ({tariff.price_stars} XTR)",
            callback_data=PlatformPayMethodCB(tariff_id=tariff.id, method="stars"),
        )
    builder.button(
        text="⬅️ Назад к тарифам",
        callback_data=MenuCB(action="platform_access"),
    )
    builder.adjust(1)
    return builder.as_markup()


def platform_sbp_payment_kb(
    payment_url: str,
    payment_id: int,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔗 Перейти к оплате по СБП",
                    url=payment_url,
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Я оплатил — проверить",
                    callback_data=CheckPlatformPaymentCB(payment_id=payment_id).pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К тарифам бота",
                    callback_data=MenuCB(action="platform_access").pack(),
                )
            ],
        ]
    )


def platform_invoice_pay_kb(price_stars: int) -> InlineKeyboardMarkup:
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
                    text="⬅️ К тарифам бота",
                    callback_data=MenuCB(action="platform_access").pack(),
                )
            ],
        ]
    )


def platform_access_granted_kb() -> InlineKeyboardMarkup:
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
        text="🏠 Главное меню",
        callback_data=MenuCB(action="main"),
    )
    builder.adjust(1)
    return builder.as_markup()


def renew_platform_access_kb(
    *,
    button_text: str = "🔄 Продлить доступ к боту",
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=button_text,
        callback_data=MenuCB(action="platform_access"),
    )
    return builder.as_markup()


def super_admin_saas_owners_kb(
    subscriptions: list[PlatformSubscription],
    *,
    offset: int,
    total_count: int,
    page_size: int = 10,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for sub in subscriptions:
        if sub.user is not None:
            label = (
                f"@{sub.user.username}"
                if sub.user.username
                else f"{sub.user.full_name[:18]} ({sub.user.telegram_id})"
            )
        else:
            label = f"User #{sub.user_id}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🚫 Аннулировать: {label[:32]}",
                    callback_data=RevokePlatformSubCB(
                        user_id=sub.user_id,
                        confirm=False,
                        offset=offset,
                    ).pack(),
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if offset > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Пред.",
                callback_data=SuperAdminCB(
                    action="saas_owners",
                    target_id=max(0, offset - page_size),
                ).pack(),
            )
        )
    if offset + page_size < total_count:
        nav_row.append(
            InlineKeyboardButton(
                text="След. ➡️",
                callback_data=SuperAdminCB(
                    action="saas_owners",
                    target_id=offset + page_size,
                ).pack(),
            )
        )
    if nav_row:
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🔍 Аннулировать по ID / @username",
                callback_data=SuperAdminCB(action="saas_revoke_manual").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ К тарифам бота",
                callback_data=SuperAdminCB(action="saas_tariffs").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def super_admin_revoke_platform_confirm_kb(
    user_id: int,
    *,
    offset: int = 0,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✅ Да, аннулировать доступ",
        callback_data=RevokePlatformSubCB(
            user_id=user_id,
            confirm=True,
            offset=offset,
        ),
    )
    builder.button(
        text="⬅️ Назад",
        callback_data=SuperAdminCB(action="saas_owners", target_id=offset),
    )
    builder.adjust(1)
    return builder.as_markup()
