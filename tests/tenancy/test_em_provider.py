"""SaaS: TENANT_PROVIDER=em reads the tenants from Enterprise Manager's internal feed (GET /internal/v1/tenants)."""

import json
import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from loguru import logger

from app.tenancy import (TenantSourceUnavailableError, TenantStatus, current_tenant, get_tenant_provider,
                         is_env_mode, set_tenant_provider, tenant_resource, tenant_scope)
from app.tenancy import em_provider as em
from app.tenancy.em_provider import EmConfigError, EmFeedError, EmTenantProvider, http_feed_fetcher
from app.tenancy.middleware import TenantMiddleware
from app.tenancy.registry import MISSING, TenantRegistry
from app.tenancy.resources import reset_tenant_resources

GA = "6F1C0000-0000-4000-8000-00000000000A"      # upper case on purpose: EM ids are matched case-insensitively
GB = "6f1c0000-0000-4000-8000-00000000000b"
GC = "6f1c0000-0000-4000-8000-00000000000c"
TOKEN = "svc-token-do-not-log"


def tenant(guid, status="ACTIVE", revision=1, schema=1, settings=None, secrets=None):
    active = status == "ACTIVE"
    return {"id": guid, "slug": guid[-4:], "status": status, "schema_version": schema, "revision": revision,
            "settings": (settings if settings is not None else {"SUPABASE_URL": f"https://{guid[-4:]}.example"})
            if active else {},
            "secrets": (secrets if secrets is not None else {"SUPABASE_KEY": f"key-{guid[-4:]}-fake"})
            if active else {}}


