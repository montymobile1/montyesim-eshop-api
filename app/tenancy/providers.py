"""Where tenant configs come from.

TENANT_PROVIDER selects the source:
  env  (default) one tenant built from the environment: the current single-tenant behaviour, unchanged.
  file a local JSON file (TENANT_CONFIG_FILE, default config/tenants.local.json) holding several tenants,
       for development and tests of multi-tenant mode. See config/tenants.example.json.
  Other sources (EM) are added behind the same interface.

Every source other than env is wrapped in the caching registry (app/tenancy/registry.py) by get_tenant_provider().
"""

import json
import os
import threading
from pathlib import Path
from typing import Any, Optional, Protocol

from loguru import logger

from app.tenancy.models import EnvTenantConfig, TenantConfig, TenantStatus

#: GUID of the environment tenant when TENANT_GUID is not set.
DEFAULT_ENV_TENANT_GUID = "env"

#: File read by TENANT_PROVIDER=file when TENANT_CONFIG_FILE is not set (relative to the working directory).
DEFAULT_TENANT_CONFIG_FILE = "config/tenants.local.json"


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


# --- file provider (development / tests of multi-tenant mode) -------------------------------------------------

class TenantConfigFileError(ValueError):
    """The tenants file is missing or invalid. The message names the file and the place, never a value."""


def normalize_host(host: Optional[str]) -> str:
    """Lower case, no surrounding spaces, no trailing dot."""
    return (host or "").strip().lower().rstrip(".")


def strip_port(host: str) -> str:
    """'api.a.com:8000' -> 'api.a.com', '[::1]:8000' -> '[::1]'; a host without a port is returned as is."""
    if host.startswith("["):
        end = host.find("]")
        return host[:end + 1] if end != -1 else host
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


