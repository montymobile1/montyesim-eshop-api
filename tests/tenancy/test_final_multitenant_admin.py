"""SaaS, end to end: the admin portal API (/api/v1/admin) of the real app (app.main) with two live tenants A and B.

TENANT_PROVIDER=file with a temporary tenants file. Supabase (create_client) is replaced by a fake that answers
from one in-memory project per tenant: tables (a small PostgREST query builder), the admin_* SQL functions
(rpc), Auth (get_user checks the JWT with the project's own JWT secret, sign_in_with_password, auth.admin.*) and
Storage. smtplib.SMTP is replaced by a recorder. No network is reached. The shared backend's own environment holds
other values (SMTP account, reset URL, bucket, JWT secret) that must never be used for a tenant.

Shows that:
  * admin auth: a token of tenant A works with X-Tenant-Id A, and is refused with X-Tenant-Id B (checked with B's
    JWT secret, B's Supabase Auth is not even asked, nothing of A's database is read); no X-Tenant-Id -> 400;
  * sign-in with the email code (trusted devices): the verification, the code (stored hashed) and the rate-limit
    rows go to the calling tenant's database, the device hash uses the tenant's key, and the code is emailed
    through the tenant's SMTP account with the tenant's own template when it provides one;
  * the Admins page password reset link uses the tenant's ADMIN_PASSWORD_RESET_URL, SMTP account and template;
  * the settings list / save and the contact-us list read and write only the calling tenant's database, and the
    audited save (admin_upsert_settings) runs in that database with the caller as actor;
  * a banner upload goes to the tenant's project and bucket (ADMIN_MEDIA_BUCKET, default "media"), and its
    audited insert to the tenant's database;
  * concurrent admin requests for A and B do not mix.

Other test files import app modules in single-tenant mode first. Like test_wave3a_multitenant_app.py, this module
imports a FRESH copy of the app package in multi-tenant mode and restores the previous modules afterwards.
The app is used without its lifespan (no scheduler), so only the requests of the tests touch the fake databases.
"""

import asyncio
import base64
import copy
import importlib
import io
import json
import random
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import jwt
import pytest
import smtplib
import supabase

REAL_ASYNC_CLIENT = httpx.AsyncClient

GUID_A, GUID_B = "admin-tenant-a", "admin-tenant-b"
URL_A, URL_B = "https://admin-a.supabase.example", "https://admin-b.supabase.example"
KEYS = {URL_A: "service-key-a", URL_B: "service-key-b"}
JWT_SECRETS = {URL_A: "jwt-secret-of-tenant-a-0123456789abcdef", URL_B: "jwt-secret-of-tenant-b-0123456789abcdef"}

SUPER_A, SUPER_B = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000001"
TARGET_A, TARGET_B = "aaaaaaaa-0000-4000-8000-000000000002", "bbbbbbbb-0000-4000-8000-000000000002"
SESSION_A, SESSION_B = "aaaaaaaa-5e55-4000-8000-000000000001", "bbbbbbbb-5e55-4000-8000-000000000001"
PASSWORD = "Correct-Horse-9"


def _b64(text):
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


TENANTS = {"tenants": [
    {"guid": GUID_A, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": URL_A, "SMTP_SERVER": "smtp.tenant-a.example", "SMTP_PORT": "2525",
                  "ADMIN_PASSWORD_RESET_URL": "https://portal-a.example/reset-password",
                  "ADMIN_MEDIA_BUCKET": "media-of-a"},
     "secrets": {"SUPABASE_KEY": KEYS[URL_A], "SUPABASE_JWT_SECRET": JWT_SECRETS[URL_A],
                 "OTP_HMAC_SECRET": "otp-hmac-a",
                 "SMTP_USERNAME": "mailer-a", "SMTP_PASSWORD": "smtp-password-a",
                 "EMAIL_TEMPLATE_ADMIN_SIGN_IN_CODE": _b64("<p>Tenant A portal code: {{ data.code }}</p>")}},
    {"guid": GUID_B, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": URL_B, "SMTP_SERVER": "smtp.tenant-b.example", "SMTP_PORT": "2626",
                  "ADMIN_PASSWORD_RESET_URL": "https://portal-b.example/set-password"},
     "secrets": {"SUPABASE_KEY": KEYS[URL_B], "SUPABASE_JWT_SECRET": JWT_SECRETS[URL_B],
                 "OTP_HMAC_SECRET": "otp-hmac-b",
                 "SMTP_USERNAME": "mailer-b", "SMTP_PASSWORD": "smtp-password-b",
                 "EMAIL_TEMPLATE_ADMIN_PASSWORD_RESET": _b64("<p>Tenant B reset link: {{ data.link }}</p>")}},
]}