class FakeEm:
    """EM's feed in memory: tenants with revisions; answers like the real endpoint."""

    def __init__(self, *tenants):
        self.tenants = {t["id"]: t for t in tenants}
        self.calls = []
        self.fail = None          # an exception to raise instead of answering
        self.answer = None        # a raw answer to send instead of the feed

    @property
    def revision(self):
        return max((t["revision"] for t in self.tenants.values()), default=0)

    def put(self, t):
        self.tenants[t["id"]] = t

    def __call__(self, after):
        self.calls.append(after)
        if self.fail is not None:
            raise self.fail
        if self.answer is not None:
            return self.answer
        changed = sorted((t for t in self.tenants.values() if t["revision"] > after), key=lambda t: t["revision"])
        return {"revision": max(self.revision, after) if changed or after else self.revision,
                "tenants": json.loads(json.dumps(changed))}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("TENANT_PROVIDER", "BACKEND_MANAGER_URL", "BACKEND_MANAGER_TOKEN", "BACKEND_MANAGER_POLL_SECONDS",
                 "BACKEND_MANAGER_FULL_SYNC_SECONDS", "BACKEND_MANAGER_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    reset_tenant_resources(None)
    yield
    provider = get_tenant_provider.__globals__["_provider"]
    if isinstance(provider, EmTenantProvider):
        provider.close()
    set_tenant_provider(None)
    reset_tenant_resources(None)


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


def provider_for(feed, **kwargs):
    kwargs.setdefault("start", False)
    return EmTenantProvider(fetch=feed, **kwargs)


# --- reading the feed ---------------------------------------------------------------------------------------

def test_first_read_maps_em_tenants():
    feed = FakeEm(
        tenant(GA, revision=3, schema=2, settings={"SUPABASE_URL": "https://a.example", "FLAG": True, "N": 5},
               secrets={"SUPABASE_KEY": "key-a-fake", "FIREBASE_SERVICE_ACCOUNT": "fcm-a-fake"}),
        tenant(GB, status="SUSPENDED", revision=4),
        tenant(GC, status="PROVISIONING", revision=5, schema=None),
    )
    p = provider_for(feed)
    assert feed.calls == [0] and p.loaded and p.revision == 5

    a = p.get(GA.lower())
    assert a.guid == GA.lower() and a.status == TenantStatus.LIVE
    assert a.settings_version == 3 and a.db_version == 2
    assert a.setting("SUPABASE_URL") == "https://a.example"
    assert a.setting("FLAG") == "true" and a.setting("N") == "5"
    assert a.secret("SUPABASE_KEY") == "key-a-fake"
    assert a.secret("FCM_BASE_64") == "fcm-a-fake"          # EM's name mapped to the backend's

    assert p.get(GB).status == TenantStatus.SUSPENDED and dict(p.get(GB).secrets) == {}
    assert p.get(GC).status == TenantStatus.DRAFT and p.get(GC).db_version is None
    assert p.get(GA) is a and p.get(f"  {GA.lower()} ") is a  # case and spaces ignored
    assert p.get("unknown") is None and p.get("") is None
    assert [t.guid for t in p.list_live()] == [GA.lower()]
    assert p.default_tenant() is None


def test_backend_name_wins_over_alias():
    feed = FakeEm(tenant(GA, secrets={"FIREBASE_SERVICE_ACCOUNT": "em-name-fake", "FCM_BASE_64": "backend-fake"}))
    assert provider_for(feed).get(GA).secret("FCM_BASE_64") == "backend-fake"


def test_unknown_status_is_not_live(logs):
    feed = FakeEm(dict(tenant(GA), status="SOMETHING_NEW"))
    assert provider_for(feed).get(GA).status == TenantStatus.DRAFT
    assert any("unknown status" in line for line in logs)


def test_next_polls_ask_only_for_changes_and_apply_them():
    feed = FakeEm(tenant(GA, revision=1), tenant(GB, revision=2))
    p = provider_for(feed)
    b_before = p.get(GB)

    feed.put(tenant(GA, revision=3, settings={"SUPABASE_URL": "https://a2.example"}))
    assert p.poll_once()
    assert feed.calls == [0, 2]
    assert p.revision == 3
    assert p.get(GA).setting("SUPABASE_URL") == "https://a2.example" and p.get(GA).settings_version == 3
    assert p.get(GB) is b_before                              # untouched tenant kept as is

    assert p.poll_once() and feed.calls[-1] == 3 and p.revision == 3   # nothing changed


def test_suspend_in_em_cuts_the_tenant_off_at_next_poll():
    feed = FakeEm(tenant(GA, revision=1))
    p = provider_for(feed)
    feed.put(tenant(GA, status="SUSPENDED", revision=2))
    p.poll_once()
    a = p.get(GA)
    assert a.status == TenantStatus.SUSPENDED and not a.is_live
    assert dict(a.secrets) == {} and p.list_live() == []


def test_tenant_objects_are_rebuilt_when_em_changes_the_tenant():
    feed = FakeEm(tenant(GA, revision=1))
    p = provider_for(feed)
    built = []

    def client():
        with tenant_scope(p.get(GA)):
            return tenant_resource("client", lambda t: built.append(t.setting("SUPABASE_URL")) or object())

    first = client()
    assert client() is first
    feed.put(tenant(GA, revision=2, settings={"SUPABASE_URL": "https://new.example"}))
    p.poll_once()
    second = client()
    assert second is not first and built == [f"https://{GA[-4:]}.example", "https://new.example"]


# --- EM down or wrong -----------------------------------------------------------------------------------------

def test_em_down_at_start_gives_503_error_then_recovers(logs):
    feed = FakeEm(tenant(GA))
    feed.fail = EmFeedError("EM cannot be reached (ConnectError)")
    p = provider_for(feed)
    assert not p.loaded and p.list_live() == []
    assert p.peek(GA) is MISSING
    with pytest.raises(TenantSourceUnavailableError):
        p.get(GA)
    assert any("no tenant is known yet" in line for line in logs)

    feed.fail = None
    assert p.get(GA).is_live and p.loaded                     # get() tries EM again while nothing is loaded
    assert any("is back" in line for line in logs)


def test_em_down_later_keeps_the_last_tenants():
    feed = FakeEm(tenant(GA, revision=1))
    p = provider_for(feed)
    feed.fail = EmFeedError("EM answered HTTP 500")
    assert p.poll_once() is False
    assert p.get(GA).is_live and p.revision == 1 and p.peek(GA) is p.get(GA)


def test_one_bad_tenant_rejects_the_whole_answer():
    feed = FakeEm(tenant(GA, revision=1))
    p = provider_for(feed)
    feed.answer = {"revision": 9, "tenants": [tenant(GB, revision=8), {"status": "ACTIVE", "revision": 9}]}
    assert p.poll_once() is False
    assert p.revision == 1 and p.get(GB) is None and p.get(GA).is_live


@pytest.mark.parametrize("answer", [
    None, [], {"tenants": []}, {"revision": "7", "tenants": []}, {"revision": 7, "tenants": {}},
    {"revision": 7, "tenants": [{"id": GA, "status": "ACTIVE", "revision": True}]},
    {"revision": 7, "tenants": [{"id": GA, "status": "ACTIVE", "revision": 7, "settings": {"A": {"x": 1}}}]},
    {"revision": 7, "tenants": [{"id": GA, "status": "ACTIVE", "revision": 7, "secrets": ["x"]}]},
])
def test_malformed_answers_are_refused(answer):
    with pytest.raises(EmFeedError):
        em.parse_feed(answer)


def test_revision_going_backwards_reads_everything_again():
    feed = FakeEm(tenant(GA, revision=5), tenant(GB, revision=6))
    p = provider_for(feed)
    feed.tenants = {GA: tenant(GA, revision=2)}               # EM restored from an older backup, B gone
    feed.answer = {"revision": 2, "tenants": []}               # incremental answer with a lower revision
    real = feed.__class__.__call__

    def fetch(after):
        if after == 0:
            feed.answer = None
        return real(feed, after)

    p._fetch = fetch
    assert p.poll_once()
    assert p.revision == 2 and p.get(GB) is None and p.get(GA).settings_version == 2


def test_full_resync_after_the_interval_drops_removed_tenants():
    clock = Clock()
    feed = FakeEm(tenant(GA, revision=1), tenant(GB, revision=2))
    p = provider_for(feed, clock=clock, full_sync_seconds=3600)
    del feed.tenants[GB]
    p.poll_once()
    assert feed.calls[-1] == 2 and p.get(GB) is not None      # incremental: EM sends no "removed"
    clock.now += 3600
    p.poll_once()
    assert feed.calls[-1] == 0 and p.get(GB) is None


def test_logs_never_hold_values_or_the_token(logs):
    feed = FakeEm(tenant(GA, secrets={"SUPABASE_KEY": "super-secret-value-fake"}))
    p = provider_for(feed)
    feed.put(tenant(GA, revision=2, secrets={"SUPABASE_KEY": "another-secret-fake"}))
    p.poll_once()
    feed.answer = {"revision": 3, "tenants": [{"id": GA, "revision": 3, "secrets": {"K": ["hidden-fake"]}}]}
    p.poll_once()
    text = "\n".join(logs)
    assert "loaded" in text and "changed" in text and "failed" in text
    for value in ("super-secret-value-fake", "another-secret-fake", "hidden-fake", TOKEN):
        assert value not in text


# --- background poller --------------------------------------------------------------------------------------

def test_background_poller_picks_up_changes_and_stops():
    feed = FakeEm(tenant(GA, revision=1))
    p = EmTenantProvider(fetch=feed, poll_seconds=0.02)
    try:
        feed.put(tenant(GA, status="SUSPENDED", revision=2))
        deadline = time.monotonic() + 3
        while p.get(GA).is_live and time.monotonic() < deadline:
            time.sleep(0.01)
        assert p.get(GA).status == TenantStatus.SUSPENDED
    finally:
        p.close()
    calls = len(feed.calls)
    time.sleep(0.1)
    assert len(feed.calls) == calls and not p._thread.is_alive()


def test_poller_survives_an_unexpected_error():
    feed = FakeEm(tenant(GA, revision=1))
    p = EmTenantProvider(fetch=feed, poll_seconds=0.02)
    try:
        feed.fail = RuntimeError("unexpected")
        time.sleep(0.1)
        assert p._thread.is_alive()
        feed.fail = None
        feed.put(tenant(GA, revision=2, settings={"SUPABASE_URL": "https://later.example"}))
        deadline = time.monotonic() + 3
        while p.get(GA).settings_version != 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert p.get(GA).setting("SUPABASE_URL") == "https://later.example"
    finally:
        p.close()


# --- configuration and selection ------------------------------------------------------------------------------

def test_tenant_provider_em_is_selected_and_not_wrapped(monkeypatch):
    feed = FakeEm(tenant(GA))
    seen = {}

    def fake_fetcher(base_url, token, timeout, transport=None):
        seen.update(base_url=base_url, token=token, timeout=timeout)
        return feed

    monkeypatch.setattr(em, "http_feed_fetcher", fake_fetcher)
    monkeypatch.setenv("TENANT_PROVIDER", "em")
    monkeypatch.setenv("BACKEND_MANAGER_URL", "https://em.example/")
    monkeypatch.setenv("BACKEND_MANAGER_TOKEN", TOKEN)
    monkeypatch.setenv("BACKEND_MANAGER_TIMEOUT_SECONDS", "4")
    provider = get_tenant_provider()
    assert isinstance(provider, EmTenantProvider) and not isinstance(provider, TenantRegistry)
    assert not is_env_mode()
    assert seen == {"base_url": "https://em.example", "token": TOKEN, "timeout": 4.0}
    assert provider.get(GA).is_live


@pytest.mark.parametrize("url, token, message", [
    ("", TOKEN, "BACKEND_MANAGER_URL is required"),
    ("https://em.example", "", "BACKEND_MANAGER_TOKEN is required"),
    ("http://em.example", TOKEN, "must use https"),
    ("ftp://em.example", TOKEN, "http(s) address"),
    ("https://user:pw@em.example", TOKEN, "plain address"),
    ("https://em.example?x=1", TOKEN, "plain address"),
])
def test_bad_em_settings_fail_clearly(monkeypatch, url, token, message):
    monkeypatch.setenv("BACKEND_MANAGER_URL", url)
    monkeypatch.setenv("BACKEND_MANAGER_TOKEN", token)
    with pytest.raises(EmConfigError) as err:
        EmTenantProvider(start=False)
    assert message in str(err.value) and TOKEN not in str(err.value)


def test_plain_http_is_accepted_for_localhost(monkeypatch):
    monkeypatch.setenv("BACKEND_MANAGER_URL", "http://localhost:8080")
    assert em.em_base_url() == "http://localhost:8080"


def test_poll_interval_has_a_floor(monkeypatch):
    monkeypatch.setenv("BACKEND_MANAGER_POLL_SECONDS", "0.5")
    assert provider_for(FakeEm())._poll_seconds == em.MIN_POLL_SECONDS
    monkeypatch.setenv("BACKEND_MANAGER_POLL_SECONDS", "abc")
    assert provider_for(FakeEm())._poll_seconds == em.DEFAULT_POLL_SECONDS


# --- the HTTP call --------------------------------------------------------------------------------------------

def fetcher(handler):
    return http_feed_fetcher("https://em.example", TOKEN, 5, transport=httpx.MockTransport(handler))


def test_http_call_sends_the_token_and_after():
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers.get("authorization"))
        return httpx.Response(200, json={"revision": 0, "tenants": []})

    assert fetcher(handler)(42) == {"revision": 0, "tenants": []}
    assert seen == {"url": "https://em.example/internal/v1/tenants?after=42", "auth": f"Bearer {TOKEN}"}


