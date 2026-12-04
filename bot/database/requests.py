from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from bot.database.models import (
    Channel,
    Payment,
    PaymentProvider,
    PaymentStatus,
    Subscription,
    SubscriptionStatus,
    Tariff,
    User,
)
from bot.utils.formatting import utcnow


@dataclass(slots=True)
class TariffStat:
    tariff_id: int
    name: str
    price_stars: int | None
    duration_days: int
    is_active: bool
    active_subscribers: int
    total_subscriptions: int
    price_rub: int | None = None


@dataclass(slots=True)
class ChannelStats:
    active_subscribers: int
    lifetime_subscribers: int
    expiring_soon_subscribers: int
    expired_subscriptions: int
    total_subscriptions: int
    tariffs: list[TariffStat]
    total_revenue_stars: int = 0
    revenue_30d_stars: int = 0
    total_revenue_rub: int = 0
    revenue_30d_rub: int = 0


@dataclass(slots=True)
class PlatformStats:
    total_users: int
    total_channels: int
    active_channels: int
    active_subscriptions: int
    total_revenue_stars: int = 0
    revenue_30d_stars: int = 0
    total_revenue_rub: int = 0
    revenue_30d_rub: int = 0


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


async def get_user_by_id(session: AsyncSession, user_id: int) -> User | None:
    stmt = select(User).where(User.id == user_id)
    return await session.scalar(stmt)


async def get_user_by_telegram_id(session: AsyncSession, telegram_id: int) -> User | None:
    stmt = select(User).where(User.telegram_id == telegram_id)
    return await session.scalar(stmt)


async def get_user_by_username(session: AsyncSession, username: str) -> User | None:
    """Case-insensitive lookup of a user by Telegram @username."""
    clean_username = username.strip().lstrip("@").lower()
    if not clean_username:
        return None
    stmt = (
        select(User)
        .where(User.username.is_not(None), func.lower(User.username) == clean_username)
        .order_by(User.id.desc())
        .limit(1)
    )
    return await session.scalar(stmt)


async def is_user_admin(
    session: AsyncSession,
    telegram_id: int,
    root_admin_ids: Collection[int],
) -> bool:
    """Return True if user is a root admin in ADMIN_IDS or has ``is_admin=True`` in DB."""
    if telegram_id in root_admin_ids:
        return True
    user = await get_user_by_telegram_id(session, telegram_id)
    return bool(user is not None and user.is_admin)


async def get_admin_users(
    session: AsyncSession,
    root_admin_ids: Collection[int],
) -> list[User]:
    """Return all users with ``is_admin=True`` or ``telegram_id`` in ``root_admin_ids``."""
    root_ids = list(root_admin_ids)
    condition = (
        or_(User.is_admin.is_(True), User.telegram_id.in_(root_ids))
        if root_ids
        else User.is_admin.is_(True)
    )
    stmt = select(User).where(condition).order_by(User.id.asc())
    result = await session.scalars(stmt)
    return list(result.all())


async def set_user_admin_status(
    session: AsyncSession,
    identifier: str,
    is_admin: bool,
) -> User | None:
    """Find user by numeric telegram_id or @username (case-insensitive) and update ``is_admin``."""
    cleaned = identifier.strip()
    if not cleaned:
        return None

    user: User | None = None
    if cleaned.isdigit():
        user = await get_user_by_telegram_id(session, int(cleaned))
    else:
        user = await get_user_by_username(session, cleaned)

    if user is None:
        return None

    user.is_admin = is_admin
    await session.commit()
    await session.refresh(user)
    return user


async def upsert_user(
    session: AsyncSession,
    *,
    telegram_id: int,
    username: str | None,
    full_name: str,
) -> User:
    """Create or update a Telegram user safely under concurrent requests."""
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is not None:
        changed = False
        if user.username != username:
            user.username = username
            changed = True
        if user.full_name != full_name:
            user.full_name = full_name
            changed = True
        if changed:
            await session.commit()
        return user

    user = User(
        telegram_id=telegram_id,
        username=username,
        full_name=full_name,
    )
    try:
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user
    except IntegrityError:
        await session.rollback()
        existing = await get_user_by_telegram_id(session, telegram_id)
        if existing is None:
            raise
        existing.username = username
        existing.full_name = full_name
        await session.commit()
        return existing


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------


