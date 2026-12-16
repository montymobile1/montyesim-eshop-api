"""hCaptcha: the public page, verify_hcaptcha, POST /api/v1/auth/tmp-login-captcha and the block on
POST /api/v1/auth/tmp-login while the flag is on.

app_config is a dict (``config``), the hCaptcha HTTP call goes to an httpx.MockTransport (``siteverify``) and
Supabase is mocked (``supabase``): nothing here touches the network or a database. HCAPTCHA_ENABLED=true is set
for every test; the flag-off tests clear it.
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
DEVICE = {"X-Device-ID": "device-1"}
PAGE = "/api/v1/captcha/hcaptcha.html"
TMP_LOGIN = "/api/v1/auth/tmp-login"
TMP_LOGIN_CAPTCHA = "/api/v1/auth/tmp-login-captcha"
LOGIN_BODY = {"email": "user@example.com"}


@pytest.fixture(autouse=True)
def block_all_network(monkeypatch):
    class _NoNetworkSocket(socket.socket):
        def connect(self, *args, **kwargs):  # pragma: no cover - only runs on a bug
            raise AssertionError("a captcha test attempted a real network connection")

    monkeypatch.setattr(socket, "socket", _NoNetworkSocket)


@pytest.fixture(autouse=True)
def config(monkeypatch):
    """app_config as a dict; nothing is written back. The hCaptcha env is reset: flag on, secret set, no site key."""
    values: dict[str, str] = {}

    def get_first_by(self, where=None, *args, **kwargs):
        key = (where or {}).get("key")
        return SimpleNamespace(key=key, value=values[key]) if key in values else None

    monkeypatch.setattr("app.repo.config_repo.ConfigRepo.get_first_by", get_first_by)
    monkeypatch.setattr("app.repo.config_repo.ConfigRepo.insert_if_absent", lambda self, *a, **k: None,
                        raising=False)
    for name in ("HCAPTCHA_ENABLED", "HCAPTCHA_SITEKEY", "HCAPTCHA_SECRET",
                 "ADMIN_TRUSTED_PROXY_HOPS", "ADMIN_TRUST_CF_CONNECTING_IP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HCAPTCHA_ENABLED", "true")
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
def supabase(monkeypatch):
    """Supabase behind AuthService.temporary_login: no user row, and an anonymous sign-in that records its
    payload. The real AuthService / DtoMapper code runs, so the response is the one /tmp-login builds."""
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


@pytest.fixture
def auth_service(monkeypatch):
    """The AuthService behind the auth routes, mocked; every method answers success."""
    from app.api.v1 import authentication
    mocks = SimpleNamespace(
        login=AsyncMock(return_value=ResponseHelper.success_response()),
        resend_otp=AsyncMock(return_value=ResponseHelper.success_response()),
        temporary_login=AsyncMock(return_value=ResponseHelper.success_data_response(None, 0)),
    )
    for name, mock in vars(mocks).items():
        monkeypatch.setattr(authentication.service, name, mock)
    return mocks


def run(coro):
    return asyncio.run(coro)


def with_token(token=TOKEN, **extra):
    return {**DEVICE, "X-Captcha-Token": token, **extra}


def tmp_login_with_the_flag_off(client, monkeypatch, body, headers):
    """What /tmp-login answers today (flag off): the reference /tmp-login-captcha must match. Turns the flag back on."""
    monkeypatch.setenv("HCAPTCHA_ENABLED", "false")
    try:
        return client.post(TMP_LOGIN, json=body, headers=headers)
    finally:
        monkeypatch.setenv("HCAPTCHA_ENABLED", "true")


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


@pytest.mark.parametrize("flag", [None, "", "false", "1", "yes", "on", "ture"])
def test_page_is_404_when_the_flag_is_not_true(client, monkeypatch, flag):
    monkeypatch.setenv("HCAPTCHA_SITEKEY", SITEKEY)
    monkeypatch.delenv("HCAPTCHA_ENABLED")
    if flag is not None:
        monkeypatch.setenv("HCAPTCHA_ENABLED", flag)
    response = client.get(PAGE)
    assert response.status_code == 404
    assert "h-captcha" not in response.text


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


# --- The flag ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag,on", [("true", True), ("TRUE", True), (" True ", True), (None, False), ("", False),
                                     ("false", False), ("1", False), ("yes", False), ("on", False), ("ture", False)])
def test_only_true_turns_the_flag_on(monkeypatch, flag, on):
    monkeypatch.delenv("HCAPTCHA_ENABLED")
    if flag is not None:
        monkeypatch.setenv("HCAPTCHA_ENABLED", flag)
    assert captcha_service.hcaptcha_enabled() is on


def test_flag_is_never_read_from_app_config(config, monkeypatch):
    monkeypatch.delenv("HCAPTCHA_ENABLED")
    config["HCAPTCHA_ENABLED"] = "true"
    assert captcha_service.hcaptcha_enabled() is False


# --- POST /api/v1/auth/tmp-login-captcha ---------------------------------------------------------------------


@pytest.mark.parametrize("flag", [None, "false", "1"])
@pytest.mark.parametrize("method,kwargs", [
    ("post", {"json": LOGIN_BODY, "headers": with_token()}),
    ("post", {"content": b"{not json", "headers": {**with_token(), "Content-Type": "application/json"}}),
    ("post", {}),
    ("get", {}),
])
def test_flag_off_the_endpoint_is_an_ordinary_404(client, supabase, siteverify, monkeypatch, flag, method, kwargs):
    """Indistinguishable from a path that does not exist, whatever the method, headers or body."""
    monkeypatch.delenv("HCAPTCHA_ENABLED")
    if flag is not None:
        monkeypatch.setenv("HCAPTCHA_ENABLED", flag)
    response = getattr(client, method)(TMP_LOGIN_CAPTCHA, **kwargs)
    unknown = getattr(client, method)("/api/v1/auth/no-such-endpoint", **kwargs)
    assert response.status_code == 404
    assert (response.status_code, response.json()) == (unknown.status_code, unknown.json())
    assert supabase == [] and siteverify.calls == []


def test_flag_on_from_app_config_only_still_404(client, config, supabase, siteverify, monkeypatch):
    monkeypatch.delenv("HCAPTCHA_ENABLED")
    config["HCAPTCHA_ENABLED"] = "true"
    assert client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token()).status_code == 404
    assert supabase == []


def test_valid_token_returns_exactly_what_tmp_login_returns(client, supabase, siteverify, monkeypatch):
    expected = tmp_login_with_the_flag_off(client, monkeypatch, LOGIN_BODY, DEVICE)
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert expected.status_code == 200, expected.text
    assert (response.status_code, response.json()) == (expected.status_code, expected.json())
    assert response.json()["data"]["access_token"] == "access-1"
    # The same Supabase call, with the same payload, as /tmp-login.
    assert len(supabase) == 2 and supabase[0] == supabase[1]
    assert supabase[1]["options"]["data"]["device_id"] == "device-1"
    assert len(siteverify.calls) == 1 and siteverify.form()["response"] == TOKEN


def test_it_calls_the_tmp_login_route_logic(client, auth_service, siteverify):
    """Not a copy: the /tmp-login function (and the AuthService instance behind it) does the work."""
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert response.status_code == 200, response.text
    auth_service.temporary_login.assert_awaited_once()
    login_request, device_id = auth_service.temporary_login.await_args.args
    assert (login_request.email, device_id) == ("user@example.com", "device-1")


def test_supabase_failure_is_the_same_error_as_tmp_login(client, supabase, siteverify, monkeypatch):
    def broken():
        raise RuntimeError("supabase down")

    monkeypatch.setattr("app.services.auth_service.supabase_client", broken)
    expected = tmp_login_with_the_flag_off(client, monkeypatch, LOGIN_BODY, DEVICE)
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert expected.status_code == 400
    assert (response.status_code, response.json()) == (expected.status_code, expected.json())


@pytest.mark.parametrize("token", [None, "", "   "])
def test_no_token_is_400_captcha_required(client, supabase, siteverify, token):
    headers = DEVICE if token is None else with_token(token)
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=headers)
    assert response.status_code == 400
    body = response.json()
    assert body["developerMessage"] == "captcha_required"
    assert body["title"] == "Please complete the captcha challenge."
    assert supabase == [] and siteverify.calls == []


@pytest.mark.parametrize("error_code", ["invalid-input-response", "invalid-or-already-seen-response",
                                        "expired-input-response"])
def test_rejected_token_is_403_captcha_failed(client, supabase, siteverify, error_code):
    siteverify.answer = httpx.Response(200, json={"success": False, "error-codes": [error_code]})
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert response.status_code == 403  # not rewritten to 401 by the HTTPException handler
    body = response.json()
    assert body["developerMessage"] == "captcha_failed"
    assert body["title"] == "Captcha verification failed. Please try again."
    assert supabase == []


@pytest.mark.parametrize("answer", [httpx.ConnectTimeout("down"), httpx.ConnectError("refused"),
                                    httpx.Response(503, text="unavailable")])
def test_hcaptcha_unreachable_is_403_and_a_warning(client, supabase, siteverify, logs, answer):
    siteverify.answer = answer
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert response.status_code == 403
    assert response.json()["developerMessage"] == "captcha_failed"
    assert supabase == []
    assert any(line.startswith("WARNING") and "hCaptcha" in line for line in logs)
    assert not any(TOKEN in line or SECRET in line for line in logs)


def test_missing_secret_is_403(client, supabase, siteverify, monkeypatch):
    monkeypatch.delenv("HCAPTCHA_SECRET")
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert response.status_code == 403
    assert siteverify.calls == [] and supabase == []


@pytest.mark.parametrize("language,required,failed", [
    ("ar", "يرجى إكمال اختبار التحقق (Captcha).", "فشل اختبار التحقق (Captcha). يرجى المحاولة مرة أخرى."),
    ("ar-SA", "يرجى إكمال اختبار التحقق (Captcha).", "فشل اختبار التحقق (Captcha). يرجى المحاولة مرة أخرى."),
    ("fr", "Please complete the captcha challenge.", "Captcha verification failed. Please try again."),
])
def test_captcha_errors_are_translated(client, supabase, siteverify, language, required, failed):
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers={**DEVICE, "Accept-Language": language})
    assert (response.status_code, response.json()["title"]) == (400, required)
    siteverify.answer = httpx.Response(200, json={"success": False})
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token(**{"Accept-Language": language}))
    assert (response.status_code, response.json()["title"]) == (403, failed)
    assert response.json()["developerMessage"] == "captcha_failed"


def test_remoteip_is_the_real_client_ip_not_a_spoofed_header(client, supabase, siteverify):
    client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token(**{
        "CF-Connecting-IP": "198.51.100.23", "X-Real-IP": "6.6.6.6", "X-Forwarded-For": "6.6.6.6, 203.0.113.9"}))
    assert siteverify.form()["remoteip"] == "198.51.100.23"


@pytest.mark.parametrize("body,headers", [
    (LOGIN_BODY, {"X-Captcha-Token": TOKEN}),                  # no X-Device-ID
    ({"email": "not-an-email"}, with_token()),                 # same email validation as /tmp-login
])
def test_invalid_requests_fail_like_tmp_login_without_spending_the_token(client, supabase, siteverify, monkeypatch,
                                                                         body, headers):
    expected = tmp_login_with_the_flag_off(client, monkeypatch, body,
                                           {k: v for k, v in headers.items() if k != "X-Captcha-Token"})
    response = client.post(TMP_LOGIN_CAPTCHA, json=body, headers=headers)
    assert expected.status_code != 200
    assert (response.status_code, response.json()) == (expected.status_code, expected.json())
    assert siteverify.calls == [] and supabase == []


def test_token_and_secret_are_never_logged(client, supabase, siteverify, logs):
    client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    siteverify.answer = httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})
    client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert any("invalid-input-response" in line for line in logs)
    assert not any(TOKEN in line or SECRET in line for line in logs)


def test_new_endpoint_and_page_are_not_in_openapi(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert TMP_LOGIN_CAPTCHA not in paths and PAGE not in paths


def test_served_captcha_routes_keep_the_feature_route_class(client):
    from app.api.captcha._route import CaptchaFeatureRoute
    served = {route.path for route in client.app.routes if isinstance(route, CaptchaFeatureRoute)}
    assert served == {TMP_LOGIN_CAPTCHA, PAGE, TMP_LOGIN}


# --- /tmp-login: as today with the flag off, blocked with the flag on ------------------------------------------


@pytest.mark.parametrize("flag", [None, "", "false", "1", "yes"])
def test_flag_off_tmp_login_works_as_today_with_and_without_a_token(client, supabase, siteverify, monkeypatch,
                                                                     flag):
    monkeypatch.delenv("HCAPTCHA_ENABLED")
    if flag is not None:
        monkeypatch.setenv("HCAPTCHA_ENABLED", flag)
    responses = [client.post(TMP_LOGIN, json=LOGIN_BODY, headers=headers)
                 for headers in (DEVICE, with_token(), with_token("garbage"))]
    assert [r.status_code for r in responses] == [200, 200, 200], [r.text for r in responses]
    assert responses[0].json() == responses[1].json() == responses[2].json()
    assert responses[0].json()["data"]["access_token"] == "access-1"
    assert len(supabase) == 3 and siteverify.calls == []


def test_flag_off_tmp_login_validation_is_as_today(client, supabase, monkeypatch):
    monkeypatch.delenv("HCAPTCHA_ENABLED")
    assert client.post(TMP_LOGIN, json=LOGIN_BODY).status_code == 400            # no X-Device-ID
    assert "captcha" not in client.post(TMP_LOGIN, json=LOGIN_BODY).text.lower()
    assert client.post(TMP_LOGIN, json={"email": "x"}, headers=DEVICE).status_code != 200
    assert supabase == []


@pytest.mark.parametrize("headers", [DEVICE, with_token(), {}])
@pytest.mark.parametrize("body", [LOGIN_BODY, {"email": "not-an-email"}, None])
def test_flag_on_tmp_login_is_403_captcha_login_required(client, supabase, siteverify, headers, body):
    """Blocked before any validation, whatever the headers or body, even with a valid captcha token."""
    response = client.post(TMP_LOGIN, json=body, headers=headers)
    assert response.status_code == 403
    payload = response.json()
    assert payload["developerMessage"] == "use /tmp-login-captcha"
    assert payload["title"] == "Guest login now requires a captcha. Please update the app."
    assert supabase == [] and siteverify.calls == []


@pytest.mark.parametrize("language,title", [
    ("ar", "يتطلب تسجيل الدخول كزائر الآن اختبار التحقق (Captcha). يرجى تحديث التطبيق."),
    ("ar-SA", "يتطلب تسجيل الدخول كزائر الآن اختبار التحقق (Captcha). يرجى تحديث التطبيق."),
    ("en", "Guest login now requires a captcha. Please update the app."),
    ("fr", "Guest login now requires a captcha. Please update the app."),
])
def test_captcha_login_required_is_translated(client, supabase, language, title):
    response = client.post(TMP_LOGIN, json=LOGIN_BODY, headers={**DEVICE, "Accept-Language": language})
    assert (response.status_code, response.json()["title"]) == (403, title)


def test_flag_on_tmp_login_captcha_still_works_with_the_same_body(client, supabase, siteverify, monkeypatch):
    """The block is on the /tmp-login route only: /tmp-login-captcha calls authentication.temporary_login()
    directly and answers exactly what /tmp-login answered with the flag off."""
    expected = tmp_login_with_the_flag_off(client, monkeypatch, LOGIN_BODY, DEVICE)
    assert client.post(TMP_LOGIN, json=LOGIN_BODY, headers=DEVICE).status_code == 403
    response = client.post(TMP_LOGIN_CAPTCHA, json=LOGIN_BODY, headers=with_token())
    assert expected.status_code == 200
    assert (response.status_code, response.json()) == (200, expected.json())
    assert len(supabase) == 2 and supabase[0] == supabase[1]


def test_flag_on_other_methods_on_tmp_login_are_unchanged(client):
    assert client.get(TMP_LOGIN).status_code == 405


def test_block_is_registered_before_the_tmp_login_route(client):
    from app.api.captcha._route import CaptchaFeatureRoute
    routes = [route for route in client.app.routes if getattr(route, "path", None) == TMP_LOGIN]
    assert len(routes) == 2
    assert isinstance(routes[0], CaptchaFeatureRoute) and not isinstance(routes[1], CaptchaFeatureRoute)
    assert routes[1].endpoint.__module__ == "app.api.v1.authentication"


# --- The rest of /auth is untouched ----------------------------------------------------------------------


@pytest.mark.parametrize("path,method", [("/api/v1/auth/login", "login"), ("/api/v1/auth/resend-otp", "resend_otp")])
def test_login_and_resend_otp_never_ask_for_a_captcha(client, auth_service, siteverify, path, method):
    response = client.post(path, json=LOGIN_BODY, headers=DEVICE)
    assert response.status_code == 200, response.text
    getattr(auth_service, method).assert_awaited_once()
    assert siteverify.calls == []


def test_tmp_login_openapi_contract_is_unchanged(client):
    operation = client.get("/openapi.json").json()["paths"][TMP_LOGIN]["post"]
    assert {param["name"].lower() for param in operation.get("parameters", [])} == {"x-device-id"}


def test_no_captcha_dependency_on_any_existing_route(client):
    """Only the two captcha routes know about the captcha; no existing route gained a dependency from it."""
    from app.api.captcha import login
    for route in client.app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None or route.path in (TMP_LOGIN_CAPTCHA, PAGE):
            continue
        assert not any(dep.call is login.require_valid_captcha for dep in dependant.dependencies), route.path


def test_authentication_module_does_not_mention_the_captcha():
    source = (Path(__file__).resolve().parents[2] / "app/api/v1/authentication.py").read_text(encoding="utf-8")
    assert "captcha" not in source.lower()
