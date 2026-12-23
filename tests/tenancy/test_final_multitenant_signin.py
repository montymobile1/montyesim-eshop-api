"""SaaS, end to end: sign-in and user-session flows of the real app (app.main) with two live tenants.

TENANT_PROVIDER=file with a temporary tenants file: tenants A and B have different Supabase projects (URL, service
key, JWT secret), different DEFAULT_CURRENCY and, for A only, a store-review account; C is suspended. Supabase
(create_client) and the banned-user check (httpx.get) are replaced by fakes holding one in-memory project per
tenant (auth users, issued tokens, tables); every call records the project URL and the key it was opened with.
The DCB "send OTP" is replaced by a recorder (to read the phone code). No network is reached.

Proven, for the /api/v1/auth/* routes (app/api/v1/authentication.py -> app/services/auth_service.py):
  * no X-Tenant-Id -> 400 tenant_required, unknown tenant -> 404, suspended tenant -> 403, before any Supabase
    client is opened; the /t/{guid}/ URL prefix names the tenant as the header does;
  * email login (sign_in_with_otp), the banned check and email OTP verify go to the calling tenant's project with
    its key; a code of one project does not verify in the other; the session, wallet balance (tenant currency)
    and device row are the tenant's;
  * phone login + verify: the user, the OTP rows and the minted session (generate_link + verify token_hash) are
    in the tenant's project; a phone code of A does not verify in B;
  * the store-review bypass is a per-tenant secret (the shared backend's environment one is ignored);
  * refresh-token, user-info (GET/POST), validate-token, tmp-login, logout and delete-account use the tenant's
    project; a token of A sent with X-Tenant-Id B is refused (401 / False), and vice versa;
  * concurrent sign-ins and user-info calls for A and B do not mix.

Same approach as test_wave3a_multitenant_app.py: a FRESH copy of the app package is imported in multi-tenant mode
(previously imported app modules are put aside and restored afterwards, with the provider state reset).
"""

import asyncio
import copy
import hashlib
import hmac
import importlib
import itertools
import json
import random
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
import supabase

REAL_ASYNC_CLIENT = httpx.AsyncClient

GUID_A, GUID_B, GUID_C = "signin-tenant-a", "signin-tenant-b", "signin-tenant-c"
URL_A, URL_B, URL_C = ("https://signin-a.supabase.example", "https://signin-b.supabase.example",
                       "https://signin-c.supabase.example")
PHONE = "+96170123456"
JWT_A, JWT_B = "jwt-secret-a-at-least-32-bytes-long", "jwt-secret-b-at-least-32-bytes-long"
PHONE_EMAIL = f"{PHONE}_user@esim.com"

PROJECTS = {  # what each fake Supabase project knows about itself
    URL_A: {"tag": "a", "key": "supabase-key-a", "jwt_secret": JWT_A, "email_code": "111111"},
    URL_B: {"tag": "b", "key": "supabase-key-b", "jwt_secret": JWT_B, "email_code": "222222"},
}

TENANTS = {"tenants": [
    {"guid": GUID_A, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": URL_A, "DEFAULT_CURRENCY": "EUR"},
     # A verifies tokens remotely (no SUPABASE_JWT_SECRET) and has its own store-review account
     "secrets": {"SUPABASE_KEY": "supabase-key-a", "RESELLER_ID": "reseller-a",
                 "REVIEW_ACCOUNT_EMAIL": "review@a.example.com", "REVIEW_ACCOUNT_PIN": "654321",
                 "REVIEW_ACCOUNT_PASSWORD": "review-password-a", "OTP_HMAC_SECRET": "otp-hmac-a"}},
    {"guid": GUID_B, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": URL_B, "DEFAULT_CURRENCY": "USD"},
     # B checks tokens locally with its JWT secret first; no review account
     "secrets": {"SUPABASE_KEY": "supabase-key-b", "RESELLER_ID": "reseller-b",
                 "SUPABASE_JWT_SECRET": JWT_B, "OTP_HMAC_SECRET": "otp-hmac-b"}},
    {"guid": GUID_C, "status": "suspended", "settings_version": 1,
     "settings": {"SUPABASE_URL": URL_C}, "secrets": {"SUPABASE_KEY": "supabase-key-c"}},
]}

_lock = threading.RLock()  # re-entrant: ids are drawn while a fake table is locked
_ids = itertools.count(1)
INT_ID_TABLES = {"user_otp", "app_config"}  # integer primary keys; the other tables use text ids


def _next_id() -> int:
    with _lock:
        return next(_ids)


class Recorder:
    def __init__(self):
        self.created = []   # (url, key) given to create_client
        self.auth = []      # (url, key, method, detail)
        self.queries = []   # (url, table, operation)
        self.banned = []    # (url, apikey, user_id)
        self.sms = []       # (tenant guid, msisdn, otp)

    def add(self, name, value):
        with _lock:
            getattr(self, name).append(value)

    def clear(self):
        for name in ("created", "auth", "queries", "banned", "sms"):
            getattr(self, name).clear()

    def auth_calls(self, method=None):
        return [c for c in self.auth if method is None or c[2] == method]


REC = Recorder()


