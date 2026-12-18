"""hCaptcha: the public page, verify_hcaptcha, the service-key bypass and the gate on POST /api/v1/auth/tmp-login.

HCAPTCHA_ENABLED is read from the environment (monkeypatch.setenv); app_config is a dict (``config``) only to prove
it is never used. The hCaptcha HTTP call goes to an httpx.MockTransport (``siteverify``), and the AuthService
(``auth_service``) or Supabase (``supabase``) behind the routes is mocked: nothing touches the network or a database.
"""

import asyncio
import base64
import hashlib
import re
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from loguru import logger

from app.schemas.response import ResponseHelper
from app.services import captcha_service

SITEKEY = "10000000-ffff-ffff-ffff-000000000001"
SECRET = "0x-test-hcaptcha-secret-value"
TOKEN = "P1_eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.test-captcha-token"
SERVICE_KEY = "test-service-key-0123456789abcdef0123456789"
DEVICE = {"X-Device-ID": "device-1"}
PAGE = "/api/v1/captcha/hcaptcha.html"
TMP_LOGIN = "/api/v1/auth/tmp-login"
LOGIN_BODY = {"email": "user@example.com"}


@pytest.fixture(autouse=True)
def block_all_network(monkeypatch):
    class _NoNetworkSocket(socket.socket):
        def connect(self, *args, **kwargs):  # pragma: no cover - only runs on a bug
            raise AssertionError("a captcha test attempted a real network connection")

    monkeypatch.setattr(socket, "socket", _NoNetworkSocket)


@pytest.fixture(autouse=True)
def config(monkeypatch):
    """app_config as a dict; nothing is written back. Env values the tests rely on are cleared."""
    values: dict[str, str] = {}

    def get_first_by(self, where=None, *args, **kwargs):
        key = (where or {}).get("key")
        return SimpleNamespace(key=key, value=values[key]) if key in values else None

    monkeypatch.setattr("app.repo.config_repo.ConfigRepo.get_first_by", get_first_by)
    monkeypatch.setattr("app.repo.config_repo.ConfigRepo.insert_if_absent", lambda self, *a, **k: None,
                        raising=False)
    for name in ("HCAPTCHA_ENABLED", "HCAPTCHA_SITEKEY", "HCAPTCHA_SECRET", "CAPTCHA_BYPASS_SERVICE_KEY",
                 "ADMIN_TRUSTED_PROXY_HOPS", "ADMIN_TRUST_CF_CONNECTING_IP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HCAPTCHA_SECRET", SECRET)
    return values


