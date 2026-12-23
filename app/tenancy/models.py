"""What the backend knows about one tenant (a client / reseller on MM Hub).

A tenant's connection values and secrets come from a provider (see providers.py): the environment today
(one tenant per deployment), Enterprise Manager (EM) later. Business settings stay in the tenant's own
app_config table and are still read with app.config.helper.get_setting.
"""

import os
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Mapping, Optional

from app.config.helper import MissingSecretError


class TenantStatus(StrEnum):
    """Client lifecycle in EM: Draft -> Live -> Suspended -> Archived."""
    DRAFT = "draft"
    LIVE = "live"
    SUSPENDED = "suspended"
    ARCHIVED = "archived"


class TenantNotFoundError(LookupError):
    """No tenant matches the given GUID. The message never holds a secret."""


class TenantSourceUnavailableError(RuntimeError):
    """The tenant source (EM) has not answered since the backend started: tenants are not known yet (503)."""


class NoTenantError(RuntimeError):
    """Code asked for the current tenant, but none is set and the provider has no default tenant."""


def _frozen(values: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return MappingProxyType(dict(values or {}))


@dataclass(frozen=True)
class TenantConfig:
    """One tenant's identity, connection values (settings) and secrets.

    settings: values that are not secret (SUPABASE_URL, STRIPE_PUBLIC_KEY, ...).
    secrets:  secret values (SUPABASE_KEY, STRIPE_SECRET_KEY, RESELLER_ID, ...). Kept out of repr; never log them.
    """
    guid: str
    status: TenantStatus = TenantStatus.LIVE
    settings_version: int = 0
    db_version: Optional[int] = None
    settings: Mapping[str, str] = field(default_factory=dict)
    secrets: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "settings", _frozen(self.settings))
        object.__setattr__(self, "secrets", _frozen(self.secrets))

    @property
    def is_live(self) -> bool:
        return self.status == TenantStatus.LIVE

    def setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """A non-secret value of this tenant, or default."""
        value = self.settings.get(key)
        return value if value not in (None, "") else default

    def secret(self, key: str) -> str:
        """A secret of this tenant. Raises MissingSecretError (naming the key only) when it is not set."""
        value = self.secrets.get(key)
        if not value:
            raise MissingSecretError(f"{key} is not set for tenant {self.guid}")
        return value

    def optional_secret(self, key: str) -> Optional[str]:
        """A secret of this tenant, or None when it is not set."""
        return self.secrets.get(key) or None

    @property
    def reseller_id(self) -> Optional[str]:
        """The tenant's reseller account on MM Hub (RESELLER_ID is a secret, see app.config.helper)."""
        return self.optional_secret("RESELLER_ID")


@dataclass(frozen=True)
class EnvTenantConfig(TenantConfig):
    """The single tenant of a deployment that is configured with environment variables (today's setup).

    Values are read from os.environ at call time, exactly like the code did before, so changing an
    environment variable (or a test's monkeypatch) is seen immediately.
    """

    def setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        value = os.getenv(key)
        return value if value not in (None, "") else default

    def secret(self, key: str) -> str:
        value = os.getenv(key)
        if not value:
            raise MissingSecretError(f"{key} is not set in the environment")
        return value

    def optional_secret(self, key: str) -> Optional[str]:
        return os.getenv(key) or None
