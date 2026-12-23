"""TENANT_PROVIDER=em: tenant configs from Enterprise Manager (EM), the platform's client registry.

EM gives the shared backend one endpoint (EM API.md, "Internal feed"):

    GET {BACKEND_MANAGER_URL}/internal/v1/tenants?after=<revision>
    Authorization: Bearer {BACKEND_MANAGER_TOKEN}

    {"revision": 57, "tenants": [{"id", "slug", "status", "schema_version", "revision",
                                  "settings": {...}, "secrets": {...}}]}

  * after=0 returns every tenant; after=N only the tenants changed since revision N.
  * Any change in EM (settings, secrets, status, schema version) bumps the tenant's revision.
  * settings and secrets (already decrypted by EM) are filled only for ACTIVE tenants, so a suspended or
    archived tenant is cut off at the next poll.

How the backend uses it:
  * at start, one full read (after=0); then a background thread polls every BACKEND_MANAGER_POLL_SECONDS
    (default 30) with after=<last revision> and applies the changed tenants;
  * requests and jobs only read the in-memory snapshot: they never wait for EM;
  * a tenant's settings_version is its EM revision, so the per-tenant objects (Supabase, Stripe, Firebase...)
    are rebuilt by tenant_resource() when EM changes the client;
  * EM unreachable or a bad answer: logged, the last good snapshot is kept, the next poll retries;
  * EM never answered since the backend started: get() raises TenantSourceUnavailableError (503), so clients
    are not told "not found" while the real problem is EM;
  * a full read is repeated every BACKEND_MANAGER_FULL_SYNC_SECONDS (default 3600), and at once if EM's
    revision goes backwards (EM database restored).

This provider is its own cache: get_tenant_provider() does not wrap it in the TenantRegistry.
Nothing here logs a setting or secret value, nor the token.
"""

import os
import threading
import time
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

from loguru import logger

from app.tenancy.models import TenantConfig, TenantSourceUnavailableError, TenantStatus
from app.tenancy.resources import reset_tenant_resources

FEED_PATH = "/internal/v1/tenants"

DEFAULT_POLL_SECONDS = 30.0
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_FULL_SYNC_SECONDS = 3600.0
#: Floor of the poll interval, so a typo cannot turn the poller into a busy loop against EM.
MIN_POLL_SECONDS = 5.0

#: EM status -> backend status. PROVISIONING is not live yet: treated like DRAFT (404).
EM_STATUSES = {
    "DRAFT": TenantStatus.DRAFT,
    "PROVISIONING": TenantStatus.DRAFT,
    "ACTIVE": TenantStatus.LIVE,
    "SUSPENDED": TenantStatus.SUSPENDED,
    "ARCHIVED": TenantStatus.ARCHIVED,
}

#: EM stores some values under another name than the backend reads (open point with the EM developer).
#: EM name -> backend name; applied only when the backend name is not sent as well.
EM_KEY_ALIASES = {
    "FIREBASE_SERVICE_ACCOUNT": "FCM_BASE_64",
}

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class EmConfigError(ValueError):
    """BACKEND_MANAGER_URL or BACKEND_MANAGER_TOKEN is missing or invalid (names the variable, never the token)."""


class EmFeedError(RuntimeError):
    """EM could not be reached or sent an answer that is not the expected feed. Never holds a value."""