# The shared backend's own environment: never used for a tenant in multi-tenant mode.
SHARED_ENV = {
    "SMTP_SERVER": "smtp.shared-env.example", "SMTP_USERNAME": "env-mailer", "SMTP_PASSWORD": "env-password",
    "ADMIN_PASSWORD_RESET_URL": "https://shared-env.example/reset", "ADMIN_MEDIA_BUCKET": "env-bucket",
    "SUPABASE_JWT_SECRET": "jwt-secret-of-the-shared-env-0123456789",
}


def _accounts(super_id, target_id, letter):
    return {
        super_id: {"id": super_id, "email": f"super@tenant-{letter}.example", "password": PASSWORD,
                   "app_metadata": {"provider": "email", "role": "super_admin"}},
        target_id: {"id": target_id, "email": f"helper@tenant-{letter}.example", "password": PASSWORD,
                    "app_metadata": {"provider": "email", "role": "admin"}},
    }


def _initial_databases():
    def project(letter, super_id, session_id):
        return {
            "app_config": [
                {"id": 1, "key": "SMTP_SENDER", "value": f"noreply@tenant-{letter}.example",
                 "description": None, "created_at": "2026-12-01T00:00:00+00:00"},
                {"id": 2, "key": "PORTAL_TITLE", "value": f"portal of {letter}",
                 "description": None, "created_at": "2026-12-02T00:00:00+00:00"},
            ],
            "contact_us": [
                {"id": 1, "email": f"customer@tenant-{letter}.example", "content": f"hello from {letter}",
                 "created_at": "2026-12-03T00:00:00+00:00"},
            ],
            # the device row of the super admin's portal session (TEOS-255)
            "admin_devices": [
                {"id": f"device-{letter}", "admin_id": super_id, "session_id": session_id, "revoked_at": None,
                 "revoke_reason": None, "trusted_until": None, "last_token_iat": None},
            ],
        }
    return {URL_A: project("a", SUPER_A, SESSION_A), URL_B: project("b", SUPER_B, SESSION_B)}


DATABASES = {}
ACCOUNTS = {URL_A: _accounts(SUPER_A, TARGET_A, "a"), URL_B: _accounts(SUPER_B, TARGET_B, "b")}

_lock = threading.RLock()


class Recorder:
    NAMES = ("created", "queries", "rpcs", "auth", "uploads", "smtp", "signed_out")

    def __init__(self):
        for name in self.NAMES:
            setattr(self, name, [])

    def add(self, name, value):
        with _lock:
            getattr(self, name).append(value)

    def clear(self):
        for name in self.NAMES:
            getattr(self, name).clear()


REC = Recorder()


def _reset_databases():
    with _lock:
        DATABASES.clear()
        DATABASES.update(_initial_databases())


# ---------- fake PostgREST ----------

def _as_text(value):
    return None if value is None else str(value)


def _quoted_list(text):
    """'("a","b")' / '(a,b)' -> ['a', 'b'] (the admin repositories quote every value)."""
    inner = text.strip()[1:-1]
    return [match.group(1) if match.group(1) is not None else match.group(2).strip()
            for match in re.finditer(r'"((?:[^"\\]|\\.)*)"|([^,]+)', inner)]


def _like(pattern):
    regex = ""
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\" and i + 1 < len(pattern):
            regex += re.escape(pattern[i + 1])
            i += 2
            continue
        regex += ".*" if char == "%" else "." if char == "_" else re.escape(char)
        i += 1
    return re.compile(f"^{regex}$", re.IGNORECASE | re.DOTALL)


def _compare(op):
    def check(left, right):
        if left is None or right is None:
            return False
        return op(str(left), str(right))
    return check


