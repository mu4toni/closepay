from aiogram import Dispatcher

from bot.handlers import admin_channel, platform_billing, subscriber, super_admin


def register_routers(dp: Dispatcher) -> None:
    """Register all feature routers in deterministic priority order.

    ``super_admin.router`` is registered first for super-admin ``/admin`` commands,
    ``platform_billing.router`` is registered before ``subscriber.router`` so that
    platform SaaS Stars invoices (``plat:<tariff_id>``) are intercepted before
    generic channel subscription payment handlers, and ``subscriber.router`` is
    registered before ``admin_channel.router`` so that deep-linked ``/start ch_<id>``
    commands are intercepted before plain ``/start``.
    """
    dp.include_router(super_admin.router)
    dp.include_router(platform_billing.router)
    dp.include_router(subscriber.router)
    dp.include_router(admin_channel.router)
