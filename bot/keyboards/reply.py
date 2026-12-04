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


def _owner_min_admin_rights() -> ChatAdministratorRights:
    """Minimum admin rights required for the user selecting their channel or group."""
    return ChatAdministratorRights(
        is_anonymous=False,
        can_manage_chat=True,
        can_delete_messages=False,
        can_manage_video_chats=False,
        can_restrict_members=False,
        can_promote_members=False,
        can_change_info=False,
        can_invite_users=False,
        can_post_stories=False,
        can_edit_stories=False,
        can_delete_stories=False,
    )


def _bot_required_admin_rights() -> ChatAdministratorRights:
    """Minimum admin rights required for the bot (invite links + kick expired users)."""
    return ChatAdministratorRights(
        is_anonymous=False,
        can_manage_chat=False,
        can_delete_messages=False,
        can_manage_video_chats=False,
        can_restrict_members=True,
        can_promote_members=False,
        can_change_info=False,
        can_invite_users=True,
        can_post_stories=False,
        can_edit_stories=False,
        can_delete_stories=False,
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
