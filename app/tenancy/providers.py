"""Where tenant configs come from.

TENANT_PROVIDER selects the source:
  env  (default) one tenant built from the environment: the current single-tenant behaviour, unchanged.
  Other sources (a local JSON file for development, EM) are added behind the same interface.
"""

import os
import threading
from typing import Optional, Protocol

from app.tenancy.models import EnvTenantConfig, TenantConfig, TenantStatus

#: GUID of the environment tenant when TENANT_GUID is not set.
DEFAULT_ENV_TENANT_GUID = "env"


class TenantConfigProvider(Protocol):
    """The contract every tenant source implements. Returns None when nothing matches."""

    def get(self, guid: str) -> Optional[TenantConfig]: ...

    def get_by_host(self, host: str) -> Optional[TenantConfig]: ...

    def get_by_reseller_id(self, reseller_id: str) -> Optional[TenantConfig]: ...

    def list_live(self) -> list[TenantConfig]: ...

    def default_tenant(self) -> Optional[TenantConfig]:
        """The tenant used when a request or job names none: the env tenant in single-tenant mode, else None."""
        ...


class EnvTenantProvider:
    """Exactly one tenant, configured by environment variables (one deployment per client, as today)."""

    def __init__(self):
        self._tenant = EnvTenantConfig(
            guid=os.getenv("TENANT_GUID") or DEFAULT_ENV_TENANT_GUID,
            status=TenantStatus.LIVE,
        )

    def get(self, guid: str) -> Optional[TenantConfig]:
        return self._tenant if guid and guid == self._tenant.guid else None

    def get_by_host(self, host: str) -> Optional[TenantConfig]:
        # The environment tenant owns no API address; callers fall back to default_tenant().
        return None

    def get_by_reseller_id(self, reseller_id: str) -> Optional[TenantConfig]:
        own = self._tenant.reseller_id
        return self._tenant if reseller_id and own and reseller_id == own else None

    def list_live(self) -> list[TenantConfig]:
        return [self._tenant]

    def default_tenant(self) -> Optional[TenantConfig]:
        return self._tenant


_PROVIDERS = {
    "env": EnvTenantProvider,
}

_provider: Optional[TenantConfigProvider] = None
_provider_lock = threading.Lock()


def get_tenant_provider() -> TenantConfigProvider:
    """The configured provider, built once (TENANT_PROVIDER, default "env")."""
    global _provider
    if _provider is None:
        with _provider_lock:
            if _provider is None:
                name = (os.getenv("TENANT_PROVIDER") or "env").strip().lower()
                factory = _PROVIDERS.get(name)
                if factory is None:
                    raise ValueError(f"Unknown TENANT_PROVIDER '{name}'. Known: {', '.join(sorted(_PROVIDERS))}")
                _provider = factory()
    return _provider


def set_tenant_provider(provider: Optional[TenantConfigProvider]) -> None:
    """Replace the provider (tests), or pass None to rebuild it from TENANT_PROVIDER on next use."""
    global _provider
    with _provider_lock:
        _provider = provider