def _user(uid, email, banned_until=None, **metadata):
    return {"id": uid, "email": email, "banned_until": banned_until, "anonymous": False, "password": None,
            "metadata": {"login_type": "email", "email_verified": True, **metadata}}


def _new_state():
    """One fresh state per project: auth users, issued tokens and tables. Rebuilt before every test."""
    users = {
        URL_A: [_user("user-a", "same@example.com", first_name="Alice"),
                _user("banned-a", "banned@example.com")],
        URL_B: [_user("user-b", "same@example.com", first_name="Bob"),
                _user("banned-b", "banned@example.com", banned_until="2999-01-01T00:00:00+00:00")],
    }
    state = {}
    for url, project in PROJECTS.items():
        login_type = "phone" if url == URL_A else "email"
        state[url] = {
            "users": {u["id"]: u for u in users[url]},
            "access": {}, "refresh": {}, "links": {},
            "tables": {
                "app_config": [{"id": 1, "key": "LOGIN_TYPE", "value": login_type},
                               {"id": 2, "key": "OTP_EXPIRATION_TIME", "value": "5"},
                               {"id": 3, "key": "DEFAULT_DCB_PROVIDER", "value": "NONE"}],
                "users_copy": [],
                "user_wallet": [{"id": f"wallet-{project['tag']}", "user_id": f"user-{project['tag']}",
                                 "amount": 10.0, "currency": "USD"}],
                "currency": [{"id": 1, "name": "EUR", "default_currency": "USD", "rate": 2.0 if url == URL_A else 3.0}],
                "device": [], "user_otp": [],
            },
        }
        for u in users[url]:
            _sync_users_copy(state[url], u)
    return state


STATE = {}


def _sync_users_copy(project_state, user):
    rows = project_state["tables"]["users_copy"]
    rows[:] = [r for r in rows if r["id"] != user["id"]]
    rows.append({"id": user["id"], "email": user["email"], "metadata": dict(user["metadata"])})


# --- fake tables --------------------------------------------------------------------------------------------

def _field(row, key):
    key = key.replace(" ", "").replace("'", "")
    if "->>" in key:
        column, sub = key.split("->>", 1)
        return (row.get(column) or {}).get(sub)
    return row.get(key)


def _matches(row, cond):
    key, op, value = cond
    actual = _field(row, key)
    if op == "eq":
        return str(actual) == str(value)
    if actual is None:
        return False
    return {"gt": actual > value, "lt": actual < value, "gte": actual >= value, "lte": actual <= value}[op]


class FakeQuery:
    def __init__(self, url, table):
        self.url, self.table, self.conds, self.operation, self.payload = url, table, [], "select", None
        self.on_conflict, self.ignore_duplicates = None, False

    def eq(self, key, value):
        self.conds.append((key, "eq", value))
        return self

    def gt(self, key, value):
        self.conds.append((key, "gt", value))
        return self

    def lt(self, key, value):
        self.conds.append((key, "lt", value))
        return self

    def filter(self, key, op, value):
        self.conds.append((key, op, value))
        return self

    def insert(self, data, **kwargs):
        self.operation, self.payload = "insert", data
        return self

    def upsert(self, data, on_conflict=None, ignore_duplicates=False, **kwargs):
        self.operation, self.payload = "upsert", data
        self.on_conflict, self.ignore_duplicates = on_conflict, ignore_duplicates
        return self

    def update(self, data, **kwargs):
        self.operation, self.payload = "update", data
        return self

    def delete(self, **kwargs):
        self.operation = "delete"
        return self

    def __getattr__(self, name):  # select, limit, offset, order: no effect on the fake
        return lambda *args, **kwargs: self

    def execute(self):
        REC.add("queries", (self.url, self.table, self.operation))
        time.sleep(random.uniform(0, 0.002))  # let concurrent requests interleave
        with _lock:
            rows = STATE[self.url]["tables"].setdefault(self.table, [])
            if self.operation in ("insert", "upsert"):
                out = []
                for item in (self.payload if isinstance(self.payload, list) else [self.payload]):
                    keys = [k.strip() for k in (self.on_conflict or "").split(",") if k.strip()]
                    existing = next((r for r in rows if keys and all(str(r.get(k)) == str(item.get(k))
                                                                     for k in keys)), None)
                    if existing is not None:
                        if not self.ignore_duplicates:
                            existing.update(item)
                        out.append(dict(existing))
                        continue
                    row = dict(item)
                    row.setdefault("id", _next_id() if self.table in INT_ID_TABLES else f"{self.table}-{_next_id()}")
                    rows.append(row)
                    out.append(dict(row))
                return SimpleNamespace(data=out, count=len(out))
            selected = [r for r in rows if all(_matches(r, c) for c in self.conds)]
            if self.operation == "update":
                for r in selected:
                    r.update(self.payload)
            elif self.operation == "delete":
                rows[:] = [r for r in rows if r not in selected]
            return SimpleNamespace(data=[dict(r) for r in selected], count=len(selected))


# --- fake auth ----------------------------------------------------------------------------------------------

class FakeAuthError(Exception):
    pass


