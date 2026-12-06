from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    """Return current UTC time as a naive datetime compatible with SQLite and PostgreSQL."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SubscriptionStatus(StrEnum):
    """Allowed subscription lifecycle statuses."""

    ACTIVE = "active"
    EXPIRED = "expired"


class PaymentStatus(StrEnum):
    """Allowed payment lifecycle statuses."""

    PENDING = "pending"
    PAID = "paid"
    CANCELED = "canceled"
    FAILED = "failed"
    REFUNDED = "refunded"


class PaymentProvider(StrEnum):
    """Supported payment providers."""

    STARS = "stars"
    SBP = "sbp"


class PaymentScope(StrEnum):
    """Scope of a payment: private channel subscription or platform SaaS access."""

    CHANNEL = "channel"
    PLATFORM = "platform"


class Base(AsyncAttrs, DeclarativeBase):
    """Base SQLAlchemy 2.0 declarative class."""


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(
        BigInteger,
        unique=True,
        index=True,
        nullable=False,
    )
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    channels: Mapped[list[Channel]] = relationship(
        "Channel",
        back_populates="owner",
        cascade="all, delete-orphan",
    )
    subscriptions: Mapped[list[Subscription]] = relationship(
        "Subscription",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    payments: Mapped[list[Payment]] = relationship(
        "Payment",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    platform_subscription: Mapped[PlatformSubscription | None] = relationship(
        "PlatformSubscription",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )


class Channel(Base):
    __tablename__ = "channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    tg_channel_id: Mapped[int] = mapped_column(
        BigInteger,
        unique=True,
        index=True,
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_public: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    yookassa_shop_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    yookassa_secret_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def has_yookassa(self) -> bool:
        return bool(self.yookassa_shop_id and self.yookassa_secret_key_enc)

    owner: Mapped[User] = relationship("User", back_populates="channels")
    tariffs: Mapped[list[Tariff]] = relationship(
        "Tariff",
        back_populates="channel",
        cascade="all, delete-orphan",
        order_by=lambda: [Tariff.price_stars.asc(), Tariff.id.asc()],
    )
    subscriptions: Mapped[list[Subscription]] = relationship(
        "Subscription",
        back_populates="channel",
        cascade="all, delete-orphan",
    )
    payments: Mapped[list[Payment]] = relationship(
        "Payment",
        back_populates="channel",
        cascade="all, delete-orphan",
    )


class Tariff(Base):
    __tablename__ = "tariffs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("channels.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    price_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_rub: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_minutes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    @property
    def effective_duration_minutes(self) -> int:
        if self.duration_minutes > 0:
            return self.duration_minutes
        if self.duration_days > 0:
            return self.duration_days * 1440
        return 0

    channel: Mapped[Channel] = relationship("Channel", back_populates="tariffs")
    subscriptions: Mapped[list[Subscription]] = relationship(
        "Subscription",
        back_populates="tariff",
    )
    payments: Mapped[list[Payment]] = relationship(
        "Payment",
        back_populates="tariff",
    )


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        Index("ix_subscriptions_status_expires_at", "status", "expires_at"),
        Index("ix_subscriptions_user_channel_status", "user_id", "channel_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    channel_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("channels.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    tariff_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("tariffs.id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        default=SubscriptionStatus.ACTIVE.value,
        index=True,
        nullable=False,
    )
    reminded_3d: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    user: Mapped[User] = relationship("User", back_populates="subscriptions")
    channel: Mapped[Channel] = relationship("Channel", back_populates="subscriptions")
    tariff: Mapped[Tariff] = relationship("Tariff", back_populates="subscriptions")
    payments: Mapped[list[Payment]] = relationship(
        "Payment",
        back_populates="subscription",
    )


class PlatformTariff(Base):
    """SaaS tariff plan granting channel-owner access to the bot."""

    __tablename__ = "platform_tariffs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    price_rub: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_minutes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    @property
    def effective_duration_minutes(self) -> int:
        if self.duration_minutes > 0:
            return self.duration_minutes
        if self.duration_days > 0:
            return self.duration_days * 1440
        return 0

    subscriptions: Mapped[list[PlatformSubscription]] = relationship(
        "PlatformSubscription",
        back_populates="tariff",
    )
    payments: Mapped[list[Payment]] = relationship(
        "Payment",
        back_populates="platform_tariff",
    )


class PlatformSubscription(Base):
    """Purchased or granted owner access to the bot's SaaS features."""

    __tablename__ = "platform_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        nullable=False,
    )
    tariff_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("platform_tariffs.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        default=SubscriptionStatus.ACTIVE.value,
        index=True,
        nullable=False,
    )
    reminded_3d: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped[User] = relationship("User", back_populates="platform_subscription")
    tariff: Mapped[PlatformTariff | None] = relationship(
        "PlatformTariff",
        back_populates="subscriptions",
    )


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        Index("ix_payments_channel_status_created_at", "channel_id", "status", "created_at"),
        Index("ix_payments_scope_status_created_at", "payment_scope", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payment_scope: Mapped[str] = mapped_column(
        String(16),
        default=PaymentScope.CHANNEL.value,
        server_default=PaymentScope.CHANNEL.value,
        index=True,
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    channel_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("channels.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    tariff_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("tariffs.id", ondelete="RESTRICT"),
        index=True,
        nullable=True,
    )
    platform_tariff_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("platform_tariffs.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    subscription_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("subscriptions.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    provider: Mapped[str] = mapped_column(
        String(32),
        default=PaymentProvider.STARS.value,
        server_default=PaymentProvider.STARS.value,
        index=True,
        nullable=False,
    )
    currency: Mapped[str] = mapped_column(String(8), default="XTR", nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    external_payment_id: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        index=True,
        nullable=False,
    )
    payment_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        default=PaymentStatus.PENDING.value,
        index=True,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow,
        server_default=func.now(),
        nullable=False,
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped[User] = relationship("User", back_populates="payments")
    channel: Mapped[Channel | None] = relationship("Channel", back_populates="payments")
    tariff: Mapped[Tariff | None] = relationship("Tariff", back_populates="payments")
    platform_tariff: Mapped[PlatformTariff | None] = relationship(
        "PlatformTariff",
        back_populates="payments",
    )
    subscription: Mapped[Subscription | None] = relationship(
        "Subscription",
        back_populates="payments",
    )


class FSMState(Base):
    """Persistent FSM state storage for stateless Serverless environments."""

    __tablename__ = "fsm_states"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    state: Mapped[str | None] = mapped_column(String(255), nullable=True)
    data: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