class SiteVerify:
    """Records every siteverify call and answers with ``answer`` (a Response, an exception or a callable)."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.answer = httpx.Response(200, json={"success": True})

    async def handler(self, request: httpx.Request):
        self.calls.append(request)
        answer = self.answer
        if callable(answer) and not isinstance(answer, httpx.Response):
            answer = await answer(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def form(self, index=-1) -> dict:
        return dict(httpx.QueryParams(self.calls[index].content.decode()))


@pytest.fixture
def siteverify(monkeypatch):
    fake = SiteVerify()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(captcha_service.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(fake.handler), **kwargs))
    return fake


@pytest.fixture
def logs():
    lines: list[str] = []
    handler_id = logger.add(lines.append, format="{level} {message}", level="DEBUG")
    yield lines
    logger.remove(handler_id)


@pytest.fixture
def client():
    from app.main import esim_app
    return TestClient(esim_app, raise_server_exceptions=False)


@pytest.fixture
def auth_service(monkeypatch):
    """The AuthService behind the auth routes; every method answers success."""
    from app.api.v1 import authentication
    mocks = SimpleNamespace(
        login=AsyncMock(return_value=ResponseHelper.success_response()),
        resend_otp=AsyncMock(return_value=ResponseHelper.success_response()),
        temporary_login=AsyncMock(return_value=ResponseHelper.success_data_response(None, 0)),
    )
    for name, mock in vars(mocks).items():
        monkeypatch.setattr(authentication.service, name, mock)
    return mocks


@pytest.fixture
def supabase(monkeypatch):
    """Supabase behind AuthService.temporary_login: no user row, and an anonymous sign-in that records its
    payload. The real AuthService / DtoMapper code runs, so the response is the one /tmp-login builds today."""
    from app.api.v1 import authentication
    calls: list[dict] = []

    def sign_in_anonymously(payload):
        calls.append(payload)
        metadata = dict(payload["options"]["data"])
        return SimpleNamespace(user=SimpleNamespace(id="anon-user-1", email="", user_metadata=metadata),
                               session=SimpleNamespace(access_token="access-1", refresh_token="refresh-1"))

    user_repo = SimpleNamespace(get_first_by=lambda where=None, **kwargs: None)
    monkeypatch.setattr(authentication.service, "_AuthService__user_repo", user_repo)
    monkeypatch.setattr("app.services.auth_service.supabase_client",
                        lambda: SimpleNamespace(auth=SimpleNamespace(sign_in_anonymously=sign_in_anonymously)))
    return calls


def run(coro):
    return asyncio.run(coro)


# --- The page ------------------------------------------------------------------------------------------------


MOBILE_TEAM_PAGE = """<!doctype html>
<html lang="en">
  <head>
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <script>
      function captchaSolved(token) {
        Captcha.postMessage(JSON.stringify({ type: "success", token }));
      }
      function captchaExpired() {
        Captcha.postMessage(JSON.stringify({ type: "expired" }));
      }
      function captchaError(error) {
        Captcha.postMessage(JSON.stringify({ type: "error", error }));
      }
    </script>
    <script src="https://js.hcaptcha.com/1/api.js" async defer></script>
  </head>
  <body>
    <div
      class="h-captcha"
      data-sitekey="YOUR_SITEKEY"
      data-callback="captchaSolved"
      data-expired-callback="captchaExpired"
      data-error-callback="captchaError"
    ></div>
  </body>