def _auth_user(u):
    return SimpleNamespace(id=u["id"], email=u["email"], is_anonymous=u["anonymous"],
                           user_metadata=copy.deepcopy(u["metadata"]))


class FakeAdmin:
    def __init__(self, auth):
        self.auth = auth

    def update_user_by_id(self, uid, attributes):
        self.auth.record("admin.update_user_by_id", uid)
        with _lock:
            user = STATE[self.auth.url]["users"][uid]
            user["metadata"].update(attributes.get("user_metadata") or {})
            if "password" in attributes:
                user["password"] = attributes["password"]
            if "email" in attributes:
                user["email"] = attributes["email"]
            _sync_users_copy(STATE[self.auth.url], user)
            return SimpleNamespace(user=_auth_user(user))

    def generate_link(self, params):
        self.auth.record("admin.generate_link", params["email"])
        user = self.auth.user_by_email(params["email"])
        token_hash = f"hash-{self.auth.tag}-{_next_id()}"
        with _lock:
            STATE[self.auth.url]["links"][token_hash] = user["id"]
        return SimpleNamespace(properties=SimpleNamespace(hashed_token=token_hash, verification_type="magiclink"))

    def delete_user(self, id):
        self.auth.record("admin.delete_user", id)
        with _lock:
            STATE[self.auth.url]["users"].pop(id, None)


class FakeAuth:
    def __init__(self, url, key):
        self.url, self.key, self.tag = url, key, PROJECTS[url]["tag"]
        self.admin = FakeAdmin(self)

    def record(self, method, detail=None):
        REC.add("auth", (self.url, self.key, method, detail))

    def user_by_email(self, email):
        user = next((u for u in STATE[self.url]["users"].values() if u["email"] == email), None)
        if user is None:
            raise FakeAuthError(f"no user {email} in this project")
        return user

    def _create_user(self, email, metadata, password=None, anonymous=False):
        prefix = "anon" if anonymous else "new"
        user = {"id": f"{prefix}-{self.tag}-{_next_id()}", "email": email, "banned_until": None,
                "anonymous": anonymous, "password": password, "metadata": dict(metadata or {})}
        with _lock:
            STATE[self.url]["users"][user["id"]] = user
            if not anonymous:
                _sync_users_copy(STATE[self.url], user)
        return user

    def _session(self, user):
        """Tokens of this project: an HS256 JWT signed with the project's JWT secret, and a refresh token."""
        n = _next_id()
        access = jwt.encode({"sub": user["id"], "aud": "authenticated", "iss": self.url, "n": n,
                             "exp": int(time.time()) + 3600}, PROJECTS[self.url]["jwt_secret"], algorithm="HS256")
        refresh = f"refresh-{self.tag}-{n}"
        with _lock:
            STATE[self.url]["access"][access] = user["id"]
            STATE[self.url]["refresh"][refresh] = user["id"]
        return SimpleNamespace(user=_auth_user(user),
                               session=SimpleNamespace(access_token=access, refresh_token=refresh))

    # session-free
    def get_user(self, jwt=None):
        self.record("get_user", jwt)
        user_id = STATE[self.url]["access"].get(jwt)
        if user_id is None or user_id not in STATE[self.url]["users"]:
            raise FakeAuthError("invalid token for this project")
        return SimpleNamespace(user=_auth_user(STATE[self.url]["users"][user_id]))

    # session calls
    def sign_in_with_otp(self, credentials):
        email = credentials["email"]
        self.record("sign_in_with_otp", email)
        if not any(u["email"] == email for u in STATE[self.url]["users"].values()):
            self._create_user(email, credentials.get("options", {}).get("data"))

    def verify_otp(self, params):
        if "token_hash" in params:
            self.record("verify_otp", "token_hash")
            with _lock:
                user_id = STATE[self.url]["links"].pop(params["token_hash"], None)
            if user_id is None:
                raise FakeAuthError("token hash unknown in this project")
            return self._session(STATE[self.url]["users"][user_id])
        self.record("verify_otp", params["email"])
        if params["token"] != PROJECTS[self.url]["email_code"]:
            raise FakeAuthError("Token has expired or is invalid")
        return self._session(self.user_by_email(params["email"]))

    def refresh_session(self, refresh_token=None):
        self.record("refresh_session", refresh_token)
        with _lock:
            user_id = STATE[self.url]["refresh"].pop(refresh_token, None)
        if user_id is None:
            raise FakeAuthError("Invalid Refresh Token")
        return self._session(STATE[self.url]["users"][user_id])

    def sign_in_anonymously(self, credentials):
        data = credentials["options"]["data"]
        self.record("sign_in_anonymously", dict(data))
        return self._session(self._create_user(None, data, anonymous=True))

    def sign_up(self, credentials):
        self.record("sign_up", credentials["email"])
        user = self._create_user(credentials["email"], credentials.get("options", {}).get("data"),
                                 password=credentials.get("password"))
        return SimpleNamespace(user=_auth_user(user), session=None)

    def sign_in_with_password(self, credentials):
        self.record("sign_in_with_password", (credentials["email"], credentials["password"]))
        user = self.user_by_email(credentials["email"])
        if user["password"] != credentials["password"]:
            raise FakeAuthError("Invalid login credentials")
        return self._session(user)

    def sign_out(self, options=None):
        token = (options or {}).get("jwt")
        self.record("sign_out", token)
        with _lock:
            access = STATE[self.url]["access"]
            user_id = access.get(token)
            for t in [t for t, uid in access.items() if uid == user_id]:  # scope global
                del access[t]


