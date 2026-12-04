from __future__ import annotations

import json
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.database.models import FSMState


class PostgresFSMStorage(BaseStorage):
    """PostgreSQL-backed aiogram FSM storage optimized for Serverless deployments."""

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self._session_maker = session_maker

    @staticmethod
    def _build_key(key: StorageKey) -> str:
        business_id = getattr(key, "business_connection_id", None) or ""
        return (
            f"{key.bot_id}:{key.chat_id}:{key.user_id}:"
            f"{key.thread_id or 0}:{business_id}:{key.destiny}"
        )

    @staticmethod
    def _parse_data(raw: str | None) -> dict[str, Any]:
        if not raw or raw == "{}":
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _serialize_data(data: dict[str, Any]) -> str:
        if not data:
            return "{}"
        return json.dumps(dict(data), ensure_ascii=False, sort_keys=True)

    async def get_state_and_data(
        self,
        key: StorageKey,
    ) -> tuple[str | None, dict[str, Any]]:
        """Fetch FSM state and payload in a single database round-trip."""
        storage_key = self._build_key(key)
        stmt = select(FSMState.state, FSMState.data).where(FSMState.key == storage_key)
        async with self._session_maker() as session:
            row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None, {}
        return row.state, self._parse_data(row.data)

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        storage_key = self._build_key(key)
        state_value = state.state if isinstance(state, State) else state

        async with self._session_maker() as session:
            if state_value is None:
                row = (
                    await session.execute(
                        select(FSMState.state, FSMState.data).where(FSMState.key == storage_key)
                    )
                ).one_or_none()
                if row is None:
                    return
                if not row.data or row.data == "{}":
                    await session.execute(delete(FSMState).where(FSMState.key == storage_key))
                    await session.commit()
                    return
                if row.state is None:
                    return
                await session.execute(
                    update(FSMState)
                    .where(FSMState.key == storage_key)
                    .values(state=None)
                )
                await session.commit()
                return

            stmt = (
                pg_insert(FSMState)
                .values(key=storage_key, state=state_value, data="{}")
                .on_conflict_do_update(
                    index_elements=[FSMState.key],
                    set_={"state": state_value},
                    where=FSMState.state.is_distinct_from(state_value),
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def get_state(self, key: StorageKey) -> str | None:
        storage_key = self._build_key(key)
        stmt = select(FSMState.state).where(FSMState.key == storage_key)
        async with self._session_maker() as session:
            return await session.scalar(stmt)

    async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
        storage_key = self._build_key(key)
        serialized = self._serialize_data(data)
        is_empty = serialized == "{}"

        async with self._session_maker() as session:
            row = (
                await session.execute(
                    select(FSMState.state, FSMState.data).where(FSMState.key == storage_key)
                )
            ).one_or_none()

            if is_empty:
                if row is None:
                    return
                if row.state is None:
                    await session.execute(delete(FSMState).where(FSMState.key == storage_key))
                    await session.commit()
                    return
                if row.data == "{}":
                    return
                await session.execute(
                    update(FSMState)
                    .where(FSMState.key == storage_key)
                    .values(data="{}")
                )
                await session.commit()
                return

            if row is not None and row.data == serialized:
                return

            stmt = (
                pg_insert(FSMState)
                .values(key=storage_key, state=None, data=serialized)
                .on_conflict_do_update(
                    index_elements=[FSMState.key],
                    set_={"data": serialized},
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        storage_key = self._build_key(key)
        stmt = select(FSMState.data).where(FSMState.key == storage_key)
        async with self._session_maker() as session:
            raw = await session.scalar(stmt)
        return self._parse_data(raw)

    async def close(self) -> None:
        # Engine lifecycle is managed by BotRuntime.
        return None
