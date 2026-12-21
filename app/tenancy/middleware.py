"""Finds the tenant of each request and runs the request inside tenant_scope(tenant).

Single-tenant mode (TENANT_PROVIDER=env, the default): the middleware does nothing at all, whatever headers
the request carries. Today's frontends and apps are not affected.

Multi-tenant mode:
  * the tenant GUID is read from the TENANT_HEADER header (default X-Tenant-Id);
  * Live -> the request runs for that tenant; Suspended -> 403 tenant_suspended;
    Draft / Archived / unknown -> 404 tenant_not_found; no header -> 400 tenant_required;
  * optional (TENANT_HOST_CHECK_ENABLED=true): when the tenant has hosts, the request's Host must be one of
    them, else 403 tenant_host_mismatch;
  * callbacks (payment gateways, MM Hub), the health check and the API docs pass without a header: their
    handlers find the tenant themselves (payment metadata, reseller ID).

It is a plain ASGI middleware (not BaseHTTPMiddleware), so the context variable set here is seen by the
route handler, including sync (def) handlers that FastAPI runs in its thread pool (anyio copies the context).
It must sit inside add_cors_headers / CORSMiddleware (registered before them in app/main.py) so its error
responses carry the CORS headers and browser preflight requests are answered before reaching it.
"""

import os
from typing import Optional

from fastapi.encoders import jsonable_encoder
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.schemas.response import ResponseHelper
from app.tenancy import is_env_mode
from app.tenancy.context import tenant_scope
from app.tenancy.models import TenantConfig, TenantStatus
from app.tenancy.providers import get_tenant_provider, normalize_host, strip_port

DEFAULT_TENANT_HEADER = "X-Tenant-Id"

#: Exact paths that pass without a tenant header (health check, API docs, LinkAja's root-level notify).
EXEMPT_PATHS = frozenset({
    "/api/v1",
    "/api/v1/",                              # health check (app/api/v1/health_check.py)
    "/docs",
    "/docs/oauth2-redirect",
    "/openapi.json",
    "/redoc",
    "/bi/applink/v1.0/debit/notify",          # LinkAja notify (app/api/v1/callback.py, link_aja_notify_router)
})

#: Path prefixes that pass without a tenant header: every callback finds its tenant itself.
EXEMPT_PREFIXES = (
    "/api/v1/callback/",                     # Stripe, LinkAja, MM Hub (app/api/v1/callback.py)
)

TENANT_REQUIRED = "tenant_required"
TENANT_NOT_FOUND = "tenant_not_found"
TENANT_SUSPENDED = "tenant_suspended"
TENANT_HOST_MISMATCH = "tenant_host_mismatch"


def tenant_header_name() -> str:
    return (os.getenv("TENANT_HEADER") or DEFAULT_TENANT_HEADER).strip()


def host_check_enabled() -> bool:
    return (os.getenv("TENANT_HOST_CHECK_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def is_exempt_path(path: str) -> bool:
    return path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES)


def _header(scope: Scope, name: str) -> Optional[str]:
    wanted = name.lower().encode("latin-1")
    for key, value in scope.get("headers") or ():
        if key.lower() == wanted:
            return value.decode("latin-1")
    return None


def _error(status_code: int, code: str, title: str, developer_message: str) -> JSONResponse:
    body = ResponseHelper.error_response(status_code=status_code, error=code, title=title,
                                         developer_message=developer_message)
    return JSONResponse(status_code=status_code, content=jsonable_encoder(body))


def _host_matches(tenant: TenantConfig, request_host: Optional[str]) -> bool:
    host = normalize_host(request_host)
    if not host:
        return False
    return host in tenant.hosts or strip_port(host) in tenant.hosts


async def _find_tenant(guid: str) -> Optional[TenantConfig]:
    provider = get_tenant_provider()
    peek = getattr(provider, "peek", None)
    if peek is not None:
        from app.tenancy.registry import MISSING
        cached = peek(guid)
        if cached is not MISSING:
            return cached
    # A cache miss may reach a remote source (EM): keep it off the event loop.
    return await run_in_threadpool(provider.get, guid)


class TenantMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_env_mode():
            await self.app(scope, receive, send)
            return
        if scope.get("method") == "OPTIONS" or is_exempt_path(scope.get("path") or ""):
            await self.app(scope, receive, send)
            return

        response, tenant = await self._resolve(scope)
        if response is not None:
            await response(scope, receive, send)
            return
        with tenant_scope(tenant):
            await self.app(scope, receive, send)

    async def _resolve(self, scope: Scope) -> tuple[Optional[JSONResponse], Optional[TenantConfig]]:
        header = tenant_header_name()
        guid = (_header(scope, header) or "").strip()
        if not guid:
            return _error(400, TENANT_REQUIRED, "Tenant required",
                          f"The {header} header is required"), None
        tenant = await _find_tenant(guid)
        if tenant is None or tenant.status in (TenantStatus.DRAFT, TenantStatus.ARCHIVED):
            return _error(404, TENANT_NOT_FOUND, "Tenant not found",
                          f"No active tenant matches the {header} header"), None
        if tenant.status == TenantStatus.SUSPENDED:
            return _error(403, TENANT_SUSPENDED, "Tenant suspended", "This tenant is suspended"), None
        if not tenant.is_live:
            return _error(404, TENANT_NOT_FOUND, "Tenant not found",
                          f"No active tenant matches the {header} header"), None
        if host_check_enabled() and tenant.hosts and not _host_matches(tenant, _header(scope, "host")):
            return _error(403, TENANT_HOST_MISMATCH, "Tenant host mismatch",
                          "The request address does not belong to this tenant"), None
        return None, tenant