</html>
"""


def test_page_is_the_mobile_team_html_with_the_sitekey(client, config, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    response = client.get(PAGE)
    assert response.status_code == 200
    assert response.text == MOBILE_TEAM_PAGE.replace("YOUR_SITEKEY", SITEKEY)


def test_page_escapes_the_sitekey(client, config, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", 'x"><script>alert(1)</script>&')
    page = client.get(PAGE).text
    assert 'data-sitekey="x&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;&amp;"' in page
    assert "<script>alert(1)" not in page


@pytest.mark.parametrize("stored", [None, "", "   "])
def test_page_is_404_when_the_deployment_has_no_sitekey(client, config, monkeypatch, stored):
    if stored is not None:
        monkeypatch.setenv("HCAPTCHA_SITEKEY", stored)
    response = client.get(PAGE)
    assert response.status_code == 404
    assert "h-captcha" not in response.text


def test_page_headers(client, config, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    response = client.get(PAGE)
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert "x-frame-options" not in response.headers
    csp = dict(part.strip().split(" ", 1) for part in response.headers["content-security-policy"].split(";"))
    for directive in ("script-src", "frame-src", "style-src", "connect-src"):
        assert csp[directive].split()[:1] == ["'self'"]
        assert {"https://js.hcaptcha.com", "https://*.hcaptcha.com"} <= set(csp[directive].split())
        assert "'unsafe-inline'" not in csp[directive] and "*" not in csp[directive].split()
    assert csp["default-src"] == "'self'"


def test_csp_allows_exactly_the_served_inline_script(client, config, monkeypatch):
    """The CSP hash is the sha256 of the inline script as served, so the callbacks run and nothing else inline."""
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    response = client.get(PAGE)
    inline = re.findall(r"<script>(.*?)</script>", response.text, re.DOTALL)
    assert len(inline) == 1
    digest = base64.b64encode(hashlib.sha256(inline[0].encode()).digest()).decode()
    script_src = [p for p in response.headers["content-security-policy"].split(";") if "script-src" in p][0]
    assert re.findall(r"'sha256-[^']+'", script_src) == [f"'sha256-{digest}'"]


@pytest.mark.parametrize("hl", ["en", "ar", "pt-BR", "zh-CN", "fr"])
def test_page_passes_a_valid_language_to_api_js(client, config, monkeypatch, hl):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    page = client.get(PAGE, params={"hl": hl}).text
    assert f'<script src="https://js.hcaptcha.com/1/api.js?hl={hl}" async defer></script>' in page


@pytest.mark.parametrize("hl", ["e", "abcdef", 'en"><x', "en&x=1", "e n", "en\n", "12", "en_US", ""])
def test_page_ignores_an_invalid_language(client, config, monkeypatch, hl):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    response = client.get(PAGE, params={"hl": hl})
    assert response.status_code == 200
    assert '<script src="https://js.hcaptcha.com/1/api.js" async defer></script>' in response.text
    assert "?hl=" not in response.text


def test_page_needs_no_auth_and_is_not_in_openapi(client, config, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    assert client.get(PAGE).status_code == 200  # no X-Device-ID, no bearer
    assert PAGE not in client.get("/openapi.json").json()["paths"]


def test_sitekey_is_read_from_the_environment_only(client, config):
    """An app_config row is ignored: without the env var the page stays 404."""
    config["HCAPTCHA_SITEKEY"] = SITEKEY
    assert client.get(PAGE).status_code == 404
    assert captcha_service.hcaptcha_sitekey() == ""


def test_sitekey_is_never_seeded_into_app_config(client, monkeypatch):
    """Reading the env value never writes an app_config row (get_config would)."""
    from app.repo.config_repo import ConfigRepo
    reads, writes = [], []
    monkeypatch.setattr(ConfigRepo, "get_first_by", lambda self, where=None, *a, **k: reads.append(where) or None)
    monkeypatch.setattr(ConfigRepo, "insert_if_absent", lambda self, *a, **k: writes.append((a, k)), raising=False)
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    assert client.get(PAGE).status_code == 200
    assert captcha_service.hcaptcha_sitekey() == SITEKEY
    assert not any((where or {}).get("key") == "HCAPTCHA_SITEKEY" for where in reads)
    assert writes == []


# --- verify_hcaptcha ------------------------------------------------------------------------------------------


def test_verify_success_posts_the_expected_form(siteverify, config, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    assert run(captcha_service.verify_hcaptcha(TOKEN, "203.0.113.7")) is True
    request = siteverify.calls[0]
    assert str(request.url) == "https://api.hcaptcha.com/siteverify"
    assert request.method == "POST"
    assert siteverify.form() == {"secret": SECRET, "response": TOKEN, "remoteip": "203.0.113.7", "sitekey": SITEKEY}


def test_verify_omits_remoteip_and_sitekey_when_unknown(siteverify):
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is True
    assert siteverify.form() == {"secret": SECRET, "response": TOKEN}


def test_verify_failure_logs_only_the_error_codes(siteverify, logs):
    siteverify.answer = httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})
    assert run(captcha_service.verify_hcaptcha(TOKEN, "203.0.113.7")) is False
    output = "\n".join(logs)
    assert "invalid-input-response" in output
    assert TOKEN not in output and SECRET not in output


def test_verify_misconfiguration_is_a_warning(siteverify, logs):
    siteverify.answer = httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-secret"]})
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False
    assert any(line.startswith("WARNING") and "invalid-input-secret" in line for line in logs)


@pytest.mark.parametrize("body", [{"success": "true"}, {"success": 1}, {}, {"success": None}])
def test_verify_accepts_only_success_true(siteverify, body):
    siteverify.answer = httpx.Response(200, json=body)
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False


def test_verify_timeout_fails_closed_with_a_warning(siteverify, logs):
    siteverify.answer = httpx.ReadTimeout("timed out")
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False
    assert any(line.startswith("WARNING") and "timed out" in line for line in logs)
    assert not any(TOKEN in line or SECRET in line for line in logs)


def test_verify_enforces_a_total_timeout(siteverify, monkeypatch):
    """A slow answer is cut off at the total budget, not per read."""
    monkeypatch.setattr(captcha_service, "HCAPTCHA_TIMEOUT_SECONDS", 0.05)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"success": True})

    siteverify.answer = slow
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False


def test_verify_default_timeout_is_five_seconds():
    assert captcha_service.HCAPTCHA_TIMEOUT_SECONDS == 5.0


def test_verify_unreachable_fails_closed_with_a_warning(siteverify, logs):
    siteverify.answer = httpx.ConnectError(f"connection refused while sending secret={SECRET}")
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False
    assert any(line.startswith("WARNING") and "ConnectError" in line for line in logs)
    assert not any(SECRET in line for line in logs)


@pytest.mark.parametrize("answer", [httpx.Response(500, text="oops"), httpx.Response(200, text="not json"),
                                    httpx.Response(200, json=["success", True])])
def test_verify_bad_answers_fail_closed(siteverify, answer):
    siteverify.answer = answer
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False


def test_verify_without_secret_fails_closed_without_calling(siteverify, monkeypatch, logs):
    monkeypatch.delenv("HCAPTCHA_SECRET")
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False
    assert siteverify.calls == []
    assert any(line.startswith("WARNING") and "HCAPTCHA_SECRET" in line for line in logs)


def test_secret_is_never_read_from_app_config(siteverify, monkeypatch, config):
    monkeypatch.delenv("HCAPTCHA_SECRET")
    config["HCAPTCHA_SECRET"] = SECRET
    assert run(captcha_service.verify_hcaptcha(TOKEN, None)) is False
    assert siteverify.calls == []


@pytest.mark.parametrize("token", ["", "x" * (captcha_service.MAX_CAPTCHA_TOKEN_LENGTH + 1)])
def test_verify_rejects_empty_or_oversized_tokens_without_calling(siteverify, token):
    assert run(captcha_service.verify_hcaptcha(token, None)) is False
    assert siteverify.calls == []


# --- Service-key bypass ---------------------------------------------------------------------------------------


def test_service_key_unset_exempts_nobody(monkeypatch):
    assert captcha_service.has_valid_service_key(SERVICE_KEY) is False
    assert captcha_service.has_valid_service_key("") is False


def test_service_key_must_match_exactly(monkeypatch):
    monkeypatch.setenv("CAPTCHA_BYPASS_SERVICE_KEY", SERVICE_KEY)
    assert captcha_service.has_valid_service_key(SERVICE_KEY) is True
    for wrong in (None, "", SERVICE_KEY[:-1], SERVICE_KEY + "x", SERVICE_KEY.upper(), "ünïcode"):
        assert captcha_service.has_valid_service_key(wrong) is False


def test_service_key_is_compared_in_constant_time(monkeypatch):
    calls = []
    real = captcha_service.hmac.compare_digest
    monkeypatch.setattr(captcha_service.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b))
    monkeypatch.setenv("CAPTCHA_BYPASS_SERVICE_KEY", SERVICE_KEY)
    captcha_service.has_valid_service_key("guess")
    assert calls == [(b"guess", SERVICE_KEY.encode())]


def test_service_key_is_never_read_from_app_config(config):
    config["CAPTCHA_BYPASS_SERVICE_KEY"] = SERVICE_KEY
    assert captcha_service.has_valid_service_key(SERVICE_KEY) is False


# --- The gate on POST /api/v1/auth/tmp-login ------------------------------------------------------------------

NOT_GATED = [("/api/v1/auth/login", "login"), ("/api/v1/auth/resend-otp", "resend_otp")]


@pytest.mark.parametrize("flag,on", [("true", True), ("TRUE", True), (" True ", True), (None, False), ("", False),
                                     ("false", False), ("1", False), ("yes", False), ("on", False), ("ture", False)])
def test_only_true_in_the_environment_turns_the_flag_on(monkeypatch, flag, on):
    if flag is not None:
        monkeypatch.setenv("HCAPTCHA_ENABLED", flag)
    assert captcha_service.hcaptcha_enabled() is on


def test_flag_is_never_read_from_app_config(client, config, auth_service, siteverify):
    """A HCAPTCHA_ENABLED row in app_config is ignored: without the env var /tmp-login needs no token."""
    config["HCAPTCHA_ENABLED"] = "true"
    assert captcha_service.hcaptcha_enabled() is False
    assert client.post(TMP_LOGIN, json=LOGIN_BODY, headers=DEVICE).status_code == 200
    assert siteverify.calls == []


def test_flag_is_never_seeded_into_app_config(monkeypatch):
    from app.repo.config_repo import ConfigRepo
    reads, writes = [], []
    monkeypatch.setattr(ConfigRepo, "get_first_by", lambda self, where=None, *a, **k: reads.append(where) or None)
    monkeypatch.setattr(ConfigRepo, "insert_if_absent", lambda self, *a, **k: writes.append((a, k)), raising=False)
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    assert captcha_service.hcaptcha_enabled() is True
    assert reads == [] and writes == []


@pytest.mark.parametrize("flag", [None, "", "false", "1", "ture"])
def test_flag_off_tmp_login_works_with_no_valid_or_garbage_token(client, supabase, siteverify, monkeypatch, flag):
    """Today's /tmp-login, with the real AuthService code and Supabase mocked: the token header is ignored."""
    if flag is not None:
        monkeypatch.setenv("HCAPTCHA_ENABLED", flag)
    responses = [client.post(TMP_LOGIN, json=LOGIN_BODY, headers=headers)
                 for headers in (DEVICE, {**DEVICE, "X-Captcha-Token": TOKEN}, {**DEVICE, "X-Captcha-Token": "garbage"})]
    assert [r.status_code for r in responses] == [200, 200, 200], [r.text for r in responses]
    assert responses[0].json() == responses[1].json() == responses[2].json()
    assert responses[0].json()["data"]["access_token"] == "access-1"
    assert len(supabase) == 3 and siteverify.calls == []