class FakeSupabase:
    def __init__(self, url, key):
        assert url in PROJECTS, f"a Supabase client was opened on an unexpected project: {url}"
        assert PROJECTS[url]["key"] == key, "a project was opened with another tenant's key"
        self.url = url
        self.auth = FakeAuth(url, key)

    def table(self, name):
        return FakeQuery(self.url, str(name))

    def rpc(self, name, params=None):
        return FakeQuery(self.url, f"rpc:{name}")


def fake_create_client(url, key, options=None):
    REC.add("created", (url, key))
    return FakeSupabase(url, key)


def fake_httpx_get(url, headers=None, timeout=None):
    project = next(u for u in PROJECTS if url.startswith(u))
    user_id = url.rsplit("/", 1)[-1]
    REC.add("banned", (project, (headers or {}).get("apikey"), user_id))
    banned_until = (STATE[project]["users"].get(user_id) or {}).get("banned_until")
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"banned_until": banned_until})


class NoNetworkClient:
    """Any httpx.AsyncClient other than the test's own ASGI client: refused (no network in these tests)."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def request(self, *args, **kwargs):
        raise RuntimeError("network is not reachable in this test")


def async_client_factory(*args, **kwargs):
    if "transport" in kwargs:
        return REAL_ASYNC_CLIENT(*args, **kwargs)
    return NoNetworkClient(*args, **kwargs)


def _app_module_names():
    return [name for name in sys.modules if name == "app" or name.startswith("app.")]


@pytest.fixture(scope="module")
def mt(tmp_path_factory):
    """A fresh app.main imported in multi-tenant mode, started (lifespan) with TestClient."""
    from fastapi.testclient import TestClient

    tenants_file = tmp_path_factory.mktemp("final_signin") / "tenants.json"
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
    mp.setenv("DEFAULT_CURRENCY", "GBP")  # the shared backend's own value: never a tenant's
    mp.delenv("SUPABASE_JWT_SECRET", raising=False)
    mp.delenv("TENANT_GUID", raising=False)
    mp.delenv("TENANT_HOST_CHECK_ENABLED", raising=False)
    mp.delenv("LINKAJA_ENABLED", raising=False)
    mp.setattr(supabase, "create_client", fake_create_client)  # bound by app.config.config at its import
    mp.setattr(httpx, "AsyncClient", async_client_factory)
    mp.setattr(httpx, "get", fake_httpx_get)
    tenancy = None
    try:
        STATE.clear()
        STATE.update(_new_state())
        REC.clear()
        main = importlib.import_module("app.main")
        tenancy = importlib.import_module("app.tenancy")
        assert not tenancy.is_env_mode()
        dcb_module = importlib.import_module("app.services.integration.dcb_service")

        async def record_send_otp(self, msisdn, otp, locale="en"):
            REC.add("sms", (tenancy.current_tenant().guid, msisdn, otp))
            return True

        mp.setattr(dcb_module.DCBService, "send_otp", record_send_otp)
        with TestClient(main.esim_app) as client:
            yield SimpleNamespace(main=main, tenancy=tenancy, client=client,
                                  config=importlib.import_module("app.config.config"))
    finally:
        if tenancy is not None:
            tenancy.set_tenant_provider(None)
            tenancy.reset_tenant_resources()
        mp.undo()
        for name in _app_module_names():
            del sys.modules[name]
        sys.modules.update(saved_modules)


@pytest.fixture(autouse=True)
def fresh_projects(mt):
    with _lock:
        STATE.clear()
        STATE.update(_new_state())
    REC.clear()
    yield


def _headers(guid, **extra):
    return {"X-Tenant-Id": guid, "x-device-id": f"device-{guid}", **extra}


def _post(mt, path, guid, body=None, **headers):
    return mt.client.post(f"/api/v1/auth{path}", json=body, headers=_headers(guid, **headers))


def _email_sign_in(mt, guid, email="same@example.com"):
    """Email login + verify for a tenant, with that tenant's project code; returns the response data."""
    url = URL_A if guid == GUID_A else URL_B
    assert _post(mt, "/login", guid, {"email": email}).status_code == 200
    response = _post(mt, "/verify_otp", guid, {"user_email": email,
                                               "verification_pin": PROJECTS[url]["email_code"]})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _projects_used():
    return {(url, key) for url, key, _, _ in REC.auth}