class FakeQuery:
    def __init__(self, url, table):
        self.url, self.table = url, table
        self.op, self.payload = "select", None
        self.predicates = []
        self.negate = False
        self.head = False
        self.window = None
        self.max_rows = None
        self.upsert_options = {}

    # --- operations ---
    def select(self, columns="*", count=None, head=None, **kwargs):
        if self.op == "select":
            self.head = bool(head)
        return self

    def insert(self, rows, **kwargs):
        self.op, self.payload = "insert", rows
        return self

    def upsert(self, rows, on_conflict=None, ignore_duplicates=False, **kwargs):
        self.op, self.payload = "upsert", rows
        self.upsert_options = {"on_conflict": on_conflict or "id", "ignore": ignore_duplicates}
        return self

    def update(self, patch, **kwargs):
        self.op, self.payload = "update", patch
        return self

    def delete(self, **kwargs):
        self.op = "delete"
        return self

    # --- filters ---
    def _where(self, predicate):
        if self.negate:
            self.negate = False
            self.predicates.append(lambda row: not predicate(row))
        else:
            self.predicates.append(predicate)
        return self

    @property
    def not_(self):
        self.negate = True
        return self

    def eq(self, column, value):
        return self._where(lambda row: _as_text(row.get(column)) == _as_text(value))

    def neq(self, column, value):
        return self._where(lambda row: _as_text(row.get(column)) != _as_text(value))

    def gt(self, column, value):
        return self._where(lambda row: _compare(lambda a, b: a > b)(row.get(column), value))

    def gte(self, column, value):
        return self._where(lambda row: _compare(lambda a, b: a >= b)(row.get(column), value))

    def lt(self, column, value):
        return self._where(lambda row: _compare(lambda a, b: a < b)(row.get(column), value))

    def lte(self, column, value):
        return self._where(lambda row: _compare(lambda a, b: a <= b)(row.get(column), value))

    def in_(self, column, values):
        wanted = {_as_text(v) for v in values}
        return self._where(lambda row: _as_text(row.get(column)) in wanted)

    def is_(self, column, value):
        if str(value).lower() == "null":
            return self._where(lambda row: row.get(column) is None)
        return self._where(lambda row: str(row.get(column)).lower() == str(value).lower())

    def ilike(self, column, pattern):
        regex = _like(pattern)
        return self._where(lambda row: row.get(column) is not None and bool(regex.match(str(row.get(column)))))

    def filter(self, column, operator, value):
        if operator == "in":
            return self.in_(column, _quoted_list(value))
        if operator == "eq":
            return self.eq(column, value)
        raise AssertionError(f"fake PostgREST: filter operator {operator} not supported")

    def or_(self, expression, **kwargs):  # search terms: not used by these tests
        raise AssertionError("fake PostgREST: or_ not supported")

    # --- shaping ---
    def order(self, *args, **kwargs):
        return self

    def range(self, start, end):
        self.window = (start, end)
        return self

    def limit(self, count, **kwargs):
        self.max_rows = count
        return self

    def offset(self, count, **kwargs):
        return self

    def single(self):
        return self

    def maybe_single(self):
        return self

    def __copy__(self):
        clone = FakeQuery(self.url, self.table)
        clone.__dict__.update(self.__dict__)
        clone.predicates = list(self.predicates)
        return clone

    def _matches(self, row):
        return all(predicate(row) for predicate in self.predicates)

    def execute(self):
        REC.add("queries", (self.url, self.table, self.op))
        time.sleep(random.uniform(0, 0.002))  # let concurrent requests interleave
        with _lock:
            rows = DATABASES[self.url].setdefault(self.table, [])
            if self.op == "select":
                found = [dict(row) for row in rows if self._matches(row)]
                total = len(found)
                if self.window is not None:
                    found = found[self.window[0]:self.window[1] + 1]
                if self.max_rows is not None:
                    found = found[:self.max_rows]
                return SimpleNamespace(data=[] if self.head else found, count=total)
            if self.op == "insert":
                payload = self.payload if isinstance(self.payload, list) else [self.payload]
                return SimpleNamespace(data=[dict(_insert_row(rows, item)) for item in payload], count=None)
            if self.op == "upsert":
                payload = self.payload if isinstance(self.payload, list) else [self.payload]
                key = self.upsert_options["on_conflict"]
                out = []
                for item in payload:
                    existing = next((row for row in rows if row.get(key) == item.get(key)), None)
                    if existing is None:
                        out.append(dict(_insert_row(rows, item)))
                    elif not self.upsert_options["ignore"]:
                        existing.update(item)
                        out.append(dict(existing))
                return SimpleNamespace(data=out, count=None)
            if self.op == "update":
                hit = [row for row in rows if self._matches(row)]
                for row in hit:
                    row.update(self.payload)
                return SimpleNamespace(data=[dict(row) for row in hit], count=None)
            if self.op == "delete":
                hit = [row for row in rows if self._matches(row)]
                rows[:] = [row for row in rows if not self._matches(row)]
                return SimpleNamespace(data=[dict(row) for row in hit], count=None)
        raise AssertionError(self.op)


def _insert_row(rows, item):
    row = dict(item)
    if row.get("id") is None:
        row["id"] = max([r["id"] for r in rows if isinstance(r.get("id"), int)] + [0]) + 1
    row.setdefault("created_at", datetime.now(timezone.utc).isoformat())
    rows.append(row)
    return row


def _audit(url, params, table=None):
    rows = DATABASES[url].setdefault("audit_log", [])
    return _insert_row(rows, {"table_name": table or params.get("p_table"), "operation": params.get("p_operation"),
                              "changed_by": params.get("p_actor"), "details": params.get("p_details")})