def test_flag_on_valid_token_gives_the_same_response_as_todays_tmp_login(client, supabase, siteverify, monkeypatch):
    today = client.post(TMP_LOGIN, json=LOGIN_BODY, headers=DEVICE)   # flag unset
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Captcha-Token": TOKEN})
    assert today.status_code == 200, today.text
    assert (response.status_code, response.json()) == (today.status_code, today.json())
    assert len(supabase) == 2 and supabase[0] == supabase[1]
    assert len(siteverify.calls) == 1 and siteverify.form()["response"] == TOKEN


def test_flag_on_supabase_failure_is_the_same_error_as_today(client, supabase, siteverify, monkeypatch):
    def broken():
        raise RuntimeError("supabase down")

    monkeypatch.setattr("app.services.auth_service.supabase_client", broken)
    today = client.post(TMP_LOGIN, json=LOGIN_BODY, headers=DEVICE)
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Captcha-Token": TOKEN})
    assert today.status_code == 400
    assert (response.status_code, response.json()) == (today.status_code, today.json())


@pytest.mark.parametrize("token", [None, "", "   "])
def test_flag_on_without_token_is_400_captcha_required(client, config, auth_service, siteverify, token, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    headers = DEVICE if token is None else {**DEVICE, "X-Captcha-Token": token}
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers=headers)
    assert response.status_code == 400
    body = response.json()
    assert body["developerMessage"] == "captcha_required"
    assert body["title"] == "Please complete the captcha challenge."
    auth_service.temporary_login.assert_not_awaited()
    assert siteverify.calls == []