async def get_channel_by_tg_id(session: AsyncSession, tg_channel_id: int) -> Channel | None:
    stmt = select(Channel).where(Channel.tg_channel_id == tg_channel_id)
    return await session.scalar(stmt)


async def get_channel_by_id(
    session: AsyncSession,
    channel_id: int,
    *,
    include_tariffs: bool = False,
) -> Channel | None:
    stmt = select(Channel).where(Channel.id == channel_id)
    if include_tariffs:
        stmt = stmt.options(selectinload(Channel.tariffs))
    return await session.scalar(stmt)


async def get_owner_channel(
    session: AsyncSession,
    channel_id: int,
    owner_id: int,
    *,
    include_tariffs: bool = False,
) -> Channel | None:
    stmt = select(Channel).where(
        Channel.id == channel_id,
        Channel.owner_id == owner_id,
    )
    if include_tariffs:
        stmt = stmt.options(selectinload(Channel.tariffs))
    return await session.scalar(stmt)


async def get_owner_channels(session: AsyncSession, owner_id: int) -> list[Channel]:
    stmt = (
        select(Channel)
        .where(Channel.owner_id == owner_id)
        .order_by(Channel.is_active.desc(), Channel.id.desc())
    )
    result = await session.scalars(stmt)
    return list(result.all())


async def get_all_channels(
    session: AsyncSession,
    *,
    limit: int = 20,
    offset: int = 0,
) -> list[Channel]:
    """Fetch channels across the platform with owner relation preloaded."""
    stmt = (
        select(Channel)
        .options(joinedload(Channel.owner))
        .order_by(Channel.id.desc())
        .offset(max(0, offset))
        .limit(max(1, limit))
    )
    result = await session.scalars(stmt)
    return list(result.all())


async def count_all_channels(session: AsyncSession) -> int:
    """Count total number of channels on the platform."""
    return int((await session.scalar(select(func.count(Channel.id)))) or 0)


async def get_public_channels(
    session: AsyncSession,
    *,
    limit: int = 10,
    offset: int = 0,
) -> list[Channel]:
    """Return active, public channels that have at least one active tariff."""
    stmt = (
        select(Channel)
        .options(selectinload(Channel.tariffs))
        .where(
            Channel.is_active.is_(True),
            Channel.is_public.is_(True),
            Channel.tariffs.any(Tariff.is_active.is_(True)),
        )
        .order_by(Channel.id.desc())
        .offset(max(0, offset))
        .limit(max(1, limit))
    )
    result = await session.scalars(stmt)
    return list(result.all())


async def count_public_channels(session: AsyncSession) -> int:
    """Count active, public channels that have at least one active tariff."""
    stmt = select(func.count(Channel.id)).where(
        Channel.is_active.is_(True),
        Channel.is_public.is_(True),
        Channel.tariffs.any(Tariff.is_active.is_(True)),
    )
    return int((await session.scalar(stmt)) or 0)


async def create_channel(
    session: AsyncSession,
    *,
    owner_id: int,
    tg_channel_id: int,
    title: str,
    description: str | None = None,
) -> Channel:
    channel = Channel(
        owner_id=owner_id,
        tg_channel_id=tg_channel_id,
        title=title,
        description=description,
        is_active=True,
    )
    session.add(channel)
    await session.commit()
    await session.refresh(channel)
    return channel


async def update_channel(
    session: AsyncSession,
    channel: Channel,
    *,
    title: str | None = None,
    description: str | None = None,
    set_description: bool = False,
    is_active: bool | None = None,
    is_public: bool | None = None,
) -> Channel:
    if title is not None:
        channel.title = title
    if set_description:
        channel.description = description
    if is_active is not None:
        channel.is_active = is_active
    if is_public is not None:
        channel.is_public = is_public
    await session.commit()
    await session.refresh(channel)
    return channel


# ---------------------------------------------------------------------------
# Tariffs
# ---------------------------------------------------------------------------


