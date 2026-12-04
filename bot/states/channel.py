from aiogram.fsm.state import State, StatesGroup


class ConnectChannelStates(StatesGroup):
    """FSM states for connecting a private channel or chat."""

    waiting_for_channel = State()


class CreateTariffStates(StatesGroup):
    """FSM states for creating a new tariff plan for a channel."""

    waiting_for_name = State()
    waiting_for_price = State()
    waiting_for_price_rub = State()
    waiting_for_duration = State()


class EditChannelStates(StatesGroup):
    """FSM states for editing channel description."""

    waiting_for_description = State()


class EditTariffStates(StatesGroup):
    """FSM states for editing an existing tariff's name or prices."""

    waiting_for_name = State()
    waiting_for_price = State()
    waiting_for_price_rub = State()


class GrantAccessStates(StatesGroup):
    """FSM states for manually granting channel access to a user."""

    waiting_for_user = State()
    waiting_for_tariff_or_days = State()
    waiting_for_custom_days = State()


class AdminManageStates(StatesGroup):
    """FSM states for adding a new platform administrator."""

    waiting_for_admin_identifier = State()
