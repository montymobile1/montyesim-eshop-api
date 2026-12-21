"""A stand-in for a per-tenant object, for code that stores the object once (at import / in a constructor).

    self.__esim_hub_service = esim_hub_service_instance()   # a service built at import, outside any tenant

In multi-tenant mode the factory returns tenant_bound("esim_hub_service", build) instead of a real object: every
attribute read on the proxy resolves the CURRENT tenant's real object (tenant_resource(name, build), built once
per tenant and settings version) and reads the attribute there. So a service created once keeps working for
every tenant, and never with another tenant's object:

  * methods (sync or async) are bound methods of the tenant's real object, looked up when they are read:
    `await proxy.get_regions()` runs on the tenant current at that moment;
  * isinstance(proxy, EsimHubService) is True when the current tenant's object is one (__class__ is forwarded);
  * nothing is resolved when the proxy is built, so building one needs no tenant (import time is fine); using
    it outside any tenant raises NoTenantError, never falls back to another tenant.

Only for multi-tenant mode: in single-tenant mode the factories keep returning the real object, as before.
Values a method returns (e.g. a sub-object) are the tenant's real ones; do not keep them across requests.
"""

from typing import Any, Callable, TypeVar

from app.tenancy.models import TenantConfig
from app.tenancy.resources import tenant_resource

T = TypeVar("T")

_SLOTS = ("_tenant_bound_name", "_tenant_bound_factory")


class TenantBoundProxy:
    """Forwards attribute access to the current tenant's `name` object. Build it with tenant_bound()."""

    __slots__ = _SLOTS

    def __init__(self, name: str, factory: Callable[[TenantConfig], Any]):
        object.__setattr__(self, "_tenant_bound_name", name)
        object.__setattr__(self, "_tenant_bound_factory", factory)

    def tenant_target(self) -> Any:
        """The current tenant's real object (NoTenantError when no tenant is set)."""
        return tenant_resource(object.__getattribute__(self, "_tenant_bound_name"),
                               object.__getattribute__(self, "_tenant_bound_factory"))

    def __getattr__(self, attribute: str) -> Any:
        # Called only for names not found on the proxy itself: everything of the real object.
        return getattr(self.tenant_target(), attribute)

    def __setattr__(self, attribute: str, value: Any) -> None:
        if attribute in _SLOTS:
            object.__setattr__(self, attribute, value)
        else:
            setattr(self.tenant_target(), attribute, value)

    def __delattr__(self, attribute: str) -> None:
        delattr(self.tenant_target(), attribute)

    @property
    def __class__(self):  # noqa: D401 - lets isinstance() see the real object's class
        from app.tenancy.models import NoTenantError
        try:
            return type(self.tenant_target())
        except NoTenantError:
            # Outside any tenant (e.g. a type check at import): the proxy is just a proxy.
            return TenantBoundProxy

    def __repr__(self) -> str:
        return f"<TenantBoundProxy {object.__getattribute__(self, '_tenant_bound_name')}>"

    def __bool__(self) -> bool:
        return True


def tenant_bound(name: str, factory: Callable[[TenantConfig], T]) -> T:
    """A proxy to the current tenant's `name` object, built with factory(tenant) on first use per tenant.

    factory runs inside the tenant's scope, so it may read get_secret / get_setting / get_config.
    """
    return TenantBoundProxy(name, factory)  # type: ignore[return-value]