async def create_tariff(
    session: AsyncSession,
    *,
    channel_id: int,
    name: str,
    price_stars: int | None = None,
    price_rub: int | None = None,
    duration_days: int,
) -> Tariff:
    tariff = Tariff(
        channel_id=channel_id,
        name=name,
        price_stars=price_stars if price_stars and price_stars > 0 else None,
        price_rub=price_rub if price_rub and price_rub > 0 else None,
        duration_days=duration_days,
        is_active=True,
    )
    session.add(tariff)
    await session.commit()
    await session.refresh(tariff)
    return tariff


async def get_tariff_by_id(
    session: AsyncSession,
    tariff_id: int,
    *,
    channel_id: int | None = None,
) -> Tariff | None:
    stmt = select(Tariff).where(Tariff.id == tariff_id)
    if channel_id is not None:
        stmt = stmt.where(Tariff.channel_id == channel_id)
    return await session.scalar(stmt)


async def get_channel_tariffs(
    session: AsyncSession,
    channel_id: int,
    *,
    active_only: bool = False,
) -> list[Tariff]:
    stmt = select(Tariff).where(Tariff.channel_id == channel_id)
    if active_only:
        stmt = stmt.where(Tariff.is_active.is_(True))
    stmt = stmt.order_by(Tariff.price_stars.asc(), Tariff.id.asc())
    result = await session.scalars(stmt)
    return list(result.all())


async def toggle_tariff_active(session: AsyncSession, tariff: Tariff) -> Tariff:
    tariff.is_active = not tariff.is_active
    await session.commit()
    await session.refresh(tariff)
    return tariff


async def update_tariff(
    session: AsyncSession,
    tariff: Tariff,
    *,
    name: str | None = None,
    price_stars: int | None = None,
    price_rub: int | None = None,
) -> Tariff:
    """Update mutable tariff attributes (name, Stars price, and/or RUB price)."""
    if name is not None:
        tariff.name = name
    if price_stars is not None:
        tariff.price_stars = price_stars if price_stars > 0 else None
    if price_rub is not None:
        tariff.price_rub = price_rub if price_rub > 0 else None
    await session.commit()
    await session.refresh(tariff)
    return tariff


async def count_tariff_subscriptions(session: AsyncSession, tariff_id: int) -> int:
    """Count all subscription records referencing the given tariff."""
    stmt = select(func.count(Subscription.id)).where(Subscription.tariff_id == tariff_id)
    count = await session.scalar(stmt)
    return int(count or 0)


async def count_tariff_payments(session: AsyncSession, tariff_id: int) -> int:
    """Count all payment records referencing the given tariff."""
    stmt = select(func.count(Payment.id)).where(Payment.tariff_id == tariff_id)
    count = await session.scalar(stmt)
    return int(count or 0)


async def delete_tariff(session: AsyncSession, tariff: Tariff) -> bool:
    """Delete a tariff only if no subscriptions or payments reference it.

    Returns ``True`` when deleted and ``False`` if deletion is blocked by
    existing subscription/payment history.
    """
    if await count_tariff_subscriptions(session, tariff.id) > 0:
        return False
    if await count_tariff_payments(session, tariff.id) > 0:
        return False

    try:
        await session.delete(tariff)
        await session.commit()
        return True
    except IntegrityError:
        await session.rollback()
        return False


async def create_manual_tariff(
    session: AsyncSession,
    *,
    channel_id: int,
    duration_days: int,
) -> Tariff:
    """Create a hidden zero-price tariff for manual grants when a channel has no tariffs."""
    tariff = Tariff(
        channel_id=channel_id,
        name="Ручной доступ",
        price_stars=0,
        duration_days=duration_days,
        is_active=False,
    )
    session.add(tariff)
    await session.commit()
    await session.refresh(tariff)
    return tariff


# ---------------------------------------------------------------------------
# Subscriptions & Statistics
# ---------------------------------------------------------------------------


async def get_active_subscription(
    session: AsyncSession,
    *,
    user_id: int,
    channel_id: int,
    only_non_expired: bool = False,
    now: datetime | None = None,
) -> Subscription | None:
    stmt = select(Subscription).where(
        Subscription.user_id == user_id,
        Subscription.channel_id == channel_id,
        Subscription.status == SubscriptionStatus.ACTIVE.value,
    )
    if only_non_expired:
        current_time = now or utcnow()
        stmt = stmt.where(
            or_(Subscription.expires_at.is_(None), Subscription.expires_at > current_time)
        )
    stmt = stmt.order_by(Subscription.id.desc()).limit(1)
    return await session.scalar(stmt)


