"""SaaS wave 2: Firebase push notifications per tenant (app/config/push_notification_manager.py).

Multi-tenant mode: each tenant's FCM_BASE_64 secret is decoded in memory into a named firebase app (name = tenant
GUID), and every messaging call passes app=<that app>; repos are the current tenant's.
Env mode: the default app, messaging calls without app=, repos built once (as before).
No network: firebase_admin / messaging / the repos are mocked.
"""

import base64
import json
from unittest.mock import MagicMock, patch

import pytest

from app.config import push_notification_manager as pnm
from app.config.helper import MissingSecretError
from app.tenancy import NoTenantError, TenantConfig, reset_tenant_resources, set_tenant_provider, tenant_scope


def _b64(info: dict) -> str:
    return base64.b64encode(json.dumps(info).encode()).decode()


SA_A = {"project_id": "project-a", "client_email": "a@a.iam"}
SA_B = {"project_id": "project-b", "client_email": "b@b.iam"}
TENANT_A = TenantConfig(guid="tenant-a", settings_version=1, secrets={"FCM_BASE_64": _b64(SA_A)})
TENANT_A_V2 = TenantConfig(guid="tenant-a", settings_version=2, secrets={"FCM_BASE_64": _b64(SA_A)})
TENANT_B = TenantConfig(guid="tenant-b", settings_version=1, secrets={"FCM_BASE_64": _b64(SA_B)})
TENANT_NO_FCM = TenantConfig(guid="tenant-c")


class MultiProvider:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def get_by_host(self, host):
        return None

    def get_by_reseller_id(self, reseller_id):
        return None

    def list_live(self):
        return list(self.tenants.values())

    def default_tenant(self):
        return None


class FakeFirebase:
    """Stand-in for firebase_admin's app registry: named apps, get_app / delete_app / initialize_app."""

    def __init__(self):
        self.apps = {}
        self.deleted = []

    def get_app(self, name="[DEFAULT]"):
        if name not in self.apps:
            raise ValueError(name)
        return self.apps[name]

    def delete_app(self, app):
        self.deleted.append(app)
        del self.apps[app.name]

    def initialize_app(self, credential=None, options=None, name="[DEFAULT]"):
        if name in self.apps:
            raise ValueError(f"app {name} exists")
        app = MagicMock(name=f"app-{name}")
        app.name = name
        app.credential = credential
        self.apps[name] = app
        return app


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("TENANT_PROVIDER", raising=False)
    set_tenant_provider(None)
    reset_tenant_resources()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()


@pytest.fixture
def fake_firebase(monkeypatch):
    fake = FakeFirebase()
    monkeypatch.setattr(pnm.firebase_admin, "get_app", fake.get_app)
    monkeypatch.setattr(pnm.firebase_admin, "delete_app", fake.delete_app)
    monkeypatch.setattr(pnm.firebase_admin, "initialize_app", fake.initialize_app)
    certificates = []

    def certificate(info):
        certificates.append(info)
        return {"cert": info["project_id"]}

    monkeypatch.setattr(pnm.credentials, "Certificate", certificate)
    fake.certificates = certificates
    return fake


@pytest.fixture
def multi():
    set_tenant_provider(MultiProvider(TENANT_A, TENANT_B, TENANT_NO_FCM))


@pytest.fixture
def messaging(monkeypatch):
    mocks = MagicMock()
    for name in ("send_each_for_multicast", "send", "subscribe_to_topic", "unsubscribe_from_topic"):
        monkeypatch.setattr(pnm.messaging, name, getattr(mocks, name))
    return mocks


def _device(token):
    device = MagicMock()
    device.fcm_token = token
    device.user_id = "user-1"
    return device


# --- env mode -----------------------------------------------------------------------------------------------

def test_env_mode_uses_default_app_without_app_argument(messaging):
    assert pnm.tenant_firebase_app() is None
    assert pnm._app_kwargs() == {}
    service = pnm.FCMService()
    service.send_multicast_notification(tokens=["t1"], title="t", body="b")
    args, kwargs = messaging.send_each_for_multicast.call_args
    assert kwargs == {}
    service.send_topic_notification("topic", "t", "b")
    assert messaging.send.call_args.kwargs == {}
    service.subscribe_to_topic("t1", "topic")
    assert messaging.subscribe_to_topic.call_args.args[1] == "topic"
    assert messaging.subscribe_to_topic.call_args.kwargs == {}
    service.unsubscribe_from_topic(["t1"], "topic")
    assert messaging.unsubscribe_from_topic.call_args.kwargs == {}


def test_env_mode_singleton_and_repos_built_once():
    assert pnm.FCMService() is pnm.fcm_service
    service = pnm.fcm_service
    assert service._devices() is service._devices()
    assert service._notifications() is service._notifications()