# --- tenant resolution ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("headers, status, code", [
    ({}, 400, "tenant_required"),
    ({"X-Tenant-Id": "no-such-tenant"}, 404, "tenant_not_found"),
    ({"X-Tenant-Id": GUID_C}, 403, "tenant_suspended"),
])
@pytest.mark.parametrize("path", ["/login", "/verify_otp", "/tmp-login", "/refresh-token"])
def test_sign_in_without_a_live_tenant_is_refused_before_any_project_is_opened(mt, headers, status, code, path):
    body = {"email": "same@example.com", "user_email": "same@example.com", "verification_pin": "111111"}
    response = mt.client.post(f"/api/v1/auth{path}", json=body,
                              headers={"x-device-id": "device-1", "x-refresh-token": "refresh-a-1", **headers})
    assert response.status_code == status
    assert response.json()["message"] == code
    assert REC.created == [] and REC.auth == [] and REC.queries == []


def test_user_info_without_a_live_tenant_is_refused(mt):
    token = _email_sign_in(mt, GUID_A)["access_token"]
    REC.clear()
    for headers, status in (({}, 400), ({"X-Tenant-Id": "nope"}, 404), ({"X-Tenant-Id": GUID_C}, 403)):
        response = mt.client.get("/api/v1/auth/user-info", headers={**headers, **_bearer(token)})
        assert response.status_code == status
    assert REC.auth == []


def test_url_prefix_names_the_tenant_like_the_header(mt):
    response = mt.client.post(f"/t/{GUID_B}/api/v1/auth/login", json={"email": "same@example.com"},
                              headers={"x-device-id": "device-1"})
    assert response.status_code == 200, response.text
    assert REC.auth_calls("sign_in_with_otp") == [(URL_B, "supabase-key-b", "sign_in_with_otp", "same@example.com")]
    mismatch = mt.client.post(f"/t/{GUID_B}/api/v1/auth/login", json={"email": "same@example.com"},
                              headers={"x-device-id": "device-1", "X-Tenant-Id": GUID_A})
    assert mismatch.status_code == 400 and mismatch.json()["message"] == "tenant_mismatch"


# --- email sign-in ----------------------------------------------------------------------------------------------

def test_email_login_sends_the_otp_from_each_tenants_project(mt):
    a = _post(mt, "/login", GUID_A, {"email": "same@example.com"})
    b = _post(mt, "/login", GUID_B, {"email": "same@example.com"})
    assert a.status_code == 200 and b.status_code == 200
    assert REC.auth_calls("sign_in_with_otp") == [
        (URL_A, "supabase-key-a", "sign_in_with_otp", "same@example.com"),
        (URL_B, "supabase-key-b", "sign_in_with_otp", "same@example.com")]
    # the banned check reads each project's own user, with that project's key
    assert REC.banned == [(URL_A, "supabase-key-a", "user-a"), (URL_B, "supabase-key-b", "user-b")]
    assert {url for url, _, _ in REC.queries} == {URL_A, URL_B}
    assert set(REC.created) <= {(URL_A, "supabase-key-a"), (URL_B, "supabase-key-b")}


def test_new_user_is_created_only_in_the_calling_tenant_with_its_currency(mt):
    response = _post(mt, "/login", GUID_A, {"email": "newcomer@example.com"})
    assert response.status_code == 200, response.text
    created = [u for u in STATE[URL_A]["users"].values() if u["email"] == "newcomer@example.com"]
    assert len(created) == 1 and created[0]["metadata"]["currency"] == "EUR"  # A's DEFAULT_CURRENCY, not GBP
    assert not any(u["email"] == "newcomer@example.com" for u in STATE[URL_B]["users"].values())
    _post(mt, "/login", GUID_B, {"email": "newcomer2@example.com"})
    created_b = [u for u in STATE[URL_B]["users"].values() if u["email"] == "newcomer2@example.com"]
    assert created_b[0]["metadata"]["currency"] == "USD"
    assert _projects_used() == {(URL_A, "supabase-key-a"), (URL_B, "supabase-key-b")}


def test_a_user_banned_in_one_tenant_can_still_sign_in_to_the_other(mt):
    assert _post(mt, "/login", GUID_A, {"email": "banned@example.com"}).status_code == 200
    refused = _post(mt, "/login", GUID_B, {"email": "banned@example.com"})
    assert refused.status_code == 403
    assert REC.banned == [(URL_A, "supabase-key-a", "banned-a"), (URL_B, "supabase-key-b", "banned-b")]
    assert REC.auth_calls("sign_in_with_otp") == [
        (URL_A, "supabase-key-a", "sign_in_with_otp", "banned@example.com")]


def test_email_otp_verify_returns_the_tenants_session_wallet_and_device(mt):
    a = _email_sign_in(mt, GUID_A)
    b = _email_sign_in(mt, GUID_B)
    assert a["user_token"] == "user-a" and a["user_info"]["first_name"] == "Alice"
    assert b["user_token"] == "user-b" and b["user_info"]["first_name"] == "Bob"
    # tokens issued by each tenant's own project
    assert jwt.decode(a["access_token"], JWT_A, algorithms=["HS256"], audience="authenticated")["iss"] == URL_A
    assert jwt.decode(b["access_token"], JWT_B, algorithms=["HS256"], audience="authenticated")["iss"] == URL_B
    assert a["refresh_token"].startswith("refresh-a-") and b["refresh_token"].startswith("refresh-b-")
    # wallet: 10 USD in each project, shown in the tenant's DEFAULT_CURRENCY with the tenant's rate
    assert a["user_info"]["balance"] == pytest.approx(20.0) and b["user_info"]["balance"] == pytest.approx(10.0)
    # the device row is written in each tenant's own table
    assert [(d["device_id"], d["user_id"], d["is_logged_in"]) for d in STATE[URL_A]["tables"]["device"]] == [
        (f"device-{GUID_A}", "user-a", True)]
    assert [(d["device_id"], d["user_id"], d["is_logged_in"]) for d in STATE[URL_B]["tables"]["device"]] == [
        (f"device-{GUID_B}", "user-b", True)]
    assert [c[:3] for c in REC.auth_calls("verify_otp")] == [
        (URL_A, "supabase-key-a", "verify_otp"), (URL_B, "supabase-key-b", "verify_otp")]