def _rpc_result(url, name, params):
    """The admin_* SQL functions the tested flows call, on the project's in-memory tables."""
    with _lock:
        db = DATABASES[url]
        if name == "admin_login_attempt_begin":
            attempts = db.setdefault("admin_login_attempt", [])
            row = _insert_row(attempts, {"ip": params["p_ip"], "email": params["p_email"]})
            return {"allowed": True, "attempt_id": row["id"]}
        if name == "admin_login_attempt_finish":
            return None
        if name == "admin_write_audit":
            return {"id": _audit(url, params)["id"]}
        if name == "admin_upsert_settings":
            config = db.setdefault("app_config", [])
            updated = []
            for item in params["p_items"]:
                existing = next((row for row in config if row["key"] == item["key"]), None)
                if existing is None:
                    _insert_row(config, {"key": item["key"], "value": item["value"], "description": None})
                else:
                    existing["value"] = item["value"]
                updated.append(item["key"])
            config[:] = [row for row in config if row["key"] not in params["p_deleted"]]
            _audit(url, {**params, "p_operation": "UPDATE"}, table="app_config")
            return {"updated": updated, "deleted": list(params["p_deleted"]), "cache_key_rotated": False}
        if name == "admin_insert_audited":
            row = _insert_row(db.setdefault(params["p_table"], []), params["p_row"])
            _audit(url, {**params, "p_operation": "INSERT"})
            return dict(row)
    raise AssertionError(f"fake database: rpc {name} not expected")


class FakeRpc:
    def __init__(self, url, name, params):
        self.url, self.name, self.params = url, name, params

    def execute(self):
        REC.add("rpcs", (self.url, self.name, self.params))
        time.sleep(random.uniform(0, 0.002))
        return SimpleNamespace(data=_rpc_result(self.url, self.name, self.params), count=None)


# ---------- fake Supabase Auth and Storage ----------

def _user(account):
    return SimpleNamespace(id=account["id"], email=account["email"], app_metadata=dict(account["app_metadata"]),
                           user_metadata={}, created_at="2026-01-01T00:00:00+00:00")


def access_token(url, user_id, session_id, method="password"):
    """A Supabase access token signed with the project's JWT secret (what GoTrue hands out)."""
    now = int(time.time())
    claims = {"sub": user_id, "aud": "authenticated", "role": "authenticated", "iat": now, "exp": now + 3600,
              "session_id": session_id, "amr": [{"method": method, "timestamp": now}]}
    return jwt.encode(claims, JWT_SECRETS[url], algorithm="HS256")


class FakeAuthAdmin:
    def __init__(self, url):
        self.url = url

    def sign_out(self, token, scope="global"):
        REC.add("signed_out", (self.url, scope))

    def get_user_by_id(self, user_id):
        account = ACCOUNTS[self.url].get(str(user_id))
        if account is None:
            from gotrue.errors import AuthApiError
            raise AuthApiError("User not found", 404, "user_not_found")
        return SimpleNamespace(user=_user(account))

    def list_users(self, page=1, per_page=50):
        return [_user(account) for account in ACCOUNTS[self.url].values()] if page == 1 else []


class FakeAuth:
    def __init__(self, url):
        self.url = url
        self.admin = FakeAuthAdmin(url)

    def get_user(self, jwt=None):
        REC.add("auth", (self.url, "get_user"))
        claims = globals()["jwt"].decode(jwt, JWT_SECRETS[self.url], algorithms=["HS256"], audience="authenticated")
        return SimpleNamespace(user=_user(ACCOUNTS[self.url][claims["sub"]]))

    def sign_in_with_password(self, credentials):
        REC.add("auth", (self.url, "sign_in_with_password"))
        account = next((a for a in ACCOUNTS[self.url].values()
                        if a["email"] == credentials["email"] and a["password"] == credentials["password"]), None)
        if account is None:
            from gotrue.errors import AuthApiError
            raise AuthApiError("Invalid login credentials", 400, "invalid_credentials")
        token = access_token(self.url, account["id"], str(uuid.uuid4()))
        session = SimpleNamespace(access_token=token, refresh_token=f"refresh-{uuid.uuid4()}", expires_in=3600)
        return SimpleNamespace(session=session, user=_user(account))


class FakeBucket:
    def __init__(self, url, bucket):
        self.url, self.bucket = url, bucket

    def upload(self, path, data, options=None):
        REC.add("uploads", (self.url, self.bucket, path, len(data)))
        return SimpleNamespace(path=path)

    def get_public_url(self, path, options=None):
        return f"{self.url}/storage/v1/object/public/{self.bucket}/{path}?"

    def remove(self, paths):
        return []


class FakeStorage:
    def __init__(self, url):
        self.url = url

    def from_(self, bucket):
        return FakeBucket(self.url, bucket)