@pytest.mark.parametrize("response, message", [
    (httpx.Response(401), "refused the service token"),
    (httpx.Response(403), "refused the service token"),
    (httpx.Response(500, text=f"boom {TOKEN}"), "HTTP 500"),
    (httpx.Response(302, headers={"location": "https://elsewhere.example/steal"}), "HTTP 302"),
    (httpx.Response(200, text="<html>not json</html>"), "not JSON"),
])
def test_http_errors_are_reported_without_values(response, message):
    with pytest.raises(EmFeedError) as err:
        fetcher(lambda request: response)(0)
    assert message in str(err.value) and TOKEN not in str(err.value)


def test_redirect_is_not_followed():
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(307, headers={"location": "https://elsewhere.example/internal/v1/tenants"})

    with pytest.raises(EmFeedError):
        fetcher(handler)(0)
    assert hosts == ["em.example"]


def test_network_error_is_reported_without_values():
    def handler(request):
        raise httpx.ConnectError(f"cannot connect {TOKEN}")

    with pytest.raises(EmFeedError) as err:
        fetcher(handler)(0)
    assert "cannot be reached (ConnectError)" in str(err.value) and TOKEN not in str(err.value)


# --- through the middleware -----------------------------------------------------------------------------------

def app_with(provider):
    set_tenant_provider(provider)
    app = FastAPI()

    @app.get("/api/v1/whoami")
    def whoami():
        return {"guid": current_tenant().guid, "url": current_tenant().setting("SUPABASE_URL")}

    app.add_middleware(TenantMiddleware)
    return TestClient(app)