async def create_or_extend_subscription(
    session: AsyncSession,
    *,
    user_id: int,
    channel_id: int,
    tariff: Tariff,
    duration_days_override: int | None = None,
    now: datetime | None = None,
) -> tuple[Subscription, bool]:
    """Create a new subscription or extend an existing active subscription.

    Returns a tuple ``(subscription, is_extended)``.
    """
    current_time = now or utcnow()
    effective_days = (
        tariff.duration_days if duration_days_override is None else duration_days_override
    )
    existing = await get_active_subscription(
        session,
        user_id=user_id,
        channel_id=channel_id,
    )

    if existing is not None:
        existing.tariff_id = tariff.id
        if effective_days <= 0 or existing.expires_at is None:
            # Lifetime tariff or already lifetime subscription
            existing.expires_at = None
        else:
            base_time = existing.expires_at if existing.expires_at > current_time else current_time
            existing.expires_at = base_time + timedelta(days=effective_days)
        existing.reminded_3d = False
        await session.commit()
        await session.refresh(existing)
        return existing, True

    expires_at = (
        None if effective_days <= 0 else current_time + timedelta(days=effective_days)
    )
    subscription = Subscription(
        user_id=user_id,
        channel_id=channel_id,
        tariff_id=tariff.id,
        expires_at=expires_at,
        status=SubscriptionStatus.ACTIVE.value,
        reminded_3d=False,
    )
    session.add(subscription)
    await session.commit()
    await session.refresh(subscription)
    return subscription, False


async def get_user_subscriptions(session: AsyncSession, user_id: int) -> list[Subscription]:
    stmt = (
        select(Subscription)
        .options(
            joinedload(Subscription.channel),
            joinedload(Subscription.tariff),
        )
        .where(Subscription.user_id == user_id)
        .order_by(
            case((Subscription.status == SubscriptionStatus.ACTIVE.value, 0), else_=1),
            Subscription.id.desc(),
        )
    )
    result = await session.scalars(stmt)
    return list(result.all())


async def count_active_subscribers(session: AsyncSession, channel_id: int) -> int:
    now = utcnow()
    stmt = select(func.count(Subscription.id)).where(
        Subscription.channel_id == channel_id,
        Subscription.status == SubscriptionStatus.ACTIVE.value,
        or_(Subscription.expires_at.is_(None), Subscription.expires_at > now),
    )
    count = await session.scalar(stmt)
    return int(count or 0)


async def get_channel_active_subscribers_page(
    session: AsyncSession,
    channel_id: int,
    *,
    page: int = 1,
    page_size: int = 10,
) -> tuple[list[Subscription], int, int]:
    """Return ``(subscriptions, total_count, clamped_page)`` of active channel subscribers."""
    now = utcnow()
    safe_page = max(1, page)
    safe_size = max(1, page_size)

    conditions = (
        Subscription.channel_id == channel_id,
        Subscription.status == SubscriptionStatus.ACTIVE.value,
        or_(Subscription.expires_at.is_(None), Subscription.expires_at > now),
    )

    total = int((await session.scalar(select(func.count(Subscription.id)).where(*conditions))) or 0)
    if total == 0:
        return [], 0, 1

    total_pages = (total + safe_size - 1) // safe_size
    clamped_page = min(safe_page, total_pages)
    offset = (clamped_page - 1) * safe_size

    stmt = (
        select(Subscription)
        .options(
            joinedload(Subscription.user),
            joinedload(Subscription.tariff),
        )
        .where(*conditions)
        .order_by(
            case((Subscription.expires_at.is_(None), 1), else_=0),
            Subscription.expires_at.asc(),
            Subscription.id.desc(),
        )
        .offset(offset)
        .limit(safe_size)
    )
    result = await session.scalars(stmt)
    return list(result.all()), total, clamped_page


