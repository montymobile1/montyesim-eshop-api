"""SaaS: the tenant header in Swagger (/docs) and /openapi.json.

Single-tenant mode (TENANT_PROVIDER=env, the default): nothing changes, the schema is exactly FastAPI's.

Multi-tenant mode: the tenant is read by TenantMiddleware, which FastAPI does not document, so Swagger's
"Try it out" would get 400 tenant_required on every call. The schema then also declares the tenant header
(TENANT_HEADER, default X-Tenant-Id) as an API key security scheme, required by every operation except the
health check. Swagger shows it once under "Authorize" and sends it with every request, next to the bearer
token where the endpoint has one. Only the documentation changes: routes and the middleware are untouched.
"""

from fastapi import FastAPI

from app.tenancy import is_env_mode
from app.tenancy.middleware import is_exempt_path, tenant_header_name

TENANT_SECURITY_SCHEME = "TenantId"

_HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def add_tenant_header(schema: dict) -> dict:
    """Declare the tenant header in an OpenAPI schema (changes it in place and returns it)."""
    components = schema.setdefault("components", {})
    components.setdefault("securitySchemes", {})[TENANT_SECURITY_SCHEME] = {
        "type": "apiKey",
        "in": "header",
        "name": tenant_header_name(),
        "description": "Client (tenant) GUID. Required on every request in multi-tenant mode. "
                       "Payment gateway callbacks carry it in the URL instead: /t/{tenant_guid}/<path>.",
    }
    for path, operations in schema.get("paths", {}).items():
        if is_exempt_path(path):
            continue
        for method, operation in operations.items():
            if method not in _HTTP_METHODS or not isinstance(operation, dict):
                continue
            requirements = operation.get("security")
            if requirements:
                # Each entry is an alternative; the tenant is needed with every one of them.
                operation["security"] = [{**entry, TENANT_SECURITY_SCHEME: []} for entry in requirements]
            else:
                operation["security"] = [{TENANT_SECURITY_SCHEME: []}]
    return schema


def install_tenant_openapi(app: FastAPI) -> None:
    """Make app.openapi() add the tenant header in multi-tenant mode. The mode is checked when the schema is
    first built, so the provider is not created at import time."""
    build_schema = app.openapi

    def openapi() -> dict:
        if is_env_mode():
            return build_schema()
        if getattr(app.state, "tenant_openapi_done", False) and app.openapi_schema:
            return app.openapi_schema
        schema = add_tenant_header(build_schema())
        app.openapi_schema = schema
        app.state.tenant_openapi_done = True
        return schema

    app.openapi = openapi