class FakeSupabase:
    def __init__(self, url, key):
        assert KEYS[url] == key, "a project was opened with another tenant's key"
        self.url = url
        self.auth = FakeAuth(url)
        self.storage = FakeStorage(url)

    def table(self, name):
        return FakeQuery(self.url, str(name))

    def rpc(self, name, params=None):
        return FakeRpc(self.url, str(name), params or {})


def fake_create_client(url, key, options=None):
    REC.add("created", (url, key))
    return FakeSupabase(url, key)


class FakeSMTP:
    """smtplib.SMTP as send_email uses it: records the server, the account and the message."""

    def __init__(self, host, port=0, timeout=None, **kwargs):
        self.record = {"host": host, "port": int(port)}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self, *args, **kwargs):
        pass

    def login(self, user, password):
        self.record.update(user=user, password=password)

    def send_message(self, msg):
        html = next(part.get_payload(decode=True).decode("utf-8") for part in msg.walk()
                    if part.get_content_type() == "text/html")
        self.record.update(sender=msg["From"], to=msg["To"], subject=msg["Subject"], html=html)
        REC.add("smtp", dict(self.record))


def async_client_factory(*args, **kwargs):
    # The test's own ASGI client (transport=...) is real; nothing else may open an HTTP client.
    if "transport" in kwargs:
        return REAL_ASYNC_CLIENT(*args, **kwargs)
    raise AssertionError("no outgoing HTTP call expected from the admin API")


def _app_module_names():
    return [name for name in sys.modules if name == "app" or name.startswith("app.")]


@pytest.fixture(scope="module")
def mt(tmp_path_factory):
    """A fresh app.main imported in multi-tenant mode (no lifespan: the scheduler is not started)."""
    from fastapi.testclient import TestClient

    tenants_file = tmp_path_factory.mktemp("final_admin") / "tenants.json"
    tenants_file.write_text(json.dumps(TENANTS), encoding="utf-8")

    saved_modules = {name: sys.modules[name] for name in _app_module_names()}
    if "app.tenancy" in saved_modules:  # leave the previously imported (single-tenant) app clean
        saved_modules["app.tenancy"].set_tenant_provider(None)
        saved_modules["app.tenancy"].reset_tenant_resources()
    for name in saved_modules:
        del sys.modules[name]

    mp = pytest.MonkeyPatch()
    mp.setenv("TENANT_PROVIDER", "file")
    mp.setenv("TENANT_CONFIG_FILE", str(tenants_file))
    mp.setenv("SYSTEM_CURRENCY", "USD")
    for key, value in SHARED_ENV.items():
        mp.setenv(key, value)
    for key in ("TENANT_GUID", "TENANT_HOST_CHECK_ENABLED", "LINKAJA_ENABLED", "EMAIL_TEMPLATES_PATH",
                "ADMIN_DEVICE_HASH_SECRET", "ADMIN_DEVICE_CODE_LENGTH", "ADMIN_LOGIN_RATE_LIMIT",
                "ADMIN_PASSWORD_LEAK_CHECK", "ADMIN_TRUSTED_PROXY_HOPS"):
        mp.delenv(key, raising=False)
    mp.setattr(supabase, "create_client", fake_create_client)  # bound by app.config.config at its import
    mp.setattr(httpx, "AsyncClient", async_client_factory)
    mp.setattr(smtplib, "SMTP", FakeSMTP)
    mp.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    tenancy = None
    try:
        _reset_databases()
        REC.clear()
        main = importlib.import_module("app.main")
        tenancy = importlib.import_module("app.tenancy")
        assert not tenancy.is_env_mode()
        client = TestClient(main.esim_app, raise_server_exceptions=False)
        yield SimpleNamespace(main=main, tenancy=tenancy, client=client)
    finally:
        if tenancy is not None:
            tenancy.set_tenant_provider(None)
            tenancy.reset_tenant_resources()
        mp.undo()
        for name in _app_module_names():
            del sys.modules[name]
        sys.modules.update(saved_modules)


@pytest.fixture
def fresh(mt):
    """Every test starts from the initial databases and an empty record."""
    _reset_databases()
    REC.clear()
    return mt


TOKENS = {}


def admin_token(guid):
    """The super admin's portal token of a tenant: signed by its project, its session has a device row there."""
    if guid not in TOKENS:
        TOKENS[guid] = (access_token(URL_A, SUPER_A, SESSION_A) if guid == GUID_A
                        else access_token(URL_B, SUPER_B, SESSION_B))
    return TOKENS[guid]


def _headers(guid, token=None, **extra):
    headers = {"x-device-id": "device-1", **extra}
    if guid:
        headers["X-Tenant-Id"] = guid
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _urls(entries):
    return {entry[0] for entry in entries}