def _string_map(value: Any, where: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TenantConfigFileError(f"{where} must be an object")
    result = {}
    for key, item in value.items():
        if item is None:
            continue
        if isinstance(item, (dict, list)):
            raise TenantConfigFileError(f"{where}.{key} must be a string, number or boolean")
        result[str(key)] = str(item).lower() if isinstance(item, bool) else str(item)
    return result


def _parse_tenant(raw: Any, index: int, path: Path) -> TenantConfig:
    where = f"{path}: tenants[{index}]"
    if not isinstance(raw, dict):
        raise TenantConfigFileError(f"{where} must be an object")
    guid = raw.get("guid")
    if not isinstance(guid, str) or not guid.strip():
        raise TenantConfigFileError(f"{where}.guid must be a non-empty string")
    try:
        status = TenantStatus(str(raw.get("status", TenantStatus.LIVE.value)).strip().lower())
    except ValueError:
        known = ", ".join(s.value for s in TenantStatus)
        raise TenantConfigFileError(f"{where}.status must be one of: {known}") from None
    try:
        settings_version = int(raw.get("settings_version") or 0)
        db_version = raw.get("db_version")
        db_version = int(db_version) if db_version is not None else None
    except (TypeError, ValueError):
        raise TenantConfigFileError(f"{where}: settings_version and db_version must be integers") from None
    hosts = raw.get("hosts") or []
    if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
        raise TenantConfigFileError(f"{where}.hosts must be a list of strings")
    return TenantConfig(
        guid=guid.strip(),
        status=status,
        settings_version=settings_version,
        db_version=db_version,
        hosts=tuple(normalize_host(h) for h in hosts if normalize_host(h)),
        settings=_string_map(raw.get("settings"), f"{where}.settings"),
        secrets=_string_map(raw.get("secrets"), f"{where}.secrets"),
    )


def load_tenants_file(path: Path) -> list[TenantConfig]:
    """Read and check a tenants file. Raises TenantConfigFileError (naming the file, never a value)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise TenantConfigFileError(
            f"Tenants file not found: {path} (TENANT_PROVIDER=file reads TENANT_CONFIG_FILE, "
            f"default {DEFAULT_TENANT_CONFIG_FILE}; see config/tenants.example.json)") from None
    except OSError as exc:
        raise TenantConfigFileError(f"Tenants file cannot be read: {path} ({exc.__class__.__name__})") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        # Only the position: the decoder's document (which may hold secrets) is never put in the message.
        raise TenantConfigFileError(
            f"Tenants file is not valid JSON: {path} (line {exc.lineno}, column {exc.colno})") from None
    if not isinstance(data, dict) or not isinstance(data.get("tenants"), list):
        raise TenantConfigFileError(f'{path}: expected an object {{"tenants": [...]}}')
    tenants = [_parse_tenant(raw, i, path) for i, raw in enumerate(data["tenants"])]
    seen: set[str] = set()
    for tenant in tenants:
        if tenant.guid in seen:
            raise TenantConfigFileError(f"{path}: tenant GUID {tenant.guid} appears more than once")
        seen.add(tenant.guid)
    return tenants


class FileTenantProvider:
    """Several tenants from a local JSON file (TENANT_PROVIDER=file). Multi-tenant mode: no default tenant.

    The file is read when the provider is built (a missing or invalid file fails at once) and read again when
    its modification time changes; a later invalid edit is logged and the last good content is kept.
    """

    def __init__(self, path: Optional[str | os.PathLike] = None):
        self._path = Path(path or os.getenv("TENANT_CONFIG_FILE") or DEFAULT_TENANT_CONFIG_FILE)
        self._lock = threading.Lock()
        self._mtime: Optional[int] = None
        self._by_guid: dict[str, TenantConfig] = {}
        self._by_host: dict[str, TenantConfig] = {}
        self._by_reseller: dict[str, TenantConfig] = {}
        self._load(initial=True)

    @property
    def path(self) -> Path:
        return self._path

    def _load(self, initial: bool = False) -> None:
        try:
            mtime = self._path.stat().st_mtime_ns
        except OSError:
            if initial:
                load_tenants_file(self._path)  # raises the clear "not found" error
            logger.error(f"Tenants file {self._path} is no longer readable; keeping the last loaded tenants")
            return
        if mtime == self._mtime:
            return
        try:
            tenants = load_tenants_file(self._path)
        except TenantConfigFileError as exc:
            if initial:
                raise
            logger.error(f"{exc}; keeping the last loaded tenants")
            self._mtime = mtime
            return
        by_host: dict[str, TenantConfig] = {}
        by_reseller: dict[str, TenantConfig] = {}
        for tenant in tenants:
            for host in tenant.hosts:
                by_host.setdefault(host, tenant)
            if tenant.reseller_id:
                by_reseller.setdefault(tenant.reseller_id, tenant)
        self._by_guid = {t.guid: t for t in tenants}
        self._by_host = by_host
        self._by_reseller = by_reseller
        self._mtime = mtime

    def _refresh(self) -> None:
        with self._lock:
            self._load()

    def get(self, guid: str) -> Optional[TenantConfig]:
        if not guid:
            return None
        self._refresh()
        return self._by_guid.get(guid.strip())

    def get_by_host(self, host: str) -> Optional[TenantConfig]:
        wanted = normalize_host(host)
        if not wanted:
            return None
        self._refresh()
        return self._by_host.get(wanted) or self._by_host.get(strip_port(wanted))

    def get_by_reseller_id(self, reseller_id: str) -> Optional[TenantConfig]:
        if not reseller_id:
            return None
        self._refresh()
        return self._by_reseller.get(reseller_id)

    def list_live(self) -> list[TenantConfig]:
        self._refresh()
        return [t for t in self._by_guid.values() if t.is_live]

    def default_tenant(self) -> Optional[TenantConfig]:
        return None


_PROVIDERS = {
    "env": EnvTenantProvider,
    "file": FileTenantProvider,
}

_provider: Optional[TenantConfigProvider] = None
_provider_lock = threading.Lock()


def get_tenant_provider() -> TenantConfigProvider:
    """The configured provider, built once (TENANT_PROVIDER, default "env").

    The env provider is used as is (nothing cached, today's behaviour); any other source is wrapped in the
    caching TenantRegistry.
    """
    global _provider
    if _provider is None:
        with _provider_lock:
            if _provider is None:
                name = (os.getenv("TENANT_PROVIDER") or "env").strip().lower()
                factory = _PROVIDERS.get(name)
                if factory is None:
                    raise ValueError(f"Unknown TENANT_PROVIDER '{name}'. Known: {', '.join(sorted(_PROVIDERS))}")
                source = factory()
                if not isinstance(source, EnvTenantProvider):
                    from app.tenancy.registry import TenantRegistry  # late import: registry imports this module
                    source = TenantRegistry(source)
                _provider = source
    return _provider


def set_tenant_provider(provider: Optional[TenantConfigProvider]) -> None:
    """Replace the provider (tests), or pass None to rebuild it from TENANT_PROVIDER on next use."""
    global _provider
    with _provider_lock:
        _provider = provider
