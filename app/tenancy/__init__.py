"""Multi-tenant (SaaS) support: the interface the rest of the code uses.

Rules for code that needs a per-client value:
  * connection values and secrets (SUPABASE_URL, STRIPE_SECRET_KEY, a payment gateway's keys, ...):
    get_tenant_setting / get_tenant_secret, never os.getenv directly.
  * business settings stored in the tenant's app_config table: app.config.helper.get_setting, unchanged.
  * a callback from an outside system (payment gateway, MM Hub): nothing to do in the handler. Each client
    registers its callback URLs with the tenant in them (/t/{tenant_guid}/api/v1/callback/...), and the
    middleware (app/tenancy/middleware.py) runs the request inside that tenant: use current_tenant().

With TENANT_PROVIDER=env (the default) there is one tenant built from the environment, so every function
here returns what the code read before: the current flow does not change.
"""

from typing import Optional

from app.tenancy.context import bind_current_tenant, current_tenant, current_tenant_or_none, tenant_scope
from app.tenancy.models import (EnvTenantConfig, NoTenantError, TenantConfig, TenantNotFoundError,
                                TenantSourceUnavailableError, TenantStatus)
from app.tenancy.resources import reset_tenant_resources, tenant_resource
from app.tenancy.providers import (EnvTenantProvider, TenantConfigProvider, get_tenant_provider,
                                   set_tenant_provider)


def is_env_mode() -> bool:
    """True in single-tenant mode (TENANT_PROVIDER=env, the default): code must then behave exactly as before."""
    return isinstance(get_tenant_provider(), EnvTenantProvider)


def get_tenant_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    """A non-secret connection value of the current tenant (env value in single-tenant mode)."""
    return current_tenant().setting(key, default)


def get_tenant_secret(key: str) -> str:
    """A secret of the current tenant. Raises MissingSecretError when it is not set. Never log the value."""
    return current_tenant().secret(key)


def get_optional_tenant_secret(key: str) -> Optional[str]:
    """A secret of the current tenant, or None when it is not set."""
    return current_tenant().optional_secret(key)


__all__ = [
    "EnvTenantConfig",
    "EnvTenantProvider",
    "NoTenantError",
    "TenantConfig",
    "TenantConfigProvider",
    "TenantNotFoundError",
    "TenantSourceUnavailableError",
    "TenantStatus",
    "bind_current_tenant",
    "current_tenant",
    "current_tenant_or_none",
    "get_optional_tenant_secret",
    "get_tenant_provider",
    "get_tenant_secret",
    "get_tenant_setting",
    "is_env_mode",
    "reset_tenant_resources",
    "set_tenant_provider",
    "tenant_resource",
    "tenant_scope",
]
