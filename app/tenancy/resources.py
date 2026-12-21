"""Objects built once per tenant and reused: the tenant's Supabase client, Stripe client, Firebase app, ...

    client = tenant_resource("supabase", lambda tenant: create_client(tenant.setting("SUPABASE_URL"), ...))

In multi-tenant mode the object is built on first use for each tenant and kept until the tenant's
settings_version changes (or reset_tenant_resources is called, e.g. on an EM invalidation event).

In single-tenant (env) mode nothing is cached: the factory runs on every call, exactly as the code did
before, so values read from the environment and test patches keep working the same way.
"""

import threading
from typing import Any, Callable, Optional, TypeVar

from app.tenancy.context import current_tenant
from app.tenancy.models import EnvTenantConfig, TenantConfig

T = TypeVar("T")

# (tenant guid, resource name) -> (settings_version it was built for, object)
_resources: dict[tuple[str, str], tuple[int, Any]] = {}
# Reentrant: a factory may itself use another resource of the same tenant (e.g. the DCB service reads the
# tenant's app_config through its shared Supabase client, also a tenant resource) while this lock is held.
_lock = threading.RLock()


def tenant_resource(name: str, factory: Callable[[TenantConfig], T]) -> T:
    """The current tenant's `name` object, built with factory(tenant) on first use."""
    tenant = current_tenant()
    if isinstance(tenant, EnvTenantConfig):
        return factory(tenant)
    key = (tenant.guid, name)
    with _lock:
        entry = _resources.get(key)
        if entry is not None and entry[0] == tenant.settings_version:
            return entry[1]
        value = factory(tenant)
        _resources[key] = (tenant.settings_version, value)
        return value


def reset_tenant_resources(guid: Optional[str] = None) -> None:
    """Forget cached objects: of one tenant, or of every tenant when guid is None (tests, credential rotation)."""
    with _lock:
        if guid is None:
            _resources.clear()
        else:
            for key in [k for k in _resources if k[0] == guid]:
                del _resources[key]
