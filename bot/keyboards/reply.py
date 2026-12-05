from __future__ import annotations

from aiogram.types import (
    ChatAdministratorRights,
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
)

CONNECT_CHANNEL_CANCEL_TEXT = "❌ Отмена"
REQUEST_CHANNEL_ID = 1
REQUEST_GROUP_ID = 2


def _build_admin_rights(**overrides: bool) -> ChatAdministratorRights:
    """Build ``ChatAdministratorRights`` with all model fields defaulted to ``False``.

    Avoids Pydantic ``ValidationError`` when newer aiogram / Telegram Bot API
    versions add new required boolean fields (e.g. ``can_send_welcome_messages``).
    """
    defaults: dict[str, bool] = {
        name: False for name in ChatAdministratorRights.model_fields
    }
    for key, value in overrides.items():
        if key in defaults:
            defaults[key] = value
    return ChatAdministratorRights(**defaults)


def _owner_min_admin_rights() -> ChatAdministratorRights:
    """Minimum admin rights required for the user selecting their channel or group."""
    return _build_admin_rights(can_manage_chat=True)


def _bot_required_admin_rights() -> ChatAdministratorRights:
    """Minimum admin rights required for the bot (invite links + kick expired users)."""
    return _build_admin_rights(
        can_invite_users=True,
        can_restrict_members=True,
    )


def select_channel_reply_kb() -> ReplyKeyboardMarkup:
    """Native Telegram chat picker ReplyKeyboardMarkup (works with has_protected_content)."""
    user_rights = _owner_min_admin_rights()
    bot_rights = _bot_required_admin_rights()

    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text="📢 Выбрать канал",
                    request_chat=KeyboardButtonRequestChat(
                        request_id=REQUEST_CHANNEL_ID,
                        chat_is_channel=True,
                        bot_is_member=True,
                        user_administrator_rights=user_rights,
                        bot_administrator_rights=bot_rights,
                    ),
                )
            ],
            [
                KeyboardButton(
                    text="👥 Выбрать группу / чат",
                    request_chat=KeyboardButtonRequestChat(
                        request_id=REQUEST_GROUP_ID,
                        chat_is_channel=False,
                        bot_is_member=True,
                        user_administrator_rights=user_rights,
                        bot_administrator_rights=bot_rights,
                    ),
                )
            ],
            [KeyboardButton(text=CONNECT_CHANNEL_CANCEL_TEXT)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder="Выберите канал кнопкой или введите ID (-100...) / @username",
    )