DEVICE = {"device_key": "0f8fad5b-d9cb-469f-a165-70867728950e", "browser": "Chrome", "browser_version": "131",
          "os": "Windows", "os_version": "11", "language": "en", "timezone": "UTC", "screen": "1920x1080"}


# ---------- 1. admin authentication ----------

def test_admin_token_of_tenant_a_works_only_with_tenant_a(fresh):
    token_a = admin_token(GUID_A)

    me = fresh.client.get("/api/v1/admin/auth/me", headers=_headers(GUID_A, token_a))
    assert me.status_code == 200, me.text
    assert me.json()["data"]["email"] == "super@tenant-a.example"
    assert me.json()["data"]["role"] == "super_admin"
    assert REC.auth == [(URL_A, "get_user")]
    assert ("admin_devices" in {t for _, t, _ in REC.queries}) and _urls(REC.queries) == {URL_A}

    REC.clear()
    refused = fresh.client.get("/api/v1/admin/auth/me", headers=_headers(GUID_B, token_a))
    assert refused.status_code == 401, refused.text
    # refused by B's JWT secret already: B's Supabase Auth is not asked, A's project is never opened
    assert REC.auth == []
    assert URL_A not in _urls(REC.queries) and URL_A not in _urls(REC.created)

    token_b = admin_token(GUID_B)
    assert fresh.client.get("/api/v1/admin/auth/me", headers=_headers(GUID_B, token_b)).json()["data"]["email"] \
        == "super@tenant-b.example"
    assert fresh.client.get("/api/v1/admin/auth/me", headers=_headers(GUID_A, token_b)).status_code == 401


def test_admin_route_without_tenant_is_refused(fresh):
    response = fresh.client.get("/api/v1/admin/auth/me", headers=_headers(None, admin_token(GUID_A)))
    assert response.status_code == 400
    assert "tenant_required" in response.text
    unknown = fresh.client.get("/api/v1/admin/auth/me", headers=_headers("no-such-tenant", admin_token(GUID_A)))
    assert unknown.status_code == 404
    assert REC.queries == [] and REC.auth == [] and REC.created == []


# ---------- 2. sign-in with the email code (trusted devices) ----------

def _login(client, guid, letter):
    body = {"email": f"super@tenant-{letter}.example", "password": PASSWORD, "device": DEVICE}
    response = client.post("/api/v1/admin/auth/login", json=body, headers=_headers(guid))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "verification_required"
    return data


def test_sign_in_code_uses_the_tenants_database_smtp_and_template(fresh):
    import hashlib
    import hmac

    def _hmac(secret, code):
        return hmac.new(secret.encode(), code.encode(), hashlib.sha256).hexdigest()

    a = _login(fresh.client, GUID_A, "a")
    b = _login(fresh.client, GUID_B, "b")

    # one email each, through each tenant's own SMTP account (never the shared environment's)
    sent = {mail["host"]: mail for mail in REC.smtp}
    assert set(sent) == {"smtp.tenant-a.example", "smtp.tenant-b.example"}
    mail_a, mail_b = sent["smtp.tenant-a.example"], sent["smtp.tenant-b.example"]
    assert (mail_a["port"], mail_a["user"], mail_a["password"]) == (2525, "mailer-a", "smtp-password-a")
    assert (mail_b["port"], mail_b["user"], mail_b["password"]) == (2626, "mailer-b", "smtp-password-b")
    assert mail_a["to"] == "super@tenant-a.example" and mail_b["to"] == "super@tenant-b.example"
    assert "noreply@tenant-a.example" in mail_a["sender"] and "noreply@tenant-b.example" in mail_b["sender"]

    # A provides its own template; B gets the bundled one
    code_a = re.search(r"Tenant A portal code: (\d+)", mail_a["html"]).group(1)
    assert "Tenant A" not in mail_b["html"]

    # each verification, code and rate-limit attempt lives in its tenant's database only
    db_a, db_b = DATABASES[URL_A], DATABASES[URL_B]
    assert [str(r["id"]) for r in db_a["admin_device_verification"]] == [a["verification_id"]]
    assert [str(r["id"]) for r in db_b["admin_device_verification"]] == [b["verification_id"]]
    assert {r["admin_id"] for r in db_a["admin_device_verification"]} == {SUPER_A}
    assert {r["admin_id"] for r in db_b["admin_device_verification"]} == {SUPER_B}
    # The code is stored as HMAC-SHA256 keyed with the TENANT's OTP_HMAC_SECRET (never the shared backend's).
    assert [r["otp"] for r in db_a["admin_otp"]] == [_hmac("otp-hmac-a", code_a)]
    assert len(db_b["admin_otp"]) == 1 and db_b["admin_otp"][0]["otp"] != _hmac("otp-hmac-b", code_a)
    assert len(db_a["admin_login_attempt"]) == 1 and len(db_b["admin_login_attempt"]) == 1
    # the same browser hashes differently per tenant (each tenant's key)
    assert db_a["admin_device_verification"][0]["device_hash"] != db_b["admin_device_verification"][0]["device_hash"]
    # the password session of each login was ended at its own project, and each audit row is in its own database
    assert sorted(url for url, _ in REC.signed_out) == sorted([URL_A, URL_B])
    assert {r["changed_by"] for r in db_a["audit_log"]} == {SUPER_A}
    assert {r["changed_by"] for r in db_b["audit_log"]} == {SUPER_B}