def test_requests_use_em_tenants_through_the_middleware():
    feed = FakeEm(tenant(GA, settings={"SUPABASE_URL": "https://a.example"}), tenant(GB, status="SUSPENDED"),
                  tenant(GC, status="ARCHIVED"))
    client = app_with(provider_for(feed))
    ok = client.get("/api/v1/whoami", headers={"X-Tenant-Id": GA})
    assert ok.status_code == 200 and ok.json() == {"guid": GA.lower(), "url": "https://a.example"}
    assert client.get(f"/t/{GA.lower()}/api/v1/whoami").status_code == 200
    assert client.get("/api/v1/whoami", headers={"X-Tenant-Id": GB}).status_code == 403
    assert client.get("/api/v1/whoami", headers={"X-Tenant-Id": GC}).status_code == 404
    assert client.get("/api/v1/whoami", headers={"X-Tenant-Id": "nope"}).status_code == 404
    assert client.get("/api/v1/whoami").status_code == 400
    assert feed.calls == [0]                                  # requests never call EM once it is loaded


def test_middleware_answers_503_while_em_never_answered():
    feed = FakeEm(tenant(GA))
    feed.fail = EmFeedError("EM cannot be reached (ConnectError)")
    client = app_with(provider_for(feed))
    response = client.get("/api/v1/whoami", headers={"X-Tenant-Id": GA})
    assert response.status_code == 503 and "tenant_source_unavailable" in response.text
    assert client.get("/api/v1/").status_code != 503          # health check needs no tenant
    feed.fail = None
    assert client.get("/api/v1/whoami", headers={"X-Tenant-Id": GA}).status_code == 200


def test_concurrent_first_requests_while_em_is_down_do_not_pile_up():
    """While EM is down, concurrent get() calls poll one at a time (no burst of parallel calls to EM)."""
    feed = FakeEm(tenant(GA))
    feed.fail = EmFeedError("down")
    p = provider_for(feed)
    in_flight, peak = [0], [0]
    lock = threading.Lock()
    original = p._fetch

    def slow(after):
        with lock:
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
        time.sleep(0.02)
        try:
            return original(after)
        finally:
            with lock:
                in_flight[0] -= 1

    p._fetch = slow
    errors = []

    def call():
        try:
            p.get(GA)
        except TenantSourceUnavailableError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1 and len(errors) == 8
