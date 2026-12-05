from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qsl

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database import requests as db
from bot.database.models import User
from bot.runtime import get_runtime

logger = logging.getLogger(__name__)

_DEFAULT_MAX_AGE_SECONDS = 86400
_MAX_FUTURE_SKEW_SECONDS = 300


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_seconds: int = _DEFAULT_MAX_AGE_SECONDS,
) -> dict[str, Any] | None:
    """Verify Telegram WebApp ``initData`` signature per official Telegram specification.

    Algorithm:
    1. Parse query string key-value pairs and extract ``hash``.
    2. Sort remaining ``key=value`` pairs alphabetically and join with ``\\n``.
    3. Derive ``secret_key = HMAC_SHA256(key="WebAppData", msg=bot_token)``.
    4. Compute ``expected_hash = HMAC_SHA256(key=secret_key, msg=data_check_string).hexdigest()``.
    5. Compare with ``hmac.compare_digest``, validate ``auth_date``, and parse JSON ``user``.

    Returns a dictionary containing parsed payload fields (with ``user`` as a ``dict``
    and ``auth_date`` as an ``int``), or ``None`` if verification fails.
    """
    if not isinstance(init_data, str) or not init_data.strip():
        return None
    if not isinstance(bot_token, str) or not bot_token.strip():
        return None

    try:
        raw_pairs = parse_qsl(init_data.strip(), keep_blank_values=True)
    except ValueError:
        return None

    if not raw_pairs:
        return None

    pairs: dict[str, str] = {}
    for key, value in raw_pairs:
        if key in pairs:
            # Reject duplicate keys to prevent parameter-smuggling ambiguities
            return None
        pairs[key] = value

    received_hash = pairs.pop("hash", "").strip()
    if not received_hash or len(received_hash) != 64:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(
        b"WebAppData",
        bot_token.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    expected_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(received_hash.lower(), expected_hash.lower()):
        return None

    raw_auth_date = pairs.get("auth_date")
    if not raw_auth_date:
        return None
    try:
        auth_date = int(raw_auth_date)
    except ValueError:
        return None

    now_ts = int(time.time())
    if max_age_seconds > 0 and (now_ts - auth_date) > max_age_seconds:
        return None
    if auth_date > (now_ts + _MAX_FUTURE_SKEW_SECONDS):
        return None

    raw_user = pairs.get("user")
    if not raw_user:
        return None
    try:
        user_obj = json.loads(raw_user)
    except (ValueError, TypeError):
        return None

    if not isinstance(user_obj, dict):
        return None

    raw_user_id = user_obj.get("id")
    if (
        isinstance(raw_user_id, bool)
        or not isinstance(raw_user_id, int)
        or raw_user_id <= 0
    ):
        return None

    parsed: dict[str, Any] = dict(pairs)
    parsed["auth_date"] = auth_date
    parsed["user"] = user_obj

    for json_field in ("receiver", "chat"):
        raw_json = pairs.get(json_field)
        if raw_json:
            try:
                parsed[json_field] = json.loads(raw_json)
            except (ValueError, TypeError):
                pass

    return parsed


def _extract_tma_authorization(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "tma" or not token.strip():
        return None
    return token.strip()


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency providing a request-scoped async SQLAlchemy session."""
    runtime = get_runtime()
    if runtime.settings.AUTO_INIT_DB:
        await runtime.ensure_db_initialized()
    async with runtime.session_maker() as session:
        yield session


async def get_webapp_user(
    x_telegram_init_data: str | None = Header(
        default=None,
        alias="X-Telegram-Init-Data",
    ),
    authorization: str | None = Header(
        default=None,
        alias="Authorization",
    ),
    session: AsyncSession = Depends(get_db_session),
) -> User:
    """FastAPI dependency verifying Telegram Mini App initData and returning the DB User."""
    raw_init_data = (x_telegram_init_data or "").strip() or _extract_tma_authorization(
        authorization
    )
    if not raw_init_data:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Telegram WebApp initData header.",
        )

    runtime = get_runtime()
    verified = verify_telegram_init_data(
        raw_init_data,
        runtime.settings.BOT_TOKEN,
    )
    if verified is None:
        logger.warning("Rejected WebApp request with invalid or expired initData.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Telegram WebApp initData.",
        )

    tg_user: dict[str, Any] = verified["user"]
    telegram_id = int(tg_user["id"])
    raw_username = tg_user.get("username")
    username = str(raw_username).strip() if isinstance(raw_username, str) and raw_username.strip() else None

    name_parts = [
        str(part).strip()
        for part in (tg_user.get("first_name"), tg_user.get("last_name"))
        if isinstance(part, str) and part.strip()
    ]
    full_name = " ".join(name_parts) or (f"@{username}" if username else f"User {telegram_id}")

    return await db.upsert_user(
        session,
        telegram_id=telegram_id,
        username=username,
        full_name=full_name,
    )