def test_an_email_code_of_one_tenant_does_not_verify_in_the_other(mt):
    wrong = _post(mt, "/verify_otp", GUID_B, {"user_email": "same@example.com",
                                              "verification_pin": PROJECTS[URL_A]["email_code"]})
    assert wrong.status_code == 400
    assert REC.auth_calls("verify_otp") == [(URL_B, "supabase-key-b", "verify_otp", "same@example.com")]
    assert STATE[URL_A]["tables"]["device"] == [] and STATE[URL_B]["tables"]["device"] == []


# --- phone sign-in ----------------------------------------------------------------------------------------------

def test_phone_login_and_verify_stay_in_the_tenants_project(mt):
    for guid in (GUID_A, GUID_B):
        response = _post(mt, "/login", guid, {"phone": PHONE, "otp_channel": "SMS"})
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"otp_expiration": 300}
    # each tenant created its own phone user and stored its own OTP row; the SMS was sent for that tenant
    assert [c[:4] for c in REC.auth_calls("sign_up")] == [
        (URL_A, "supabase-key-a", "sign_up", PHONE_EMAIL), (URL_B, "supabase-key-b", "sign_up", PHONE_EMAIL)]
    assert [guid for guid, _, _ in REC.sms] == [GUID_A, GUID_B]
    assert len(STATE[URL_A]["tables"]["user_otp"]) == 1 and len(STATE[URL_B]["tables"]["user_otp"]) == 1
    otp_a, otp_b = REC.sms[0][2], REC.sms[1][2]
    user_a = next(u["id"] for u in STATE[URL_A]["users"].values() if u["email"] == PHONE_EMAIL)
    user_b = next(u["id"] for u in STATE[URL_B]["users"].values() if u["email"] == PHONE_EMAIL)
    assert user_a.startswith("new-a-") and user_b.startswith("new-b-")

    if otp_a != otp_b:  # (1 in a million they are equal)
        wrong = _post(mt, "/verify_otp", GUID_B, {"phone": PHONE, "verification_pin": otp_a})
        assert wrong.status_code == 400
    REC.clear()
    a = _post(mt, "/verify_otp", GUID_A, {"phone": PHONE, "verification_pin": otp_a})
    b = _post(mt, "/verify_otp", GUID_B, {"phone": PHONE, "verification_pin": otp_b})
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    assert a.json()["data"]["user_token"] == user_a and b.json()["data"]["user_token"] == user_b
    # the session was minted in each tenant's project (admin magic link + verify token_hash)
    assert [c[:3] for c in REC.auth if c[2] in ("admin.generate_link", "verify_otp")] == [
        (URL_A, "supabase-key-a", "admin.generate_link"), (URL_A, "supabase-key-a", "verify_otp"),
        (URL_B, "supabase-key-b", "admin.generate_link"), (URL_B, "supabase-key-b", "verify_otp")]
    assert STATE[URL_A]["tables"]["user_otp"][0]["is_used"] and STATE[URL_B]["tables"]["user_otp"][0]["is_used"]


def test_phone_otp_hash_uses_the_tenants_secret(mt, monkeypatch):
    # Multi-tenant mode: validate_required_env_vars no longer requires OTP_HMAC_SECRET in the environment,
    # each tenant's values come from the tenant provider.
    monkeypatch.setattr(mt.config, "OTP_HMAC_SECRET", None)
    response = _post(mt, "/login", GUID_A, {"phone": PHONE, "otp_channel": "SMS"})
    assert response.status_code == 200, response.text
    otp = REC.sms[0][2]
    expected = hmac.new(b"otp-hmac-a", otp.encode(), hashlib.sha256).hexdigest()
    assert STATE[URL_A]["tables"]["user_otp"][0]["otp"] == expected


# --- store-review account ---------------------------------------------------------------------------------------