def test_env_mode_initialize_firebase_unchanged(monkeypatch, tmp_path):
    """FCM_BASE_64 is still written to esim-app.json and the default app initialized when none exists."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FCM_BASE_64", _b64(SA_A))
    monkeypatch.delenv("FCM_CONFIG_FILE", raising=False)
    initialized = []
    monkeypatch.setattr(pnm.firebase_admin, "_apps", {})
    monkeypatch.setattr(pnm.credentials, "Certificate", lambda path: ("cert", path))
    monkeypatch.setattr(pnm.firebase_admin, "initialize_app",
                        lambda credential=None, **kw: initialized.append((credential, kw)))
    pnm.initialize_firebase()
    assert json.loads((tmp_path / "esim-app.json").read_text()) == SA_A
    assert initialized == [(("cert", "esim-app.json"), {})]


# --- multi-tenant mode --------------------------------------------------------------------------------------

def test_each_tenant_pushes_through_its_own_named_app(multi, fake_firebase, messaging):
    service = pnm.fcm_service
    with tenant_scope(TENANT_A):
        service.send_multicast_notification(tokens=["ta"], title="t", body="b")
        app_a = messaging.send_each_for_multicast.call_args.kwargs["app"]
    with tenant_scope(TENANT_B):
        service.send_multicast_notification(tokens=["tb"], title="t", body="b")
        app_b = messaging.send_each_for_multicast.call_args.kwargs["app"]
    assert app_a.name == "tenant-a" and app_b.name == "tenant-b"
    assert app_a.credential == {"cert": "project-a"} and app_b.credential == {"cert": "project-b"}
    # decoded in memory from the secret, never a file path
    assert fake_firebase.certificates == [SA_A, SA_B]


def test_every_messaging_call_gets_the_tenant_app(multi, fake_firebase, messaging):
    service = pnm.fcm_service
    with tenant_scope(TENANT_B):
        service.send_topic_notification("news", "t", "b")
        service.subscribe_to_topic("tok", "news")
        service.unsubscribe_from_topic("tok", "news")
        assert service.validate_token("tok") is True
    for call in (messaging.send.call_args_list + messaging.subscribe_to_topic.call_args_list
                 + messaging.unsubscribe_from_topic.call_args_list):
        assert call.kwargs["app"].name == "tenant-b"


def test_app_is_built_once_per_tenant(multi, fake_firebase):
    with tenant_scope(TENANT_A):
        first = pnm.tenant_firebase_app()
        assert pnm.tenant_firebase_app() is first
    assert len(fake_firebase.certificates) == 1


def test_new_settings_version_replaces_the_named_app(multi, fake_firebase):
    with tenant_scope(TENANT_A):
        old = pnm.tenant_firebase_app()
    with tenant_scope(TENANT_A_V2):
        new = pnm.tenant_firebase_app()
    assert new is not old and fake_firebase.deleted == [old]
    assert fake_firebase.apps["tenant-a"] is new


def test_missing_or_invalid_secret_fails_without_value(multi, fake_firebase):
    with tenant_scope(TENANT_NO_FCM):
        with pytest.raises(MissingSecretError, match="FCM_BASE_64"):
            pnm.tenant_firebase_app()
    bad = TenantConfig(guid="tenant-bad", secrets={"FCM_BASE_64": "not-base64-json!!"})
    with tenant_scope(bad):
        with pytest.raises(ValueError) as error:
            pnm.tenant_firebase_app()
    assert "not-base64-json" not in str(error.value)


def test_no_tenant_no_app(multi):
    with pytest.raises(NoTenantError):
        pnm.tenant_firebase_app()


def test_send_to_user_reads_tokens_from_the_tenant_database(multi, fake_firebase, messaging):
    """Repos are built for the current tenant on each call, never the one built at import."""
    built_for = []

    def device_repo():
        from app.tenancy import current_tenant
        repo = MagicMock()
        guid = current_tenant().guid
        built_for.append(guid)
        repo.list.return_value = [_device(f"token-{guid}")]
        return repo

    service = pnm.fcm_service
    with patch.object(pnm, "DeviceRepo", side_effect=device_repo):
        with tenant_scope(TENANT_A):
            service.send_notification_to_user("user-1", "t", "b")
            message_a = messaging.send_each_for_multicast.call_args.args[0]
            app_a = messaging.send_each_for_multicast.call_args.kwargs["app"]
        with tenant_scope(TENANT_B):
            service.send_notification_to_user("user-1", "t", "b")
            message_b = messaging.send_each_for_multicast.call_args.args[0]
            app_b = messaging.send_each_for_multicast.call_args.kwargs["app"]
    assert built_for == ["tenant-a", "tenant-b"]
    assert message_a.tokens == ["token-tenant-a"] and app_a.name == "tenant-a"
    assert message_b.tokens == ["token-tenant-b"] and app_b.name == "tenant-b"


def test_initialize_firebase_writes_nothing_in_multi_tenant_mode(multi, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FCM_BASE_64", _b64(SA_A))
    init = MagicMock()
    monkeypatch.setattr(pnm.firebase_admin, "initialize_app", init)
    pnm.initialize_firebase()
    assert not (tmp_path / "esim-app.json").exists()
    init.assert_not_called()
