"""Finds the tenant of each request and runs the request inside tenant_scope(tenant).

Single-tenant mode (TENANT_PROVIDER=env, the default): the middleware does nothing at all, whatever path or
headers the request carries. Today's frontends, apps and callback URLs are not affected.

Multi-tenant mode, two ways to name the tenant:
  * path prefix /t/{tenant_guid}/...  (callback URLs registered per client at Stripe, the eSIM Hub and LinkAja,
    as shown in EM, e.g. /t/{guid}/api/v1/callback/payment-webhook or /t/{guid}/bi/applink/v1.0/debit/notify):
    the prefix is removed before routing, so the normal route handles the request, inside that tenant;
  * header TENANT_HEADER (default X-Tenant-Id): frontends and mobile apps.
  When both are present they must name the same tenant, else 400 tenant_mismatch.

Rules: Live -> the request runs for that tenant; Suspended -> 403 tenant_suspended, except callback paths
(a payment already taken must still be completed); Draft / Archived / unknown -> 404 tenant_not_found;
nothing names a tenant -> 400 tenant_required; the tenant source (EM) has never answered since the backend
started -> 503 tenant_source_unavailable (a "not found" would be wrong then).
Callbacks get their tenant ONLY from the URL (lead decision): a callback without the /t/{tenant_guid}/ prefix
(and without the header) is refused with 400 tenant_required; there is no lookup by payment metadata or MM Hub
reseller ID. Only the health check and the API docs pass without a tenant.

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
from app.tenancy.models import TenantConfig, TenantSourceUnavailableError, TenantStatus
from app.tenancy.providers import get_tenant_provider

DEFAULT_TENANT_HEADER = "X-Tenant-Id"

#: Callback URLs carry the tenant as the first path segments: /t/{tenant_guid}/<normal path>.
TENANT_PATH_PREFIX = "/t/"

#: Exact paths that pass without a tenant (health check, API docs).
EXEMPT_PATHS = frozenset({
    "/api/v1",
    "/api/v1/",                              # health check (app/api/v1/health_check.py)
    "/docs",
    "/docs/oauth2-redirect",
    "/openapi.json",
    "/redoc",
})

#: Paths called by outside systems (payment gateways, MM Hub): served for a suspended tenant too.
CALLBACK_PATHS = frozenset({"/bi/applink/v1.0/debit/notify"})   # LinkAja notify at the spec's root path
CALLBACK_PREFIXES = ("/api/v1/callback/",)

#: Scope key holding the request path as called, /t/{guid}/... included (set only when the prefix was present).
ORIGINAL_PATH_KEY = "tenant_original_path"


def original_request_path(scope) -> str:
    """The path the caller used: with the /t/{guid}/ prefix when it had one, else the routed path."""
    return scope.get(ORIGINAL_PATH_KEY) or scope.get("path") or ""


TENANT_REQUIRED = "tenant_required"
TENANT_NOT_FOUND = "tenant_not_found"
TENANT_SUSPENDED = "tenant_suspended"
TENANT_MISMATCH = "tenant_mismatch"
TENANT_SOURCE_UNAVAILABLE = "tenant_source_unavailable"


def tenant_header_name() -> str:
    return (os.getenv("TENANT_HEADER") or DEFAULT_TENANT_HEADER).strip()


def is_exempt_path(path: str) -> bool:
    return path in EXEMPT_PATHS


def is_callback_path(path: str) -> bool:
    return path in CALLBACK_PATHS or path.startswith(CALLBACK_PREFIXES)


def split_tenant_path(path: str) -> tuple[Optional[str], str]:
    """'/t/<guid>/api/v1/x' -> ('<guid>', '/api/v1/x'); a path without the prefix -> (None, path)."""
    if not path.startswith(TENANT_PATH_PREFIX):
        return None, path
    guid, _, rest = path[len(TENANT_PATH_PREFIX):].partition("/")
    return (guid.strip() or None), "/" + rest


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

        path = scope.get("path") or ""
        path_guid, route_path = split_tenant_path(path)
        if path_guid is not None:
            # Route the request as if the prefix were not there (raw_path too: some code reads it). The path the
            # caller really used is kept in ORIGINAL_PATH_KEY: a signature over the URL (LinkAja's notify signs
            # its EndpointUrl) must be checked against /t/{guid}/..., not the stripped path.
            scope = dict(scope, path=route_path, raw_path=route_path.encode("utf-8"), **{ORIGINAL_PATH_KEY: path})

        if scope.get("method") == "OPTIONS" or (path_guid is None and is_exempt_path(route_path)):
            await self.app(scope, receive, send)
            return

        response, tenant = await self._resolve(scope, path_guid, route_path)
        if response is not None:
            await response(scope, receive, send)
            return
        with tenant_scope(tenant):
            await self.app(scope, receive, send)

    async def _resolve(self, scope: Scope, path_guid: Optional[str],
                       route_path: str) -> tuple[Optional[JSONResponse], Optional[TenantConfig]]:
        header = tenant_header_name()
        header_guid = (_header(scope, header) or "").strip() or None
        if path_guid and header_guid and path_guid != header_guid:
            return _error(400, TENANT_MISMATCH, "Tenant mismatch",
                          f"The URL and the {header} header name different tenants"), None
        guid = path_guid or header_guid
        if not guid:
            return _error(400, TENANT_REQUIRED, "Tenant required",
                          f"The {header} header is required"), None
        try:
            tenant = await _find_tenant(guid)
        except TenantSourceUnavailableError:
            return _error(503, TENANT_SOURCE_UNAVAILABLE, "Service unavailable",
                          "Client settings are not available yet, try again shortly"), None
        if tenant is None or tenant.status in (TenantStatus.DRAFT, TenantStatus.ARCHIVED):
            return _error(404, TENANT_NOT_FOUND, "Tenant not found", "No active tenant matches the request"), None
        if tenant.status == TenantStatus.SUSPENDED and not is_callback_path(route_path):
            return _error(403, TENANT_SUSPENDED, "Tenant suspended", "This tenant is suspended"), None
        if tenant.status not in (TenantStatus.LIVE, TenantStatus.SUSPENDED):
            return _error(404, TENANT_NOT_FOUND, "Tenant not found", "No active tenant matches the request"), None
        return None, tenant