def _seconds(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning(f"{name} is not a number; using {default}")
        return default
    return max(value, minimum) if value > 0 else default


def em_base_url() -> str:
    url = (os.getenv("BACKEND_MANAGER_URL") or "").strip().rstrip("/")
    if not url:
        raise EmConfigError("BACKEND_MANAGER_URL is required with TENANT_PROVIDER=em (the Enterprise Manager address)")
    parts = urlsplit(url)
    if not parts.hostname or parts.scheme not in ("https", "http"):
        raise EmConfigError("BACKEND_MANAGER_URL must be an http(s) address")
    if parts.scheme != "https" and parts.hostname not in _LOCAL_HOSTS:
        # The feed carries every client's secrets: plain http is accepted only on this machine (development).
        raise EmConfigError("BACKEND_MANAGER_URL must use https (http only for localhost)")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise EmConfigError("BACKEND_MANAGER_URL must be a plain address, without user, query or fragment")
    return url


def em_token() -> str:
    token = (os.getenv("BACKEND_MANAGER_TOKEN") or "").strip()
    if not token:
        raise EmConfigError("BACKEND_MANAGER_TOKEN is required with TENANT_PROVIDER=em (EM service token)")
    return token


def http_feed_fetcher(base_url: str, token: str, timeout: float, transport=None) -> Callable[[int], Any]:
    """fetch(after) -> decoded JSON of the feed, over HTTPS. Raises EmFeedError (no value, no token inside).
    transport: an httpx transport for tests (httpx.MockTransport); None = the network."""
    import httpx

    client = httpx.Client(
        transport=transport,
        base_url=base_url,
        timeout=timeout,
        follow_redirects=False,   # a redirect must not carry the token elsewhere
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )

    def fetch(after: int) -> Any:
        try:
            response = client.get(FEED_PATH, params={"after": after})
        except httpx.HTTPError as exc:
            raise EmFeedError(f"EM cannot be reached ({exc.__class__.__name__})") from None
        if response.status_code in (401, 403):
            raise EmFeedError(f"EM refused the service token (HTTP {response.status_code}): "
                              f"check BACKEND_MANAGER_TOKEN and EM's MANAGER_SERVICE_TOKEN_HASHES")
        if response.status_code != 200:
            raise EmFeedError(f"EM answered HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError:
            raise EmFeedError("EM's answer is not JSON") from None

    return fetch


def _text_map(value: Any, where: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise EmFeedError(f"{where} is not an object")
    result: dict[str, str] = {}
    for key, item in value.items():
        if item is None:
            continue
        if isinstance(item, (dict, list)):
            raise EmFeedError(f"{where}.{key} is not a single value")
        result[str(key)] = str(item).lower() if isinstance(item, bool) else str(item)
    return result


def _with_aliases(values: dict[str, str]) -> dict[str, str]:
    for em_name, backend_name in EM_KEY_ALIASES.items():
        if em_name in values and backend_name not in values:
            values[backend_name] = values[em_name]
    return values


def _int(value: Any, where: str, *, optional: bool = False) -> Optional[int]:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise EmFeedError(f"{where} is not an integer")
    return value


def parse_tenant(raw: Any, index: int) -> TenantConfig:
    """One tenant of the feed -> TenantConfig. Raises EmFeedError naming the place, never a value."""
    where = f"tenants[{index}]"
    if not isinstance(raw, dict):
        raise EmFeedError(f"{where} is not an object")
    guid = raw.get("id")
    if not isinstance(guid, str) or not guid.strip():
        raise EmFeedError(f"{where}.id is missing")
    raw_status = str(raw.get("status") or "").strip().upper()
    status = EM_STATUSES.get(raw_status)
    if status is None:
        logger.warning(f"EM tenant {guid}: unknown status; treated as not live")
        status = TenantStatus.DRAFT
    return TenantConfig(
        guid=guid.strip().lower(),
        status=status,
        settings_version=_int(raw.get("revision"), f"{where}.revision"),
        db_version=_int(raw.get("schema_version"), f"{where}.schema_version", optional=True),
        settings=_with_aliases(_text_map(raw.get("settings"), f"{where}.settings")),
        secrets=_with_aliases(_text_map(raw.get("secrets"), f"{where}.secrets")),
    )


def parse_feed(data: Any) -> tuple[int, list[TenantConfig]]:
    """The whole answer -> (revision, tenants). All or nothing: one bad tenant rejects the answer."""
    if not isinstance(data, dict) or not isinstance(data.get("tenants"), list):
        raise EmFeedError('EM\'s answer is not {"revision": ..., "tenants": [...]}')
    revision = _int(data.get("revision"), "revision")
    tenants = [parse_tenant(raw, i) for i, raw in enumerate(data["tenants"])]
    return revision, tenants


class EmTenantProvider:
    """Tenants from EM's feed, kept in memory and refreshed by a background poller. Multi-tenant mode."""

    #: get_tenant_provider() does not wrap this provider in the TenantRegistry (it is its own cache).
    self_caching = True

    def __init__(self, *, fetch: Optional[Callable[[int], Any]] = None, poll_seconds: Optional[float] = None,
                 full_sync_seconds: Optional[float] = None, start: bool = True,
                 clock: Callable[[], float] = time.monotonic):
        if fetch is None:
            fetch = http_feed_fetcher(em_base_url(), em_token(),
                                      _seconds("BACKEND_MANAGER_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
        self._fetch = fetch
        self._poll_seconds = poll_seconds if poll_seconds is not None else _seconds(
            "BACKEND_MANAGER_POLL_SECONDS", DEFAULT_POLL_SECONDS, MIN_POLL_SECONDS)
        self._full_sync_seconds = full_sync_seconds if full_sync_seconds is not None else _seconds(
            "BACKEND_MANAGER_FULL_SYNC_SECONDS", DEFAULT_FULL_SYNC_SECONDS)
        self._clock = clock
        self._poll_lock = threading.Lock()        # one poll at a time
        self._by_guid: Mapping[str, TenantConfig] = {}   # replaced as a whole (readers need no lock)
        self._revision = 0
        self._loaded = False
        self._last_full_sync: Optional[float] = None
        self._failures = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.poll_once()   # first full read; a failure is logged and retried by the poller
        if start:
            self._thread = threading.Thread(target=self._run, name="em-tenant-poller", daemon=True)
            self._thread.start()

    # --- polling --------------------------------------------------------------------------------------------

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def loaded(self) -> bool:
        """True once EM has answered at least once since the backend started."""
        return self._loaded

    def poll_once(self) -> bool:
        """Read EM's feed once and apply it. Returns True on success; never raises for EM problems."""
        with self._poll_lock:
            full = (not self._loaded or self._last_full_sync is None
                    or self._clock() - self._last_full_sync >= self._full_sync_seconds)
            try:
                self._apply(full)
            except EmFeedError as exc:
                self._failures += 1
                if self._failures == 1 or self._failures % 20 == 0:
                    kept = "keeping the last tenants" if self._loaded else "no tenant is known yet"
                    logger.error(f"Enterprise Manager feed failed ({self._failures}x): {exc}; {kept}")
                return False
            if self._failures:
                logger.info(f"Enterprise Manager feed is back after {self._failures} failed poll(s)")
            self._failures = 0
            return True

    def _apply(self, full: bool) -> None:
        revision, tenants = parse_feed(self._fetch(0 if full else self._revision))
        if not full and revision < self._revision:
            # EM's revisions went backwards (database restored): read everything again.
            logger.warning("Enterprise Manager revision went backwards; reading every tenant again")
            revision, tenants = parse_feed(self._fetch(0))
            full = True

        old = self._by_guid
        new = {} if full else dict(old)
        for tenant in tenants:
            new[tenant.guid] = tenant
        changed = [guid for guid, t in new.items()
                   if guid not in old or old[guid].settings_version != t.settings_version
                   or old[guid].status != t.status]
        removed = [guid for guid in old if guid not in new]

        self._by_guid = new
        self._revision = max(revision, self._revision) if not full else revision
        if full:
            self._last_full_sync = self._clock()
        first = not self._loaded
        self._loaded = True

        for guid in changed + removed:
            # Drop the clients built with the old values (a suspended tenant's clients are freed too).
            reset_tenant_resources(guid)
        if first:
            logger.info(f"Enterprise Manager feed loaded: {len(new)} tenant(s), revision {self._revision}")
        elif changed or removed:
            logger.info(f"Enterprise Manager feed: {len(changed)} tenant(s) changed, {len(removed)} removed, "
                        f"revision {self._revision}")

    def _run(self) -> None:
        while not self._stop.wait(self._poll_seconds):
            try:
                self.poll_once()
            except Exception as exc:  # never let the poller thread die
                logger.error(f"Enterprise Manager poller error ({exc.__class__.__name__}); retrying")

    def close(self) -> None:
        """Stop the poller (tests, shutdown)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # --- TenantConfigProvider -------------------------------------------------------------------------------

    def peek(self, guid: str):
        """The snapshot's answer without blocking (used by the middleware on the event loop)."""
        if not guid:
            return None
        if not self._loaded:
            from app.tenancy.registry import MISSING
            return MISSING   # the middleware then calls get(), which tries EM once more
        return self._by_guid.get(guid.strip().lower())

    def get(self, guid: str) -> Optional[TenantConfig]:
        if not guid:
            return None
        if not self._loaded and not self.poll_once():
            raise TenantSourceUnavailableError("The Enterprise Manager has not answered yet")
        return self._by_guid.get(guid.strip().lower())

    def list_live(self) -> list[TenantConfig]:
        if not self._loaded:
            logger.warning("Enterprise Manager feed not loaded yet: no tenant to run jobs for")
            return []
        return [t for t in self._by_guid.values() if t.is_live]

    def default_tenant(self) -> Optional[TenantConfig]:
        return None
