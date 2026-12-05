from __future__ import annotations

from aiogram.types import (
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
)

CONNECT_CHANNEL_CANCEL_TEXT = "❌ Отмена"
REQUEST_CHANNEL_ID = 1
REQUEST_GROUP_ID = 2


def select_channel_reply_kb() -> ReplyKeyboardMarkup:
    """Native Telegram chat picker ReplyKeyboardMarkup (works with has_protected_content)."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text="📢 Выбрать канал",
                    request_chat=KeyboardButtonRequestChat(
                        request_id=REQUEST_CHANNEL_ID,
                        chat_is_channel=True,
                    ),
                )
            ],
            [
                KeyboardButton(
                    text="👥 Выбрать группу / чат",
                    request_chat=KeyboardButtonRequestChat(
                        request_id=REQUEST_GROUP_ID,
                        chat_is_channel=False,
                    ),
                )
            ],
            [KeyboardButton(text=CONNECT_CHANNEL_CANCEL_TEXT)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder="Выберите канал кнопкой или введите ID (-100...) / @username",
    )
