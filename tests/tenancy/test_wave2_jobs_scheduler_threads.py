"""SaaS wave 2: scheduled exchange-rate job loops over live tenants; threads keep the tenant they were started for;
the health check is meaningful without a tenant. No network: repos, MM Hub and Supabase are mocked."""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.tenancy import TenantConfig, TenantStatus, current_tenant, set_tenant_provider, tenant_scope
from app.tenancy.registry import TenantRegistry

A = TenantConfig(guid="tenant-a")
B = TenantConfig(guid="tenant-b")
C = TenantConfig(guid="tenant-c")
SUSPENDED = TenantConfig(guid="tenant-s", status=TenantStatus.SUSPENDED)


class Source:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)


    def get_by_reseller_id(self, reseller_id):
        return None

    def list_live(self):
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("TENANT_PROVIDER", "TENANT_GUID"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


@pytest.fixture
def multi():
    set_tenant_provider(TenantRegistry(Source(A, B, C, SUSPENDED)))


# ---------- scheduler ----------

def _rate(code, value):
    rate = MagicMock()
    rate.currency_code = code
    rate.current_rate = value
    return rate


def test_scheduler_env_mode_builds_once_at_startup_and_runs_once():
    with patch("app.services.scheduler_service.CurrencyRepo") as repo_cls, \
            patch("app.services.scheduler_service.esim_hub_service_instance") as hub_factory, \
            patch("app.services.scheduler_service.SyncService") as sync_cls, \
            patch("app.services.scheduler_service.BackgroundScheduler"):
        from app.services.scheduler_service import SchedulerService
        service = SchedulerService()
        assert repo_cls.call_count == 1 and hub_factory.call_count == 1 and sync_cls.call_count == 1
        repo = repo_cls.return_value
        repo.list.return_value = [MagicMock(name="EUR")]
        hub_factory.return_value.get_exchange_rates = AsyncMock(return_value=[_rate("EUR", 2.0)])
        asyncio.run(service._async_scheduled_task())
        assert repo_cls.call_count == 1  # nothing rebuilt per run
        repo.update_by.assert_any_call({"default_currency": "USD", "name": "EUR"}, data={"rate": 2.0})
        sync_cls.return_value.update_sync_version.assert_called_once()


def test_scheduler_multi_tenant_builds_nothing_at_startup(multi):
    with patch("app.services.scheduler_service.CurrencyRepo") as repo_cls, \
            patch("app.services.scheduler_service.esim_hub_service_instance") as hub_factory, \
            patch("app.services.scheduler_service.SyncService") as sync_cls, \
            patch("app.services.scheduler_service.BackgroundScheduler"):
        from app.services.scheduler_service import SchedulerService
        SchedulerService()
        assert repo_cls.call_count == hub_factory.call_count == sync_cls.call_count == 0


def test_scheduler_loops_live_tenants_each_in_own_scope_and_survives_a_failure(multi):
    seen = []

    def make_repo():
        guid = current_tenant().guid  # built inside the tenant's scope
        repo = MagicMock(name=f"repo-{guid}")
        if guid == "tenant-b":
            repo.list.side_effect = RuntimeError("tenant B database down")
        else:
            repo.list.return_value = [MagicMock(name="EUR")]
        repo.built_for = guid
        return repo

    def make_hub():
        hub = MagicMock()
        guid = current_tenant().guid

        async def rates(currency_codes):
            seen.append(("hub", guid, current_tenant().guid))
            return [_rate("EUR", 3.0)]

        hub.get_exchange_rates = rates
        return hub

    sync_services = []

    def make_sync():
        sync = MagicMock()
        sync.update_sync_version.side_effect = lambda: seen.append(("sync", current_tenant().guid))
        sync_services.append(sync)
        return sync

    with patch("app.services.scheduler_service.CurrencyRepo", side_effect=make_repo), \
            patch("app.services.scheduler_service.esim_hub_service_instance", side_effect=make_hub), \
            patch("app.services.scheduler_service.SyncService", side_effect=make_sync), \
            patch("app.services.scheduler_service.BackgroundScheduler"):
        from app.services.scheduler_service import SchedulerService
        service = SchedulerService()
        results = asyncio.run(service._async_scheduled_task_all_tenants())
        # the APScheduler entry point goes through the same loop
        service.scheduled_task()

    assert results == {"tenant-a": "ok", "tenant-b": "failed", "tenant-c": "ok"}
    assert "tenant-s" not in results  # only live tenants
    # A and C ran, each with its own hub service, inside its own scope; B failed and did not stop C
    assert seen[:4] == [("hub", "tenant-a", "tenant-a"), ("sync", "tenant-a"),
                        ("hub", "tenant-c", "tenant-c"), ("sync", "tenant-c")]
    from app.tenancy import NoTenantError
    with pytest.raises(NoTenantError):
        current_tenant()  # scope restored


def test_scheduler_multi_tenant_listing_failure_is_logged(multi, monkeypatch):
    from app.services import scheduler_service
    provider = MagicMock()
    provider.list_live.side_effect = RuntimeError("EM down")
    monkeypatch.setattr(scheduler_service, "get_tenant_provider", lambda: provider)
    with patch("app.services.scheduler_service.BackgroundScheduler"):
        service = scheduler_service.SchedulerService()
        assert asyncio.run(service._async_scheduled_task_all_tenants()) == {}


# ---------- threads ----------

class _IsolatedQueue:
    """Stands in for TaskExecutor's shared queue: records the added tasks. Its get() always says "empty", so the
    shared worker thread (possibly started by other tests, and maybe busy with their tasks) never takes ours."""

    def __init__(self):
        self.items = []

    def full(self):
        return False

    def put(self, item):
        self.items.append(item)

    def qsize(self):
        return len(self.items)

    def get(self, timeout=None):
        import queue
        import time
        time.sleep(0.05)
        raise queue.Empty


@pytest.fixture
def isolated_executor(monkeypatch):
    """A TaskExecutor whose added tasks we run ourselves in a fresh thread pool, like the worker does."""
    from concurrent.futures import ThreadPoolExecutor
    from app.services.task_executor import TaskExecutor
    executor = TaskExecutor()
    fake_queue = _IsolatedQueue()
    monkeypatch.setattr(TaskExecutor, "_queue", fake_queue)
    monkeypatch.setattr(TaskExecutor, "_start_worker", lambda self: None)
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-task-worker")

    def run_added():
        futures = [pool.submit(executor._execute_task, task) for task in fake_queue.items]
        for future in futures:
            future.result(timeout=10)

    yield executor, run_added
    pool.shutdown(wait=True)


def test_task_added_under_tenant_a_runs_under_a_in_the_executor_thread(multi, isolated_executor):
    executor, run_added = isolated_executor
    seen = []

    def job():
        seen.append((current_tenant().guid, threading.current_thread().name))

    with tenant_scope(A):
        assert executor.add_task(job)
    # the scope is gone before the worker runs: the tenant was captured when the task was added
    run_added()
    assert seen[0][0] == "tenant-a"
    assert seen[0][1].startswith("test-task-worker")


def test_tasks_of_two_tenants_do_not_mix(multi, isolated_executor):
    executor, run_added = isolated_executor
    seen = []

    def make(i):
        def job():
            seen.append((i, current_tenant().guid))
        return job

    for i in range(4):
        with tenant_scope(A if i % 2 == 0 else B):
            executor.add_task(make(i))
    run_added()
    assert sorted(seen) == [(0, "tenant-a"), (1, "tenant-b"), (2, "tenant-a"), (3, "tenant-b")]


def test_task_executor_env_mode_runs_task_with_env_tenant(isolated_executor):
    from app.tenancy import get_tenant_provider
    executor, run_added = isolated_executor
    seen = []
    executor.add_task(lambda: seen.append(current_tenant()))
    run_added()
    assert seen[0] is get_tenant_provider().default_tenant()


def test_task_executor_multi_tenant_without_tenant_fails_loudly(multi):
    from app.tenancy import NoTenantError
    from app.services.task_executor import TaskExecutor
    with pytest.raises(NoTenantError):
        TaskExecutor().add_task(lambda: None)


def test_trusted_device_email_thread_keeps_the_tenant(multi):
    from app.services.admin import trusted_device_service
    seen = []
    done = threading.Event()

    def job():
        seen.append(current_tenant().guid)
        done.set()

    with tenant_scope(B):
        trusted_device_service._in_thread(job)
    assert done.wait(10)
    assert seen == ["tenant-b"]


def test_wallet_push_and_email_threads_are_bound_to_the_tenant(multi):
    from app.services import user_wallet_service as module
    targets = []

    class FakeThread:
        def __init__(self, target=None, args=()):
            targets.append((target, args))

        def start(self):
            pass

    service = module.UserWalletService.__new__(module.UserWalletService)
    user = MagicMock(metadata={"currency": "USD"})
    wallet = MagicMock(amount=10, id="w", currency="USD")
    service._UserWalletService__user_repo = MagicMock(get_first_by=MagicMock(return_value=user))
    service._UserWalletService__user_wallet_repo = MagicMock(get_first_by=MagicMock(return_value=wallet))
    service._UserWalletService__user_wallet_transaction_repo = MagicMock(create=MagicMock(return_value=MagicMock()))
    pushed = []
    service._UserWalletService__send_push = lambda *a: pushed.append(current_tenant().guid)
    service._UserWalletService__send_top_up_admin_email = lambda *a: pushed.append(("email", current_tenant().guid))
    from dataclasses import replace
    from app.config.constants import UserWalletTransactionSource
    # Wave 3b: SEND_WALLET_TOPUP_NOTIFICATION is a per-client setting (the tenant's, not the environment's).
    tenant_a = replace(A, settings={**A.settings, "SEND_WALLET_TOPUP_NOTIFICATION": "true"})
    with patch.object(module.threading, "Thread", FakeThread), \
            patch.object(module.DtoMapper, "to_user_wallet_response", return_value="dto"), \
            patch.object(module.ResponseHelper, "success_data_response", return_value="ok"):
        with tenant_scope(tenant_a):
            assert service.add_wallet_transaction(5, "u", UserWalletTransactionSource.TOP_UP_WALLET,
                                                  order_currency="USD") == "ok"
    assert len(targets) == 2
    for target, args in targets:  # run the targets later, outside any scope, like a new thread would
        target(*args)
    assert pushed == ["tenant-a", ("email", "tenant-a")]


# ---------- health check ----------

@pytest.fixture(autouse=True)
def health_check_module():
    """Imported in env mode, before a test switches to multi-tenant mode: app/api/v1/__init__.py builds every
    router's services at import, which needs a tenant (see the report: import-time construction)."""
    from tests.tenancy.test_wave2_jobs_callbacks import import_v1_module
    return import_v1_module("health_check")


def _health(monkeypatch, failing=()):
    import sys
    health_check = sys.modules["app.api.v1.health_check"]

    def client_factory():
        client = MagicMock()
        guid = current_tenant().guid
        if guid in failing:
            client.table.side_effect = RuntimeError("down")
        return client

    hub = MagicMock()
    hub.health_check = AsyncMock(side_effect=lambda: {"tenant": current_tenant().guid})
    monkeypatch.setattr(health_check, "supabase_client", client_factory)
    monkeypatch.setattr(health_check, "esim_hub_service_instance", lambda: hub)
    return asyncio.run(health_check.health_check())


def test_health_multi_tenant_checks_each_live_tenant(multi, monkeypatch):
    body = _health(monkeypatch)
    assert body["status"] == "ok" and body["supabase"] == "ok"
    assert body["esim_hub"] == {"tenant": "tenant-a"}
    assert body["tenants"] == {"live": 3, "supabase_ok": 3, "supabase_failed": 0}
    assert "server_time" in body


def test_health_multi_tenant_reports_a_failing_tenant_by_count_only(multi, monkeypatch):
    body = _health(monkeypatch, failing=("tenant-b",))
    assert body["supabase"] == "failed"
    assert body["tenants"] == {"live": 3, "supabase_ok": 2, "supabase_failed": 1}
    assert "tenant-b" not in str(body)


def test_health_multi_tenant_without_live_tenants(monkeypatch):
    set_tenant_provider(TenantRegistry(Source(SUSPENDED)))
    body = _health(monkeypatch)
    assert body["supabase"] == body["esim_hub"] == "no_live_tenants"
    assert body["tenants"]["live"] == 0


def test_health_env_mode_unchanged_shape(monkeypatch):
    body = _health(monkeypatch)
    assert set(body) == {"status", "server_time", "supabase", "esim_hub"}
    assert body["supabase"] == "ok"