async def get_channel_stats(session: AsyncSession, channel_id: int) -> ChannelStats:
    now = utcnow()
    soon_threshold = now + timedelta(days=3)

    active_cond = and_(
        Subscription.status == SubscriptionStatus.ACTIVE.value,
        or_(Subscription.expires_at.is_(None), Subscription.expires_at > now),
    )

    summary_stmt = select(
        func.count(Subscription.id).label("total"),
        func.coalesce(func.sum(case((active_cond, 1), else_=0)), 0).label("active"),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            Subscription.status == SubscriptionStatus.ACTIVE.value,
                            Subscription.expires_at.is_(None),
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        ).label("lifetime"),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            Subscription.status == SubscriptionStatus.ACTIVE.value,
                            Subscription.expires_at.is_not(None),
                            Subscription.expires_at > now,
                            Subscription.expires_at <= soon_threshold,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        ).label("expiring_soon"),
        func.coalesce(
            func.sum(
                case(
                    (Subscription.status == SubscriptionStatus.EXPIRED.value, 1),
                    else_=0,
                )
            ),
            0,
        ).label("expired"),
    ).where(Subscription.channel_id == channel_id)

    summary_row = (await session.execute(summary_stmt)).one()

    tariffs_stmt = (
        select(
            Tariff.id,
            Tariff.name,
            Tariff.price_stars,
            Tariff.price_rub,
            Tariff.duration_days,
            Tariff.is_active,
            func.count(Subscription.id).label("total_subs"),
            func.coalesce(func.sum(case((active_cond, 1), else_=0)), 0).label("active_subs"),
        )
        .outerjoin(
            Subscription,
            and_(
                Subscription.tariff_id == Tariff.id,
                Subscription.channel_id == channel_id,
            ),
        )
        .where(Tariff.channel_id == channel_id)
        .group_by(
            Tariff.id,
            Tariff.name,
            Tariff.price_stars,
            Tariff.price_rub,
            Tariff.duration_days,
            Tariff.is_active,
        )
        .order_by(Tariff.price_stars.asc(), Tariff.price_rub.asc(), Tariff.id.asc())
    )

    tariff_rows = (await session.execute(tariffs_stmt)).all()
    tariff_stats = [
        TariffStat(
            tariff_id=row.id,
            name=row.name,
            price_stars=row.price_stars,
            price_rub=row.price_rub,
            duration_days=row.duration_days,
            is_active=row.is_active,
            active_subscribers=int(row.active_subs or 0),
            total_subscriptions=int(row.total_subs or 0),
        )
        for row in tariff_rows
    ]

    revenue_30d_since = now - timedelta(days=30)
    revenue_stmt = select(
        func.coalesce(
            func.sum(
                case((Payment.currency == "XTR", Payment.amount), else_=0)
            ),
            0,
        ).label("total_revenue_stars"),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            Payment.currency == "XTR",
                            Payment.created_at >= revenue_30d_since,
                        ),
                        Payment.amount,
                    ),
                    else_=0,
                )
            ),
            0,
        ).label("revenue_30d_stars"),
        func.coalesce(
            func.sum(
                case((Payment.currency == "RUB", Payment.amount), else_=0)
            ),
            0,
        ).label("total_revenue_rub"),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            Payment.currency == "RUB",
                            Payment.created_at >= revenue_30d_since,
                        ),
                        Payment.amount,
                    ),
                    else_=0,
                )
            ),
            0,
        ).label("revenue_30d_rub"),
    ).where(
        Payment.channel_id == channel_id,
        Payment.status == PaymentStatus.PAID.value,
    )

    revenue_row = (await session.execute(revenue_stmt)).one()

    return ChannelStats(
        active_subscribers=int(summary_row.active or 0),
        lifetime_subscribers=int(summary_row.lifetime or 0),
        expiring_soon_subscribers=int(summary_row.expiring_soon or 0),
        expired_subscriptions=int(summary_row.expired or 0),
        total_subscriptions=int(summary_row.total or 0),
        tariffs=tariff_stats,
        total_revenue_stars=int(revenue_row.total_revenue_stars or 0),
        revenue_30d_stars=int(revenue_row.revenue_30d_stars or 0),
        total_revenue_rub=int(revenue_row.total_revenue_rub or 0),
        revenue_30d_rub=int(revenue_row.revenue_30d_rub or 0),
    )


