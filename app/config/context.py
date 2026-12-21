import os
from contextvars import ContextVar

from app.models.user import UserModel

language_context: ContextVar[str] = ContextVar("language_context", default="en")
currency_context: ContextVar[str] = ContextVar("currency_context", default=os.getenv("DEFAULT_CURRENCY", "USD"))
device_id_context: ContextVar[str | None] = ContextVar("device_id_context", default=None)
auth_user_context: ContextVar[UserModel | None] = ContextVar("auth_user_context", default=None)


def context_currency() -> str:
    """currency_context's value. Single-tenant mode: exactly currency_context.get() (its default was read from
    DEFAULT_CURRENCY at import). Multi-tenant mode: a value set in this context, else the current tenant's
    DEFAULT_CURRENCY setting (default "USD"), read now."""
    from app.config.helper import _env_mode, get_env_or_tenant_setting
    if _env_mode():
        return currency_context.get()
    value = currency_context.get(None)
    return value if value is not None else get_env_or_tenant_setting("DEFAULT_CURRENCY", "USD")
