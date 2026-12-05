from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timezone

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

logger = logging.getLogger(__name__)

MINUTES_PER_DAY = 1440
MINUTES_PER_MONTH = 30 * MINUTES_PER_DAY  # 43200
MAX_DURATION_MONTHS = 120
MAX_DURATION_DAYS = 3650
MAX_DURATION_MINUTES = 525600

_ZERO_ONLY_RE = re.compile(r"^0+$")
_DURATION_SPACED_RE = re.compile(
    r"^\s*"
    r"(\d+)\s*(?:мес\.?|м|mo(?:nths?)?|m)?\s+"
    r"(\d+)\s*(?:дн\.?|д|days?|d)?\s+"
    r"(\d+)\s*(?:мин\.?|м|min(?:utes?)?)?"
    r"\s*$",
    re.IGNORECASE,
)
_DURATION_COMPACT_RE = re.compile(
    r"^\s*"
    r"(\d+)\s*(?:мес\.?|м)\s*"
    r"(\d+)\s*(?:дн\.?|д)\s*"
    r"(\d+)\s*(?:мин\.?|м)"
    r"\s*$",
    re.IGNORECASE,
)


def utcnow() -> datetime:
    """Return current UTC time as a naive datetime compatible with SQLite and PostgreSQL."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def escape_html(text: str) -> str:
    """Escape text for safe usage with Telegram HTML parse mode."""
    return html.escape(text, quote=True)


def parse_duration_input(raw: str) -> int | None:
    """Parse flexible duration input ``'months days minutes'`` (or ``'0'``) into total minutes.

    Supported formats:
    - ``'0'``, ``'0 0 0'``, ``'0м 0д 0м'``, ``'00м 00д 00м'`` -> ``0`` (lifetime)
    - ``'1 10 10'``, ``'01 10 10'``, ``'0 0 15'``
    - ``'1м 10д 10м'``, ``'1м 10д 10мин'``, ``'1 мес. 10 дн. 10 мин.'``

    Returns ``None`` if the input cannot be parsed or exceeds bounds
    (``months <= 120``, ``days <= 3650``, ``minutes <= 525600``).
    """
    if not isinstance(raw, str):
        return None

    cleaned = raw.strip()
    if not cleaned:
        return None
    if _ZERO_ONLY_RE.fullmatch(cleaned):
        return 0

    match = _DURATION_SPACED_RE.fullmatch(cleaned) or _DURATION_COMPACT_RE.fullmatch(cleaned)
    if match is None:
        return None

    months = int(match.group(1))
    days = int(match.group(2))
    minutes = int(match.group(3))

    if (
        months < 0
        or days < 0
        or minutes < 0
        or months > MAX_DURATION_MONTHS
        or days > MAX_DURATION_DAYS
        or minutes > MAX_DURATION_MINUTES
    ):
        return None

    return (months * MINUTES_PER_MONTH) + (days * MINUTES_PER_DAY) + minutes


def format_duration(total_minutes: int) -> str:
    """Format duration in minutes into a concise Russian label.

    Decomposes into 30-day months (43200 min), days (1440 min), and minutes,
    omitting zero parts. Returns ``'Навсегда'`` when ``total_minutes <= 0``.
    """
    if total_minutes <= 0:
        return "Навсегда"

    months, remainder = divmod(total_minutes, MINUTES_PER_MONTH)
    days, minutes = divmod(remainder, MINUTES_PER_DAY)

    parts: list[str] = []
    if months > 0:
        parts.append(f"{months} мес.")
    if days > 0:
        parts.append(f"{days} дн.")
    if minutes > 0:
        parts.append(f"{minutes} мин.")

    return " ".join(parts) if parts else "Навсегда"


format_duration_minutes = format_duration


def format_datetime(dt: datetime | None) -> str:
    """Format UTC datetime for user-facing display."""
    if dt is None:
        return "Навсегда"
    return dt.strftime("%d.%m.%Y %H:%M UTC")


def format_tariff_prices(
    price_stars: int | None,
    price_rub: int | None = 0,
    *,
    include_sbp: bool = True,
    include_stars: bool = True,
) -> str:
    """Format available tariff prices in RUB (SBP) and/or Telegram Stars."""
    parts: list[str] = []
    if include_sbp and price_rub is not None and price_rub > 0:
        parts.append(f"{price_rub} ₽")
    if include_stars and price_stars is not None and price_stars > 0:
        parts.append(f"{price_stars} ⭐")
    if not parts:
        return "0 ₽" if not include_stars else "0 ⭐"
    return " / ".join(parts)


def build_channel_deeplink(bot_username: str, channel_id: int) -> str:
    """Build subscriber paywall deep link for a channel."""
    return f"https://t.me/{bot_username}?start=ch_{channel_id}"


async def safe_answer_callback(
    callback: CallbackQuery,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    """Answer callback query safely, ignoring stale query errors."""
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        logger.debug("Ignoring callback answer error: %s", exc)


async def safe_edit_text(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    disable_web_page_preview: bool = True,
) -> Message | None:
    """Edit message text safely; fallback to sending a new message if not editable."""
    if message.text is None:
        try:
            return await message.answer(
                text=text,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as send_exc:
            logger.warning("Failed to send message replacing non-text message: %s", send_exc)
            return None

    try:
        result = await message.edit_text(
            text=text,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )
        return result if isinstance(result, Message) else None
    except TelegramBadRequest as exc:
        error_text = str(exc).lower()
        if "message is not modified" in error_text:
            return message
        logger.warning("Failed to edit message %s, sending new one: %s", message.message_id, exc)
        try:
            return await message.answer(
                text=text,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as send_exc:
            logger.warning("Failed to send fallback message: %s", send_exc)
            return None
    except TelegramForbiddenError as exc:
        logger.warning("Bot forbidden to edit message in chat %s: %s", message.chat.id, exc)
        return None
