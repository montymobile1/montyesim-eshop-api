"""Caching wrapper around a tenant source (the file provider today, EM later): cache-aside with a TTL.

  * a tenant found by GUID is kept TENANT_CACHE_TTL_SECONDS (default 300);
  * an unknown GUID is remembered as "not found" for TENANT_NOT_FOUND_TTL_SECONDS (default 30), so random
    GUIDs in a header do not hammer the source;
  * concurrent first loads of the same GUID (host, reseller ID) reach the source once (striped locks);
  * host and reseller-ID lookups are cached too (they store the GUID, the tenant itself sits in the GUID cache);
  * invalidate(guid) / invalidate_all() drop cached entries and the tenant's built objects
    (reset_tenant_resources). An EM invalidation webhook calls invalidate(guid) when a client changes.

The env provider is never wrapped: in single-tenant mode nothing is cached, as before.
"""

import os
import threading
import time
import zlib
from typing import Callable, Optional

from app.tenancy.models import TenantConfig
from app.tenancy.providers import TenantConfigProvider
from app.tenancy.resources import reset_tenant_resources

DEFAULT_CACHE_TTL_SECONDS = 300.0
DEFAULT_NOT_FOUND_TTL_SECONDS = 30.0
#: Above this many "not found" entries the expired ones are purged (and all of them if still too many).
MAX_NOT_FOUND_ENTRIES = 10_000
_LOCK_STRIPES = 64

_MISSING = object()


def _seconds_from_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


class _Entry:
    __slots__ = ("value", "expires_at")

    def __init__(self, value, expires_at: float):
        self.value = value
        self.expires_at = expires_at


class TenantRegistry:
    """Implements TenantConfigProvider on top of another provider, with a cache in front of it."""

    def __init__(self, source: TenantConfigProvider, *, ttl_seconds: Optional[float] = None,
                 not_found_ttl_seconds: Optional[float] = None, clock: Callable[[], float] = time.monotonic):
        self._source = source
        self._ttl = ttl_seconds if ttl_seconds is not None else _seconds_from_env(
            "TENANT_CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL_SECONDS)
        self._not_found_ttl = not_found_ttl_seconds if not_found_ttl_seconds is not None else _seconds_from_env(
            "TENANT_NOT_FOUND_TTL_SECONDS", DEFAULT_NOT_FOUND_TTL_SECONDS)
        self._clock = clock
        self._mutex = threading.Lock()  # guards the dicts below (held briefly, never during a source call)
        self._stripes = [threading.Lock() for _ in range(_LOCK_STRIPES)]
        self._by_guid: dict[str, _Entry] = {}       # guid -> TenantConfig | None
        self._by_host: dict[str, _Entry] = {}       # host -> guid | None
        self._by_reseller: dict[str, _Entry] = {}   # reseller id -> guid | None
        self._live: Optional[_Entry] = None         # list[TenantConfig]

    @property
    def source(self) -> TenantConfigProvider:
        return self._source

    # --- internals ------------------------------------------------------------------------------------------

    def _stripe(self, kind: str, key: str) -> threading.Lock:
        return self._stripes[zlib.crc32(f"{kind}:{key}".encode()) % _LOCK_STRIPES]

    def _fresh(self, table: dict[str, _Entry], key: str):
        with self._mutex:
            entry = table.get(key)
            if entry is None:
                return _MISSING
            if entry.expires_at <= self._clock():
                del table[key]
                return _MISSING
            return entry.value

    def _store(self, table: dict[str, _Entry], key: str, value) -> None:
        ttl = self._ttl if value is not None else self._not_found_ttl
        if ttl <= 0:
            return
        with self._mutex:
            table[key] = _Entry(value, self._clock() + ttl)
            if value is None and len(table) > MAX_NOT_FOUND_ENTRIES:
                self._purge(table)

    def _purge(self, table: dict[str, _Entry]) -> None:
        now = self._clock()
        for key in [k for k, e in table.items() if e.expires_at <= now]:
            del table[key]
        if len(table) > MAX_NOT_FOUND_ENTRIES:
            for key in [k for k, e in table.items() if e.value is None]:
                del table[key]

    def _remember_tenant(self, tenant: TenantConfig) -> None:
        self._store(self._by_guid, tenant.guid, tenant)

    def _lookup(self, table: dict[str, _Entry], kind: str, key: str,
                load: Callable[[str], Optional[TenantConfig]]) -> Optional[TenantConfig]:
        """Host / reseller lookups: cache key -> GUID, then the tenant through the GUID cache."""
        guid = self._fresh(table, key)
        if guid is _MISSING:
            with self._stripe(kind, key):
                guid = self._fresh(table, key)
                if guid is _MISSING:
                    tenant = load(key)
                    if tenant is not None:
                        self._remember_tenant(tenant)
                    self._store(table, key, tenant.guid if tenant is not None else None)
                    return tenant
        return self.get(guid) if guid is not None else None

    # --- TenantConfigProvider ---------------------------------------------------------------------------------

    def peek(self, guid: str):
        """The cached result for `guid` without calling the source: a TenantConfig, None (known as not found),
        or registry.MISSING when nothing is cached. Lets async code skip a thread hop on a cache hit."""
        if not guid:
            return None
        return self._fresh(self._by_guid, guid)

    def get(self, guid: str) -> Optional[TenantConfig]:
        if not guid:
            return None
        cached = self._fresh(self._by_guid, guid)
        if cached is not _MISSING:
            return cached
        with self._stripe("guid", guid):
            cached = self._fresh(self._by_guid, guid)
            if cached is not _MISSING:
                return cached
            tenant = self._source.get(guid)
            self._store(self._by_guid, guid, tenant)
            return tenant

    def get_by_host(self, host: str) -> Optional[TenantConfig]:
        key = (host or "").strip().lower()
        if not key:
            return None
        return self._lookup(self._by_host, "host", key, self._source.get_by_host)

    def get_by_reseller_id(self, reseller_id: str) -> Optional[TenantConfig]:
        if not reseller_id:
            return None
        return self._lookup(self._by_reseller, "reseller", reseller_id, self._source.get_by_reseller_id)

    def list_live(self) -> list[TenantConfig]:
        with self._mutex:
            entry = self._live
            if entry is not None and entry.expires_at > self._clock():
                return list(entry.value)
        with self._stripe("live", ""):
            with self._mutex:
                entry = self._live
                if entry is not None and entry.expires_at > self._clock():
                    return list(entry.value)
            tenants = list(self._source.list_live())
            for tenant in tenants:
                self._remember_tenant(tenant)
            if self._ttl > 0:
                with self._mutex:
                    self._live = _Entry(tuple(tenants), self._clock() + self._ttl)
            return tenants

    def default_tenant(self) -> Optional[TenantConfig]:
        return self._source.default_tenant()

    # --- invalidation ---------------------------------------------------------------------------------------

    def invalidate(self, guid: str) -> None:
        """Forget one tenant (EM says its settings changed): cached config, lookups pointing to it, built objects."""
        with self._mutex:
            self._by_guid.pop(guid, None)
            for table in (self._by_host, self._by_reseller):
                for key in [k for k, e in table.items() if e.value == guid or e.value is None]:
                    del table[key]
            self._live = None
        reset_tenant_resources(guid)

    def invalidate_all(self) -> None:
        """Forget every tenant and every built object."""
        with self._mutex:
            self._by_guid.clear()
            self._by_host.clear()
            self._by_reseller.clear()
            self._live = None
        reset_tenant_resources(None)


#: Returned by TenantRegistry.peek when nothing is cached.
MISSING = _MISSING
