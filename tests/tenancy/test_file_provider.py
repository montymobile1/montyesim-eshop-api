"""SaaS: TENANT_PROVIDER=file reads several tenants from a local JSON file (multi-tenant mode)."""

import json
import os
import shutil
from pathlib import Path

import pytest

from app.tenancy import TenantStatus, get_tenant_provider, is_env_mode, set_tenant_provider
from app.tenancy.providers import FileTenantProvider, TenantConfigFileError
from app.tenancy.registry import TenantRegistry

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "tenants.example.json"

TENANTS = {"tenants": [
    {"guid": "g-a", "status": "live", "settings_version": 2, "db_version": 3,
     "hosts": ["API.A.example.com", "localhost:8000"],
     "settings": {"SUPABASE_URL": "https://a.example", "FLAG": True, "N": 5},
     "secrets": {"SUPABASE_KEY": "key-a-secret", "RESELLER_ID": "res-a"}},
    {"guid": "g-b", "status": "Suspended", "hosts": ["api.b.example.com"],
     "secrets": {"RESELLER_ID": "res-b"}},
    {"guid": "g-c", "status": "draft"},
]}


@pytest.fixture(autouse=True)
def fresh_provider(monkeypatch):
    for name in ("TENANT_PROVIDER", "TENANT_GUID", "TENANT_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


def write(tmp_path, data, name="tenants.json"):
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def test_reads_tenants(tmp_path):
    provider = FileTenantProvider(write(tmp_path, TENANTS))
    a = provider.get("g-a")
    assert a.status == TenantStatus.LIVE and a.settings_version == 2 and a.db_version == 3
    assert a.setting("SUPABASE_URL") == "https://a.example"
    assert a.setting("FLAG") == "true" and a.setting("N") == "5"
    assert a.secret("SUPABASE_KEY") == "key-a-secret"
    assert a.hosts == ("api.a.example.com", "localhost:8000")
    assert provider.get("g-b").status == TenantStatus.SUSPENDED
    assert provider.get("nope") is None and provider.get("") is None
    assert [t.guid for t in provider.list_live()] == ["g-a"]
    assert provider.default_tenant() is None


def test_get_by_host_ignores_case_and_port(tmp_path):
    provider = FileTenantProvider(write(tmp_path, TENANTS))
    assert provider.get_by_host("api.a.example.com").guid == "g-a"
    assert provider.get_by_host("API.A.EXAMPLE.COM").guid == "g-a"
    assert provider.get_by_host("api.a.example.com:443").guid == "g-a"
    assert provider.get_by_host("api.a.example.com.").guid == "g-a"
    assert provider.get_by_host("localhost:8000").guid == "g-a"
    assert provider.get_by_host("localhost:9000") is None  # the configured host names a port
    assert provider.get_by_host("other.example.com") is None
    assert provider.get_by_host("") is None


def test_get_by_reseller_id(tmp_path):
    provider = FileTenantProvider(write(tmp_path, TENANTS))
    assert provider.get_by_reseller_id("res-a").guid == "g-a"
    assert provider.get_by_reseller_id("res-b").guid == "g-b"
    assert provider.get_by_reseller_id("res-x") is None
    assert provider.get_by_reseller_id("") is None


def test_missing_file_names_the_file(tmp_path):
    missing = tmp_path / "absent.json"
    with pytest.raises(TenantConfigFileError, match="absent.json"):
        FileTenantProvider(missing)


@pytest.mark.parametrize("content, message", [
    ('{"tenants": [ {"guid": "x", "secrets": {"K": "super-secret-value"} ', "not valid JSON"),
    ('[]', "expected an object"),
    ('{"tenants": [{"status": "live"}]}', "guid"),
    ('{"tenants": [{"guid": "x", "status": "paused", "secrets": {"K": "super-secret-value"}}]}', "status"),
    ('{"tenants": [{"guid": "x", "hosts": "a.com"}]}', "hosts"),
    ('{"tenants": [{"guid": "x", "settings": {"A": {"b": 1}}}]}', "settings.A"),
    ('{"tenants": [{"guid": "x"}, {"guid": "x"}]}', "more than once"),
    ('{"tenants": [{"guid": "x", "settings_version": "v2"}]}', "integers"),
])
def test_invalid_file_is_a_clear_error_without_values(tmp_path, content, message):
    path = write(tmp_path, content)
    with pytest.raises(TenantConfigFileError, match=message) as info:
        FileTenantProvider(path)
    assert str(path) in str(info.value)
    assert "super-secret-value" not in str(info.value)


def test_reloads_when_the_file_changes_and_keeps_last_good_content(tmp_path):
    path = write(tmp_path, TENANTS)
    provider = FileTenantProvider(path)
    changed = {"tenants": [{"guid": "g-new"}]}
    path.write_text(json.dumps(changed), encoding="utf-8")
    os.utime(path, ns=(10**18, 10**18))
    assert provider.get("g-new") is not None and provider.get("g-a") is None
    path.write_text("{broken", encoding="utf-8")
    os.utime(path, ns=(2 * 10**18, 2 * 10**18))
    assert provider.get("g-new") is not None  # broken edit: last good content kept


def test_tenant_provider_file_is_wrapped_in_the_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("TENANT_PROVIDER", "file")
    monkeypatch.setenv("TENANT_CONFIG_FILE", str(write(tmp_path, TENANTS)))
    provider = get_tenant_provider()
    assert isinstance(provider, TenantRegistry)
    assert isinstance(provider.source, FileTenantProvider)
    assert not is_env_mode()
    assert provider.get("g-a").guid == "g-a"
    assert provider.default_tenant() is None


def test_default_file_path(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    shutil.copy(EXAMPLE, tmp_path / "config" / "tenants.local.json")
    monkeypatch.chdir(tmp_path)
    provider = FileTenantProvider()
    assert len(provider.list_live()) == 1


def test_example_file_is_valid_and_holds_two_fake_tenants():
    provider = FileTenantProvider(EXAMPLE)
    tenants = [provider.get(g) for g in ("11111111-1111-4111-8111-111111111111",
                                         "22222222-2222-4222-8222-222222222222")]
    assert all(tenants)
    assert all("fake" in value for t in tenants for value in t.secrets.values())
