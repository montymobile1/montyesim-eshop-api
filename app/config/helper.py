import os
from typing import Optional

from app.config.db import ConfigKeysEnum

# A setting whose name ends like this is a secret: it is read from the environment only (get_secret), never
# stored in app_config and never returned by /configurations.
SECRET_KEY_SUFFIXES = ("_KEY", "_SECRET", "_PASSWORD", "_TOKEN", "_USERNAME")
# Secrets whose name does not end like one.
SECRET_KEYS = frozenset({"RESELLER_ID"})
# Names that end like a secret but are not: cache version keys.
NON_SECRET_KEYS = frozenset({"APP_CACHE_KEY", "CACHE_KEY"})


class MissingSecretError(RuntimeError):
    """A secret is not set in the environment. The message names the key, never a value."""


def _key_name(key: ConfigKeysEnum | str) -> str:
    return key.value if isinstance(key, ConfigKeysEnum) else str(key)


def is_secret_key(key: ConfigKeysEnum | str) -> bool:
    name = _key_name(key).upper()
    if name in NON_SECRET_KEYS:
        return False
    return name in SECRET_KEYS or name.endswith(SECRET_KEY_SUFFIXES)


def _env_mode() -> bool:
    """True in single-tenant mode (TENANT_PROVIDER=env, the default). Imported lazily: app.tenancy imports
    this module (MissingSecretError)."""
    from app.tenancy import is_env_mode
    return is_env_mode()


def get_env_or_tenant_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    """A connection value that is not secret (SUPABASE_URL, ...): os.getenv(key, default) in single-tenant mode
    (exactly as before), the current tenant's setting (or default) in multi-tenant mode."""
    if _env_mode():
        return os.getenv(key, default)
    from app.tenancy import get_tenant_setting
    return get_tenant_setting(key, default)


def get_env_or_tenant_optional_secret(key: str) -> Optional[str]:
    """An optional secret (SUPABASE_JWT_SECRET, ...): os.getenv(key) in single-tenant mode (exactly as before,
    an empty value stays ""), the current tenant's secret or None in multi-tenant mode. Never log the value."""
    if _env_mode():
        return os.getenv(key)
    from app.tenancy import get_optional_tenant_secret
    return get_optional_tenant_secret(key)


def get_secret(key: str) -> str:
    """A secret, from the environment only (single-tenant mode) or the current tenant's secrets (multi-tenant
    mode). Never written to app_config, never logged."""
    if not _env_mode():
        from app.tenancy import get_tenant_secret
        return get_tenant_secret(key)  # MissingSecretError naming the key (and tenant GUID) only
    value = os.getenv(key)
    if not value:
        raise MissingSecretError(f"{key} is not set in the environment")
    return value


def get_setting(key: ConfigKeysEnum | str, default_value: str | int | float | None = None) -> str | None:
    """
    A non-secret setting from app_config. A setting missing from app_config is read from the environment (or
    default_value) and stored in app_config; concurrent first reads store one row.

    Multi-tenant mode: app_config is the current tenant's (supabase_client() is per tenant) and a missing setting
    is read from the tenant's own settings (or default_value), never from the shared backend's environment.
    """
    from app.models.app import AppConfigModel
    from app.repo.config_repo import ConfigRepo
    key = _key_name(key)
    if is_secret_key(key):
        raise ValueError(f"{key} is a secret: read it with get_secret")
    config_repo = ConfigRepo()
    val: AppConfigModel = config_repo.get_first_by(where={"key": key})
    if val is None:
        if _env_mode():
            os_val = os.getenv(str(key), default_value)
        else:
            from app.tenancy import current_tenant
            os_val = current_tenant().setting(str(key), default_value)
        if os_val:
            # app_config.key is unique: a concurrent first read already stored it, keep that row
            config_repo.insert_if_absent(key=key, value=os_val)
        return os_val
    return val.value


get_config = get_setting