def test_store_review_account_is_a_per_tenant_secret(mt):
    review = {"user_email": "review@a.example.com", "verification_pin": "654321"}
    # login with the review email in A: the account is created in A with A's review password, no OTP sent
    assert _post(mt, "/login", GUID_A, {"email": "review@a.example.com"}).status_code == 200
    assert REC.auth_calls("sign_up") == [(URL_A, "supabase-key-a", "sign_up", "review@a.example.com")]
    assert REC.auth_calls("sign_in_with_otp") == []
    a = _post(mt, "/verify_otp", GUID_A, review)
    assert a.status_code == 200, a.text
    assert REC.auth_calls("sign_in_with_password") == [
        (URL_A, "supabase-key-a", "sign_in_with_password", ("review@a.example.com", "review-password-a"))]
    REC.clear()
    # B has no review account: the same email and pin are a normal (failing) OTP verify in B
    assert _post(mt, "/verify_otp", GUID_B, review).status_code == 400
    # the shared backend's environment review account (tests/conftest.py) is not honoured for a tenant
    env_review = {"user_email": "test.apple@example.com", "verification_pin": "123123"}
    assert _post(mt, "/verify_otp", GUID_B, env_review).status_code == 400
    assert REC.auth_calls("sign_in_with_password") == []
    assert {c[:3] for c in REC.auth} == {(URL_B, "supabase-key-b", "verify_otp")}


# --- session endpoints ------------------------------------------------------------------------------------------

def test_refresh_token_is_refreshed_in_the_tenants_project_only(mt):
    a = _email_sign_in(mt, GUID_A)
    REC.clear()
    refused = mt.client.post("/api/v1/auth/refresh-token",
                             headers=_headers(GUID_B, **{"x-refresh-token": a["refresh_token"]}))
    assert refused.status_code == 401
    assert REC.auth_calls("refresh_session") == [(URL_B, "supabase-key-b", "refresh_session", a["refresh_token"])]
    ok = mt.client.post("/api/v1/auth/refresh-token",
                        headers=_headers(GUID_A, **{"x-refresh-token": a["refresh_token"]}))
    assert ok.status_code == 200, ok.text
    data = ok.json()["data"]
    assert data["user_token"] == "user-a" and data["refresh_token"].startswith("refresh-a-")
    assert data["access_token"] != a["access_token"]
    assert data["user_info"]["balance"] == pytest.approx(20.0)  # A's currency (EUR) without X-Currency
    assert REC.auth_calls("refresh_session")[-1][:2] == (URL_A, "supabase-key-a")


def test_user_info_with_a_token_of_each_tenant(mt):
    token_a = _email_sign_in(mt, GUID_A)["access_token"]
    token_b = _email_sign_in(mt, GUID_B)["access_token"]
    REC.clear()
    a = mt.client.get("/api/v1/auth/user-info", headers=_headers(GUID_A, **_bearer(token_a)))
    b = mt.client.get("/api/v1/auth/user-info", headers=_headers(GUID_B, **_bearer(token_b)))
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    assert (a.json()["data"]["user_token"], a.json()["data"]["user_info"]["first_name"]) == ("user-a", "Alice")
    assert (b.json()["data"]["user_token"], b.json()["data"]["user_info"]["first_name"]) == ("user-b", "Bob")
    assert a.json()["data"]["user_info"]["balance"] == pytest.approx(20.0)
    assert b.json()["data"]["user_info"]["balance"] == pytest.approx(10.0)
    assert {c[:3] for c in REC.auth_calls("get_user")} == {(URL_A, "supabase-key-a", "get_user"),
                                                          (URL_B, "supabase-key-b", "get_user")}
    REC.clear()
    # A's token for tenant B: B's JWT secret rejects it locally, B's project is never asked about it
    assert mt.client.get("/api/v1/auth/user-info", headers=_headers(GUID_B, **_bearer(token_a))).status_code == 401
    assert REC.auth == []
    # B's token for tenant A (no local JWT secret): A's project does not know it
    assert mt.client.get("/api/v1/auth/user-info", headers=_headers(GUID_A, **_bearer(token_b))).status_code == 401
    assert REC.auth == [(URL_A, "supabase-key-a", "get_user", token_b)]


def test_validate_token_checks_against_the_tenants_project(mt):
    token_a = _email_sign_in(mt, GUID_A)["access_token"]

    def valid(guid, token):
        response = mt.client.get("/api/v1/auth/validate-token", headers=_headers(guid, **_bearer(token)))
        assert response.status_code == 200
        return response.json()["data"]

    REC.clear()
    assert valid(GUID_A, token_a) is True
    assert valid(GUID_B, token_a) is False
    assert [c[:3] for c in REC.auth] == [(URL_A, "supabase-key-a", "get_user"), (URL_B, "supabase-key-b", "get_user")]


def test_update_user_info_changes_only_the_tenants_user(mt):
    token_a = _email_sign_in(mt, GUID_A)["access_token"]
    REC.clear()
    response = mt.client.post("/api/v1/auth/user-info", json={"first_name": "Alicia"},
                              headers=_headers(GUID_A, **_bearer(token_a)))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["user_info"]["first_name"] == "Alicia"
    assert STATE[URL_A]["users"]["user-a"]["metadata"]["first_name"] == "Alicia"
    assert STATE[URL_B]["users"]["user-b"]["metadata"]["first_name"] == "Bob"
    assert REC.auth_calls("admin.update_user_by_id") == [
        (URL_A, "supabase-key-a", "admin.update_user_by_id", "user-a")]
    assert _projects_used() == {(URL_A, "supabase-key-a")}


