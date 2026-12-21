"""Which tenant the running request, job or thread works for."""

import contextvars
from contextlib import contextmanager
from functools import wraps
from typing import Callable, Iterator, Optional, TypeVar

from app.tenancy.models import NoTenantError, TenantConfig
from app.tenancy.providers import get_tenant_provider

R = TypeVar("R")

_tenant_context: contextvars.ContextVar[Optional[TenantConfig]] = contextvars.ContextVar(
    "tenant_context", default=None)


def current_tenant() -> TenantConfig:
    """The tenant set for this request/job; in single-tenant mode the env tenant.

    Raises NoTenantError when none is set and the provider has no default (multi-tenant mode), so code
    never silently uses another tenant's values.
    """
    tenant = _tenant_context.get()
    if tenant is not None:
        return tenant
    default = get_tenant_provider().default_tenant()
    if default is None:
        raise NoTenantError("No tenant is set for this request or job")
    return default


def current_tenant_or_none() -> Optional[TenantConfig]:
    """The tenant explicitly set for this request/job (e.g. by the middleware from the /t/{guid}/ path prefix),
    or None. Unlike current_tenant() it never falls back to the env tenant."""
    return _tenant_context.get()


@contextmanager
def tenant_scope(tenant: TenantConfig) -> Iterator[TenantConfig]:
    """Run a block for `tenant` (callbacks, scheduled jobs looping over tenants), then restore the previous one."""
    token = _tenant_context.set(tenant)
    try:
        yield tenant
    finally:
        _tenant_context.reset(token)


def bind_current_tenant(fn: Callable[..., R]) -> Callable[..., R]:
    """Wrap `fn` so it runs for the tenant current *now*, even in another thread.

    A new thread (threading.Thread, ThreadPoolExecutor) does not inherit context variables. Wrap the target
    when the task is created: threading.Thread(target=bind_current_tenant(job)).start()
    """
    tenant = current_tenant()

    @wraps(fn)
    def wrapper(*args, **kwargs):
        with tenant_scope(tenant):
            return fn(*args, **kwargs)

    return wrapper