async def get_platform_stats(session: AsyncSession) -> dict[str, int]:
    """Aggregate platform-wide metrics for the super-admin /admin panel."""
    now = utcnow()
    revenue_30d_since = now - timedelta(days=30)

    total_users = int((await session.scalar(select(func.count(User.id)))) or 0)

    channels_row = (
        await session.execute(
            select(
                func.count(Channel.id).label("total"),
                func.coalesce(
                    func.sum(case((Channel.is_active.is_(True), 1), else_=0)),
                    0,
                ).label("active"),
            )
        )
    ).one()

    active_cond = and_(
        Subscription.status == SubscriptionStatus.ACTIVE.value,
        or_(Subscription.expires_at.is_(None), Subscription.expires_at > now),
    )
    subs_row = (
        await session.execute(
            select(
                func.coalesce(func.sum(case((active_cond, 1), else_=0)), 0).label("active"),
                func.coalesce(
                    func.sum(
                        case(
                            (Subscription.status == SubscriptionStatus.EXPIRED.value, 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("expired"),
            )
        )
    ).one()

    revenue_row = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(
                        case((Payment.currency == "XTR", Payment.amount), else_=0)
                    ),
                    0,
                ).label("total_revenue_stars"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Payment.currency == "XTR",
                                    Payment.created_at >= revenue_30d_since,
                                ),
                                Payment.amount,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("revenue_30d_stars"),
                func.coalesce(
                    func.sum(
                        case((Payment.currency == "RUB", Payment.amount), else_=0)
                    ),
                    0,
                ).label("total_revenue_rub"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Payment.currency == "RUB",
                                    Payment.created_at >= revenue_30d_since,
                                ),
                                Payment.amount,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("revenue_30d_rub"),
            ).where(
                Payment.status == PaymentStatus.PAID.value,
            )
        )
    ).one()

    return {
        "total_users": total_users,
        "total_channels": int(channels_row.total or 0),
        "active_channels": int(channels_row.active or 0),
        "active_subscriptions": int(subs_row.active or 0),
        "expired_subscriptions": int(subs_row.expired or 0),
        "total_revenue_stars": int(revenue_row.total_revenue_stars or 0),
        "revenue_30d_stars": int(revenue_row.revenue_30d_stars or 0),
        "total_revenue_rub": int(revenue_row.total_revenue_rub or 0),
        "revenue_30d_rub": int(revenue_row.revenue_30d_rub or 0),
    }


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------


async def get_payment_by_id(session: AsyncSession, payment_id: int) -> Payment | None:
    """Look up a payment by its primary key ID with related user/channel/tariff."""
    stmt = (
        select(Payment)
        .options(
            joinedload(Payment.user),
            joinedload(Payment.channel),
            joinedload(Payment.tariff),
        )
        .where(Payment.id == payment_id)
    )
    return await session.scalar(stmt)


async def get_payment_by_charge_id(
    session: AsyncSession,
    telegram_payment_charge_id: str,
) -> Payment | None:
    """Look up an existing payment by Telegram's payment charge ID."""
    return await get_payment_by_external_id(session, telegram_payment_charge_id)


async def get_payment_by_external_id(
    session: AsyncSession,
    external_payment_id: str,
) -> Payment | None:
    """Look up an existing payment by external provider payment ID or charge ID."""
    stmt = (
        select(Payment)
        .options(
            joinedload(Payment.user),
            joinedload(Payment.channel),
            joinedload(Payment.tariff),
        )
        .where(Payment.external_payment_id == external_payment_id)
    )
    return await session.scalar(stmt)


async def create_payment(
    session: AsyncSession,
    *,
    user_id: int,
    channel_id: int,
    tariff_id: int,
    amount: int,
    external_payment_id: str | None = None,
    payment_url: str | None = None,
    subscription_id: int | None = None,
    provider: str = PaymentProvider.STARS.value,
    currency: str = "XTR",
    status: str = PaymentStatus.PENDING.value,
    paid_at: datetime | None = None,
) -> Payment:
    """Create a payment record idempotently by ``external_payment_id``."""
    ext_id = external_payment_id or f"pending:{uuid.uuid4().hex}"
    existing = await get_payment_by_external_id(session, ext_id)
    if existing is not None:
        return existing

    resolved_paid_at = paid_at or (utcnow() if status == PaymentStatus.PAID.value else None)
    payment = Payment(
        user_id=user_id,
        channel_id=channel_id,
        tariff_id=tariff_id,
        subscription_id=subscription_id,
        provider=provider,
        currency=currency,
        amount=amount,
        external_payment_id=ext_id,
        payment_url=payment_url,
        status=status,
        paid_at=resolved_paid_at,
    )
    try:
        session.add(payment)
        await session.commit()
        await session.refresh(payment)
        return payment
    except IntegrityError:
        await session.rollback()
        existing = await get_payment_by_external_id(session, ext_id)
        if existing is None:
            raise
        return existing