def test_tmp_login_opens_an_anonymous_session_in_the_tenants_project(mt):
    a = _post(mt, "/tmp-login", GUID_A, {"email": "same@example.com"})
    b = _post(mt, "/tmp-login", GUID_B, {"email": "same@example.com"})
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    calls = REC.auth_calls("sign_in_anonymously")
    assert [c[:2] for c in calls] == [(URL_A, "supabase-key-a"), (URL_B, "supabase-key-b")]
    # the anonymous session points at the same email's user of each tenant's own database
    assert calls[0][3]["user_id"] == "user-a" and calls[1][3]["user_id"] == "user-b"
    assert calls[0][3]["device_id"] == f"device-{GUID_A}"
    assert a.json()["data"]["user_token"].startswith("anon-a-")
    assert b.json()["data"]["user_token"].startswith("anon-b-")


def test_logout_signs_out_in_the_tenants_project_only(mt):
    token_a = _email_sign_in(mt, GUID_A)["access_token"]
    token_b = _email_sign_in(mt, GUID_B)["access_token"]
    REC.clear()
    response = mt.client.post("/api/v1/auth/logout", headers=_headers(GUID_A, **_bearer(token_a)))
    assert response.status_code == 200, response.text
    assert REC.auth_calls("sign_out") == [(URL_A, "supabase-key-a", "sign_out", token_a)]
    assert [d["is_logged_in"] for d in STATE[URL_A]["tables"]["device"]] == [False]
    assert [d["is_logged_in"] for d in STATE[URL_B]["tables"]["device"]] == [True]
    # A's session is gone, B's (same email, other project) still works
    assert mt.client.get("/api/v1/auth/user-info", headers=_headers(GUID_A, **_bearer(token_a))).status_code == 401
    assert mt.client.get("/api/v1/auth/user-info", headers=_headers(GUID_B, **_bearer(token_b))).status_code == 200
    # A's token cannot log out B's user
    assert mt.client.post("/api/v1/auth/logout", headers=_headers(GUID_B, **_bearer(token_a))).status_code == 401
    assert len(REC.auth_calls("sign_out")) == 1


def test_delete_account_deletes_in_the_tenants_project_only(mt):
    token_b = _email_sign_in(mt, GUID_B)["access_token"]
    REC.clear()
    response = mt.client.delete("/api/v1/auth/delete-account", headers=_headers(GUID_B, **_bearer(token_b)))
    assert response.status_code == 200, response.text
    assert REC.auth_calls("admin.delete_user") == [(URL_B, "supabase-key-b", "admin.delete_user", "user-b")]
    assert "user-b" not in STATE[URL_B]["users"] and "user-a" in STATE[URL_A]["users"]


# --- concurrency ------------------------------------------------------------------------------------------------

async def _concurrent_sign_ins(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def sign_in(guid, n):
            url = URL_A if guid == GUID_A else URL_B
            headers = {"X-Tenant-Id": guid, "x-device-id": f"device-{guid}-{n}"}
            login = await client.post("/api/v1/auth/login", json={"email": "same@example.com"}, headers=headers)
            assert login.status_code == 200, login.text
            verify = await client.post("/api/v1/auth/verify_otp", headers=headers,
                                       json={"user_email": "same@example.com",
                                             "verification_pin": PROJECTS[url]["email_code"]})
            assert verify.status_code == 200, verify.text
            data = verify.json()["data"]
            info = await client.get("/api/v1/auth/user-info",
                                    headers={**headers, "Authorization": f"Bearer {data['access_token']}"})
            assert info.status_code == 200, info.text
            return guid, data, info.json()["data"]

        calls = [sign_in(guid, n) for n in range(8) for guid in (GUID_A, GUID_B)]
        random.shuffle(calls)
        return await asyncio.gather(*calls)


def test_concurrent_sign_ins_for_two_tenants_do_not_mix(mt):
    results = asyncio.run(_concurrent_sign_ins(mt.main.esim_app))
    assert len(results) == 16
    expected = {GUID_A: ("user-a", "Alice", 20.0, URL_A, JWT_A),
                GUID_B: ("user-b", "Bob", 10.0, URL_B, JWT_B)}
    for guid, session, info in results:
        user_id, name, balance, url, secret = expected[guid]
        claims = jwt.decode(session["access_token"], secret, algorithms=["HS256"], audience="authenticated")
        assert (claims["iss"], claims["sub"]) == (url, user_id), guid
        assert (info["user_token"], info["user_info"]["first_name"]) == (user_id, name), guid
        assert info["user_info"]["balance"] == pytest.approx(balance), guid
    # every call was made on the right project with its own key
    assert _projects_used() == {(URL_A, "supabase-key-a"), (URL_B, "supabase-key-b")}
    for url, _, method, detail in REC.auth:
        if method == "get_user":  # every token checked by a project was issued by that very project
            assert jwt.decode(detail, PROJECTS[url]["jwt_secret"], algorithms=["HS256"],
                              audience="authenticated")["iss"] == url
    assert sorted(d["device_id"] for d in STATE[URL_A]["tables"]["device"]) == sorted(
        f"device-{GUID_A}-{n}" for n in range(8))
    assert sorted(d["device_id"] for d in STATE[URL_B]["tables"]["device"]) == sorted(
        f"device-{GUID_B}-{n}" for n in range(8))