# ---------- 3. password reset email ----------

def test_password_reset_link_uses_the_tenants_url_smtp_and_template(fresh):
    a = fresh.client.post(f"/api/v1/admin/admins/{TARGET_A}/reset-password",
                          headers=_headers(GUID_A, admin_token(GUID_A)))
    b = fresh.client.post(f"/api/v1/admin/admins/{TARGET_B}/reset-password",
                          headers=_headers(GUID_B, admin_token(GUID_B)))
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    assert a.json()["data"]["email"] == "helper@tenant-a.example"
    assert b.json()["data"]["email"] == "helper@tenant-b.example"

    sent = {mail["host"]: mail for mail in REC.smtp}
    mail_a, mail_b = sent["smtp.tenant-a.example"], sent["smtp.tenant-b.example"]
    assert (mail_a["user"], mail_a["to"]) == ("mailer-a", "helper@tenant-a.example")
    assert (mail_b["user"], mail_b["to"]) == ("mailer-b", "helper@tenant-b.example")
    assert "https://portal-a.example/reset-password#token=" in mail_a["html"]
    assert "portal-b.example" not in mail_a["html"] and "shared-env.example" not in mail_a["html"]
    # B provides its own reset template
    assert re.search(r"Tenant B reset link: https://portal-b\.example/set-password#token=", mail_b["html"])

    # the link rows (hashed tokens) are in each tenant's database, for its own admin
    assert [(r["admin_id"], r["created_by"]) for r in DATABASES[URL_A]["admin_password_reset"]] == [(TARGET_A, SUPER_A)]
    assert [(r["admin_id"], r["created_by"]) for r in DATABASES[URL_B]["admin_password_reset"]] == [(TARGET_B, SUPER_B)]

    # tenant B cannot target tenant A's admin: B's project does not know that account
    cross = fresh.client.post(f"/api/v1/admin/admins/{TARGET_A}/reset-password",
                              headers=_headers(GUID_B, admin_token(GUID_B)))
    assert cross.status_code == 404, cross.text


# ---------- 4. settings and lists read / write only the calling tenant's database ----------

def _setting_values(response):
    assert response.status_code == 200, response.text
    return {row["key"]: row["value"] for row in response.json()["data"]["data"]}


def test_settings_list_and_audited_save_touch_only_the_calling_tenant(fresh):
    url = "/api/v1/admin/settings"
    assert _setting_values(fresh.client.get(url, headers=_headers(GUID_A, admin_token(GUID_A))))["PORTAL_TITLE"] \
        == "portal of a"
    assert _setting_values(fresh.client.get(url, headers=_headers(GUID_B, admin_token(GUID_B))))["PORTAL_TITLE"] \
        == "portal of b"

    REC.clear()
    body = {"items": [{"key": "PORTAL_TITLE", "value": "renamed by a"}, {"key": "NEW_FLAG_OF_A", "value": "on"}],
            "reason": "test"}
    saved = fresh.client.put(url, json=body, headers=_headers(GUID_A, admin_token(GUID_A)))
    assert saved.status_code == 200, saved.text
    assert sorted(saved.json()["data"]["updated"]) == ["NEW_FLAG_OF_A", "PORTAL_TITLE"]
    assert {row["key"]: row["value"] for row in saved.json()["data"]["saved"]} == {
        "PORTAL_TITLE": "renamed by a", "NEW_FLAG_OF_A": "on"}

    # the audited save ran once, in A's database, with A's admin as actor; B was not touched at all
    upserts = [(u, p) for u, name, p in REC.rpcs if name == "admin_upsert_settings"]
    assert len(upserts) == 1 and upserts[0][0] == URL_A and upserts[0][1]["p_actor"] == SUPER_A
    assert upserts[0][1]["p_reason"] == "test"
    assert URL_B not in _urls(REC.queries) | _urls(REC.rpcs)
    assert [r["changed_by"] for r in DATABASES[URL_A]["audit_log"] if r["table_name"] == "app_config"] == [SUPER_A]
    assert "audit_log" not in DATABASES[URL_B]

    after_a = _setting_values(fresh.client.get(url, headers=_headers(GUID_A, admin_token(GUID_A))))
    after_b = _setting_values(fresh.client.get(url, headers=_headers(GUID_B, admin_token(GUID_B))))
    assert after_a["PORTAL_TITLE"] == "renamed by a" and after_a["NEW_FLAG_OF_A"] == "on"
    assert after_b["PORTAL_TITLE"] == "portal of b" and "NEW_FLAG_OF_A" not in after_b