async def update_payment_external_details(
    session: AsyncSession,
    payment: Payment,
    *,
    external_payment_id: str | None = None,
    payment_url: str | None = None,
    status: str | None = None,
) -> Payment:
    """Update external SBP provider fields and/or status on a payment record."""
    if external_payment_id is not None:
        payment.external_payment_id = external_payment_id
    if payment_url is not None:
        payment.payment_url = payment_url
    if status is not None:
        payment.status = status
    await session.commit()
    await session.refresh(payment)
    return payment


async def mark_payment_paid_and_activate_sub(
    session: AsyncSession,
    payment: Payment,
    *,
    now: datetime | None = None,
) -> tuple[Subscription, bool, bool]:
    """Atomically mark a payment as paid and create/extend its subscription.

    Idempotent: if ``payment.status`` is already ``"paid"`` and
    ``payment.subscription_id`` is set, the subscription is NOT extended again.
    Returns ``(subscription, is_extended, already_paid)``.
    """
    current_time = now or utcnow()

    if payment.status == PaymentStatus.PAID.value and payment.subscription_id is not None:
        existing_sub = await session.scalar(
            select(Subscription).where(Subscription.id == payment.subscription_id)
        )
        if existing_sub is not None:
            return existing_sub, False, True

    tariff = payment.tariff or await get_tariff_by_id(
        session,
        payment.tariff_id,
        channel_id=payment.channel_id,
    )
    if tariff is None:
        raise ValueError(f"Tariff #{payment.tariff_id} not found for payment #{payment.id}")

    subscription, is_extended = await create_or_extend_subscription(
        session,
        user_id=payment.user_id,
        channel_id=payment.channel_id,
        tariff=tariff,
        now=current_time,
    )

    payment.status = PaymentStatus.PAID.value
    payment.subscription_id = subscription.id
    if payment.paid_at is None:
        payment.paid_at = current_time
    await session.commit()
    await session.refresh(payment)
    return subscription, is_extended, False


# ---------------------------------------------------------------------------
# Scheduler Queries
# ---------------------------------------------------------------------------


async def get_expired_subscriptions(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> list[Subscription]:
    """Fetch active subscriptions whose expiration timestamp has already passed."""
    current_time = now or utcnow()
    stmt = (
        select(Subscription)
        .options(
            joinedload(Subscription.user),
            joinedload(Subscription.channel),
            joinedload(Subscription.tariff),
        )
        .where(
            Subscription.status == SubscriptionStatus.ACTIVE.value,
            Subscription.expires_at.is_not(None),
            Subscription.expires_at < current_time,
        )
    )
    result = await session.scalars(stmt)
    return list(result.all())


async def get_subscriptions_to_remind(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    days_ahead: int = 3,
) -> list[Subscription]:
    """Fetch active subscriptions expiring within ``days_ahead`` days not yet reminded."""
    current_time = now or utcnow()
    threshold = current_time + timedelta(days=days_ahead)
    stmt = (
        select(Subscription)
        .options(
            joinedload(Subscription.user),
            joinedload(Subscription.channel),
            joinedload(Subscription.tariff),
        )
        .where(
            Subscription.status == SubscriptionStatus.ACTIVE.value,
            Subscription.expires_at.is_not(None),
            Subscription.expires_at > current_time,
            Subscription.expires_at <= threshold,
            Subscription.reminded_3d.is_(False),
        )
    )
    result = await session.scalars(stmt)
    return list(result.all())


async def mark_subscription_reminded(
    session: AsyncSession,
    subscription: Subscription,
) -> None:
    subscription.reminded_3d = True
    await session.commit()


async def mark_subscription_expired(
    session: AsyncSession,
    subscription: Subscription,
) -> None:
    subscription.status = SubscriptionStatus.EXPIRED.value
    await session.commit()