def test_flag_on_with_a_rejected_token_is_403_captcha_failed(client, config, auth_service, siteverify, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    siteverify.answer = httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Captcha-Token": TOKEN})
    assert response.status_code == 403  # not rewritten to 401 by the HTTPException handler
    body = response.json()
    assert body["developerMessage"] == "captcha_failed"
    assert body["title"] == "Captcha verification failed. Please try again."
    auth_service.temporary_login.assert_not_awaited()


def test_flag_on_with_a_valid_token_passes(client, config, auth_service, siteverify, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Captcha-Token": TOKEN})
    assert response.status_code == 200, response.text
    auth_service.temporary_login.assert_awaited_once()
    assert siteverify.form()["response"] == TOKEN


def test_flag_on_and_hcaptcha_unreachable_is_403(client, config, auth_service, siteverify, logs, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    siteverify.answer = httpx.ConnectTimeout("down")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Captcha-Token": TOKEN})
    assert response.status_code == 403
    auth_service.temporary_login.assert_not_awaited()
    assert any(line.startswith("WARNING") and "hCaptcha" in line for line in logs)
    assert not any(TOKEN in line for line in logs)


def test_flag_on_without_secret_is_403(client, config, auth_service, siteverify, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    monkeypatch.delenv("HCAPTCHA_SECRET")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Captcha-Token": TOKEN})
    assert response.status_code == 403
    assert siteverify.calls == []


@pytest.mark.parametrize("language,required,failed", [
    ("ar", "يرجى إكمال اختبار التحقق (Captcha).", "فشل اختبار التحقق (Captcha). يرجى المحاولة مرة أخرى."),
    ("ar-SA", "يرجى إكمال اختبار التحقق (Captcha).", "فشل اختبار التحقق (Captcha). يرجى المحاولة مرة أخرى."),
    ("fr", "Please complete the captcha challenge.", "Captcha verification failed. Please try again."),
])
def test_captcha_errors_are_translated(client, config, auth_service, siteverify, language, required, failed, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "Accept-Language": language})
    assert (response.status_code, response.json()["title"]) == (400, required)
    siteverify.answer = httpx.Response(200, json={"success": False})
    response = client.post(TMP_LOGIN, json=LOGIN_BODY,
                           headers={**DEVICE, "Accept-Language": language, "X-Captcha-Token": TOKEN})
    assert (response.status_code, response.json()["title"]) == (403, failed)
    assert response.json()["developerMessage"] == "captcha_failed"


def test_remoteip_is_the_real_client_ip_not_a_spoofed_header(client, config, auth_service, siteverify, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    client.post(TMP_LOGIN, json=LOGIN_BODY, headers={
        **DEVICE, "X-Captcha-Token": TOKEN, "CF-Connecting-IP": "198.51.100.23",
        "X-Real-IP": "6.6.6.6", "X-Forwarded-For": "6.6.6.6, 203.0.113.9"})
    assert siteverify.form()["remoteip"] == "198.51.100.23"


def test_missing_device_id_with_the_flag_on_still_never_reaches_the_endpoint(client, config, auth_service,
                                                                            siteverify, monkeypatch):
    """FastAPI resolves every dependency before it reports header validation errors, so with the flag on a
    request without X-Device-ID gets captcha_required (the gate never skips itself). Either way: 400, no login."""
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY)
    assert response.status_code == 400
    assert response.json()["developerMessage"] == "captcha_required"
    auth_service.temporary_login.assert_not_awaited()
    assert siteverify.calls == []


def test_missing_device_id_with_the_flag_off_is_the_old_validation_error(client, config, auth_service):
    response = client.post(TMP_LOGIN, json=LOGIN_BODY)
    assert response.status_code == 400
    assert "captcha" not in response.text.lower()
    auth_service.temporary_login.assert_not_awaited()


# --- Trusted service callers ----------------------------------------------------------------------------------


def test_valid_service_key_skips_the_captcha(client, config, auth_service, siteverify, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    monkeypatch.setenv("CAPTCHA_BYPASS_SERVICE_KEY", SERVICE_KEY)
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Service-Key": SERVICE_KEY})
    assert response.status_code == 200, response.text
    auth_service.temporary_login.assert_awaited_once()
    assert siteverify.calls == []


def test_wrong_service_key_still_needs_a_captcha(client, config, auth_service, siteverify, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    monkeypatch.setenv("CAPTCHA_BYPASS_SERVICE_KEY", SERVICE_KEY)
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Service-Key": "nope"})
    assert response.status_code == 400
    auth_service.temporary_login.assert_not_awaited()


def test_no_bypass_secret_means_nobody_is_exempt(client, config, auth_service, siteverify, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Service-Key": SERVICE_KEY})
    assert response.status_code == 400
    auth_service.temporary_login.assert_not_awaited()


def test_service_key_is_not_logged(client, config, auth_service, siteverify, monkeypatch, logs):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    monkeypatch.setenv("CAPTCHA_BYPASS_SERVICE_KEY", SERVICE_KEY)
    client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Service-Key": SERVICE_KEY})
    client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "X-Service-Key": SERVICE_KEY + "x"})
    assert not any(SERVICE_KEY in line for line in logs)


# --- Only /tmp-login is gated ---------------------------------------------------------------------------------


@pytest.mark.parametrize("path,method", NOT_GATED)
def test_login_and_resend_otp_are_not_gated_even_with_the_flag_on(client, config, auth_service, siteverify,
                                                                  path, method, monkeypatch):
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
    response = client.post(path, json=LOGIN_BODY, headers=DEVICE)
    assert response.status_code == 200, response.text
    getattr(auth_service, method).assert_awaited_once()
    assert siteverify.calls == []


def test_only_tmp_login_carries_the_gate(client):
    from app.dependencies.captcha import require_captcha

    def gated(route):
        dependant = getattr(route, "dependant", None)
        return any(dep.call is require_captcha for dep in getattr(dependant, "dependencies", []))

    assert {(route.path, tuple(sorted(route.methods))) for route in client.app.routes if gated(route)} == {
        (TMP_LOGIN, ("POST",))}


def test_gate_does_not_change_the_tmp_login_openapi_contract(client):
    """The headers are read from the request, not declared, so /tmp-login's documented parameters are unchanged."""
    operation = client.get("/openapi.json").json()["paths"][TMP_LOGIN]["post"]
    names = {param["name"].lower() for param in operation.get("parameters", [])}
    assert names == {"x-device-id"}


def test_authentication_module_is_not_edited_for_the_gate():
    """The gate is attached from the captcha module; the auth routes module does not mention it."""
    source = (Path(__file__).resolve().parents[2] / "app/api/v1/authentication.py").read_text(encoding="utf-8")
    assert "captcha" not in source.lower()


def test_gate_attachment_fails_loudly_when_the_route_is_missing():
    from fastapi import APIRouter

    from app.dependencies.captcha import gate_anonymous_login
    with pytest.raises(RuntimeError, match="/tmp-login"):
        gate_anonymous_login(APIRouter())


def test_gate_attachment_is_idempotent_and_touches_only_tmp_login():
    from fastapi import APIRouter, Depends

    from app.dependencies.captcha import gate_anonymous_login, require_captcha

    def other_dependency():
        return None

    auth = APIRouter()

    @auth.post("/tmp-login", dependencies=[Depends(other_dependency)])
    async def tmp_login():
        return None

    @auth.post("/login", dependencies=[Depends(other_dependency)])
    async def login():
        return None

    gate_anonymous_login(auth)
    gate_anonymous_login(auth)
    by_path = {route.path: [dep.dependency for dep in route.dependencies] for route in auth.routes}
    assert by_path == {"/tmp-login": [other_dependency, require_captcha], "/login": [other_dependency]}
