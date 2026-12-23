"""SaaS: the tenant header in Swagger. Env mode: schema unchanged. Multi-tenant mode: X-Tenant-Id declared."""

import copy

import pytest
from fastapi import Depends, FastAPI
from fastapi.security import HTTPBearer
from fastapi.testclient import TestClient

from app.tenancy import TenantConfig, set_tenant_provider
from app.tenancy.middleware import TenantMiddleware
from app.tenancy.openapi import TENANT_SECURITY_SCHEME, add_tenant_header, install_tenant_openapi
from app.tenancy.registry import TenantRegistry


class Source:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def list_live(self):
        return list(self.tenants.values())

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("TENANT_PROVIDER", "TENANT_GUID", "TENANT_HEADER"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


@pytest.fixture
def multi():
    set_tenant_provider(TenantRegistry(Source(TenantConfig(guid="g-a"))))


def small_app():
    app = FastAPI()
    app.add_middleware(TenantMiddleware)
    bearer = HTTPBearer()

    @app.get("/api/v1/")
    def health():
        return {"ok": True}

    @app.get("/api/v1/public")
    def public():
        return {"ok": True}

    @app.get("/api/v1/private")
    def private(_=Depends(bearer)):
        return {"ok": True}

    @app.post("/api/v1/callback/x")
    def callback():
        return {"ok": True}

    return app


def plain_schema():
    return copy.deepcopy(small_app().openapi())


def test_env_mode_schema_is_exactly_fastapis():
    app = small_app()
    install_tenant_openapi(app)
    assert app.openapi() == plain_schema()
    assert TestClient(app).get("/openapi.json").json() == plain_schema()


def test_multi_tenant_declares_the_header_scheme(multi):
    app = small_app()
    install_tenant_openapi(app)
    scheme = app.openapi()["components"]["securitySchemes"][TENANT_SECURITY_SCHEME]
    assert scheme["type"] == "apiKey" and scheme["in"] == "header" and scheme["name"] == "X-Tenant-Id"


def test_multi_tenant_header_name_follows_tenant_header(multi, monkeypatch):
    monkeypatch.setenv("TENANT_HEADER", "X-Client")
    app = small_app()
    install_tenant_openapi(app)
    assert app.openapi()["components"]["securitySchemes"][TENANT_SECURITY_SCHEME]["name"] == "X-Client"


def test_multi_tenant_operations_require_the_tenant(multi):
    app = small_app()
    install_tenant_openapi(app)
    paths = app.openapi()["paths"]
    assert paths["/api/v1/public"]["get"]["security"] == [{TENANT_SECURITY_SCHEME: []}]
    assert paths["/api/v1/callback/x"]["post"]["security"] == [{TENANT_SECURITY_SCHEME: []}]
    # Bearer endpoints need both together (one requirement object = AND).
    assert paths["/api/v1/private"]["get"]["security"] == [{"HTTPBearer": [], TENANT_SECURITY_SCHEME: []}]


def test_health_check_stays_without_tenant(multi):
    app = small_app()
    install_tenant_openapi(app)
    assert "security" not in app.openapi()["paths"]["/api/v1/"]["get"]


def test_only_security_changes_in_multi_tenant(multi):
    app = small_app()
    install_tenant_openapi(app)
    changed = copy.deepcopy(app.openapi())
    expected = plain_schema()
    changed["components"]["securitySchemes"].pop(TENANT_SECURITY_SCHEME)
    for operations in list(changed["paths"].values()) + list(expected["paths"].values()):
        for operation in operations.values():
            operation.pop("security", None)
    assert changed == expected


def test_schema_is_built_once_and_stable(multi):
    app = small_app()
    install_tenant_openapi(app)
    first = app.openapi()
    assert app.openapi() is first
    assert first["paths"]["/api/v1/private"]["get"]["security"] == [{"HTTPBearer": [], TENANT_SECURITY_SCHEME: []}]


def test_docs_and_schema_open_without_tenant_in_multi_tenant(multi):
    app = small_app()
    install_tenant_openapi(app)
    client = TestClient(app)
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/docs").status_code == 200


def test_swagger_header_is_what_the_middleware_reads(multi):
    app = small_app()
    install_tenant_openapi(app)
    client = TestClient(app)
    name = app.openapi()["components"]["securitySchemes"][TENANT_SECURITY_SCHEME]["name"]
    assert client.get("/api/v1/public").status_code == 400
    assert client.get("/api/v1/public", headers={name: "g-a"}).status_code == 200


def test_add_tenant_header_without_components():
    schema = add_tenant_header({"openapi": "3.1.0", "paths": {"/api/v1/x": {"get": {}, "parameters": []}}})
    assert schema["paths"]["/api/v1/x"]["get"]["security"] == [{TENANT_SECURITY_SCHEME: []}]
    assert schema["paths"]["/api/v1/x"]["parameters"] == []

