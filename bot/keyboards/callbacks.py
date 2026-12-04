from aiogram.filters.callback_data import CallbackData


class MenuCB(CallbackData, prefix="menu"):
    """Top-level navigation and FSM cancellation callbacks."""

    action: str


class OwnerChannelCB(CallbackData, prefix="och"):
    """Channel management actions for channel owners."""

    action: str
    channel_id: int


class OwnerTariffCB(CallbackData, prefix="otf"):
    """Tariff management actions for channel owners."""

    action: str
    channel_id: int
    tariff_id: int


class TariffDurationCB(CallbackData, prefix="tdur"):
    """Tariff duration selection during tariff creation FSM."""

    days: int


class SubscriberChannelCB(CallbackData, prefix="sch"):
    """Open subscriber paywall/tariff list for a specific channel."""

    channel_id: int


class SubscriberInviteCB(CallbackData, prefix="sinv"):
    """Generate a fresh single-use invite link for an active subscriber."""

    channel_id: int


class CatalogPageCB(CallbackData, prefix="catp"):
    """Pagination for the public channel catalog."""

    page: int = 1


class BuyTariffCB(CallbackData, prefix="buy"):
    """Select a tariff for payment."""

    channel_id: int
    tariff_id: int


class PayMethodCB(CallbackData, prefix="pmth"):
    """Select payment method ('sbp' or 'stars') for a chosen tariff."""

    channel_id: int
    tariff_id: int
    method: str


class CheckPaymentCB(CallbackData, prefix="chkpay"):
    """Check status of a pending SBP payment."""

    payment_id: int


class OwnerSubscribersCB(CallbackData, prefix="osub"):
    """Paginated active subscribers list for a channel owner."""

    channel_id: int
    page: int = 1


class GrantAccessTariffCB(CallbackData, prefix="gatf"):
    """Select an existing tariff when manually granting access."""

    channel_id: int
    tariff_id: int


class GrantAccessDaysCB(CallbackData, prefix="gady"):
    """Select preset duration in days (0 = lifetime) when manually granting access."""

    channel_id: int
    days: int


class GrantAccessActionCB(CallbackData, prefix="gact"):
    """Auxiliary actions in manual access grant FSM (e.g., custom days input)."""

    action: str
    channel_id: int


class SuperAdminCB(CallbackData, prefix="sadm"):
    """Actions in the platform super-admin (/admin) dashboard."""

    action: str
    target_id: int = 0