def test_contact_us_list_reads_the_calling_tenants_database(fresh):
    a = fresh.client.get("/api/v1/admin/contact-us", headers=_headers(GUID_A, admin_token(GUID_A)))
    b = fresh.client.get("/api/v1/admin/contact-us", headers=_headers(GUID_B, admin_token(GUID_B)))
    assert a.status_code == 200, a.text
    assert [row["content"] for row in a.json()["data"]["data"]] == ["hello from a"]
    assert [row["content"] for row in b.json()["data"]["data"]] == ["hello from b"]
    reads = {(u, t) for u, t, _ in REC.queries if t == "contact_us"}
    assert reads == {(URL_A, "contact_us"), (URL_B, "contact_us")}


# ---------- 5. media upload ----------

def _png():
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 10, 10)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_banner_image_goes_to_the_tenants_project_and_bucket(fresh):
    def create(guid, title):
        return fresh.client.post(
            "/api/v1/admin/banners", headers=_headers(guid, admin_token(guid)),
            data={"title": title, "description": "d", "platform": "web", "is_active": "true"},
            files={"image": ("banner.png", _png(), "image/png")})

    a = create(GUID_A, "banner of a")
    b = create(GUID_B, "banner of b")
    assert a.status_code == 201 or a.json().get("responseCode") == 201, a.text
    assert b.status_code == 201 or b.json().get("responseCode") == 201, b.text

    # A's bucket is its ADMIN_MEDIA_BUCKET setting; B has none: the default "media" (never the env's bucket)
    assert [(u, bucket) for u, bucket, _, _ in REC.uploads] == [(URL_A, "media-of-a"), (URL_B, "media")]
    assert a.json()["data"]["image_url"].startswith(f"{URL_A}/storage/v1/object/public/media-of-a/banners-web/")
    assert b.json()["data"]["image_url"].startswith(f"{URL_B}/storage/v1/object/public/media/banners-web/")

    # the audited insert ran in each tenant's database
    inserts = [(u, p["p_table"], p["p_row"]["title"], p["p_actor"]) for u, name, p in REC.rpcs
               if name == "admin_insert_audited"]
    assert inserts == [(URL_A, "banner", "banner of a", SUPER_A), (URL_B, "banner", "banner of b", SUPER_B)]
    assert [r["title"] for r in DATABASES[URL_A]["banner"]] == ["banner of a"]
    assert [r["title"] for r in DATABASES[URL_B]["banner"]] == ["banner of b"]


# ---------- 6. concurrency ----------

async def _concurrent_admin_requests(app):
    transport = httpx.ASGITransport(app=app)
    async with REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as client:
        async def call(guid, kind):
            headers = _headers(guid, admin_token(guid))
            if kind == "me":
                response = await client.get("/api/v1/admin/auth/me", headers=headers)
                return guid, kind, response.json()["data"]["email"]
            if kind == "settings":
                response = await client.get("/api/v1/admin/settings", headers=headers)
                return guid, kind, _setting_values(response)["PORTAL_TITLE"]
            response = await client.get("/api/v1/admin/contact-us", headers=headers)
            return guid, kind, response.json()["data"]["data"][0]["content"]

        calls = [call(guid, kind) for _ in range(5) for kind in ("me", "settings", "contact")
                 for guid in (GUID_A, GUID_B)]
        random.shuffle(calls)
        return await asyncio.gather(*calls)


def test_concurrent_admin_requests_for_two_tenants_do_not_mix(fresh):
    expected = {
        (GUID_A, "me"): "super@tenant-a.example", (GUID_B, "me"): "super@tenant-b.example",
        (GUID_A, "settings"): "portal of a", (GUID_B, "settings"): "portal of b",
        (GUID_A, "contact"): "hello from a", (GUID_B, "contact"): "hello from b",
    }
    results = asyncio.run(_concurrent_admin_requests(fresh.main.esim_app))
    assert len(results) == 30
    for guid, kind, value in results:
        assert value == expected[(guid, kind)], (guid, kind, value)
    assert set(REC.created) <= {(URL_A, KEYS[URL_A]), (URL_B, KEYS[URL_B])}
