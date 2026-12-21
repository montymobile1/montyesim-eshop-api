"""Multi-tenant (SaaS) support: the interface the rest of the code uses.

Rules for code that needs a per-client value:
  * connection values and secrets (SUPABASE_URL, STRIPE_SECRET_KEY, a payment gateway's keys, ...):
    get_tenant_setting / get_tenant_secret, never os.getenv directly.
  * business settings stored in the tenant's app_config table: app.config.helper.get_setting, unchanged.
  * a payment sent to an outside gateway: put tenant_payment_metadata() in its metadata, and in the
    gateway's callback call resolve_tenant_for_callback(...) and run the handling inside tenant_scope(...).

With TENANT_PROVIDER=env (the default) there is one tenant built from the environment, so every function
here returns what the code read before: the current flow does not change.
"""

from typing import Mapping, Optional

from app.tenancy.context import bind_current_tenant, current_tenant, current_tenant_or_none, tenant_scope
from app.tenancy.models import (EnvTenantConfig, NoTenantError, TenantConfig, TenantNotFoundError,
                                TenantStatus)
from app.tenancy.resources import reset_tenant_resources, tenant_resource
from app.tenancy.providers import (EnvTenantProvider, TenantConfigProvider, get_tenant_provider,
                                   set_tenant_provider)

#: Key under which the tenant GUID is stored in a payment's metadata (Stripe, LinkAja, Click, ...).
TENANT_METADATA_KEY = "tenant_guid"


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


def tenant_payment_metadata() -> dict[str, str]:
    """Metadata to attach to a payment created at an outside gateway, so its callback finds the tenant."""
    return {TENANT_METADATA_KEY: current_tenant().guid}


def tenant_guid_from_metadata(metadata: Optional[Mapping]) -> Optional[str]:
    """The tenant GUID stored by tenant_payment_metadata(), or None (e.g. a payment created before SaaS)."""
    if not metadata:
        return None
    value = metadata.get(TENANT_METADATA_KEY)
    return str(value) if value else None


def resolve_tenant_for_callback(*, tenant_guid: Optional[str] = None,
                                reseller_id: Optional[str] = None) -> TenantConfig:
    """The tenant an outside callback (payment gateway, MM Hub) belongs to.

    tenant_guid: read from the payment's metadata (tenant_guid_from_metadata).
    reseller_id: sent by MM Hub on its callbacks.
    When neither is given, the provider's default tenant is used (single-tenant mode). A tenant is returned
    whatever its status: a payment already taken must still be completed for a suspended client.
    Raises TenantNotFoundError when a given value matches no tenant, or nothing is given and there is no default.
    """
    provider = get_tenant_provider()
    if tenant_guid:
        tenant = provider.get(tenant_guid)
        if tenant is None:
            raise TenantNotFoundError(f"No tenant with GUID {tenant_guid}")
        return tenant
    if reseller_id:
        tenant = provider.get_by_reseller_id(reseller_id)
        if tenant is None:
            raise TenantNotFoundError("No tenant for the given reseller ID")
        return tenant
    tenant = provider.default_tenant()
    if tenant is None:
        raise TenantNotFoundError("The callback names no tenant and there is no default tenant")
    return tenant


__all__ = [
    "TENANT_METADATA_KEY",
    "EnvTenantConfig",
    "EnvTenantProvider",
    "NoTenantError",
    "TenantConfig",
    "TenantConfigProvider",
    "TenantNotFoundError",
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
    "resolve_tenant_for_callback",
    "set_tenant_provider",
    "tenant_guid_from_metadata",
    "tenant_payment_metadata",
    "tenant_resource",
    "tenant_scope",
]
