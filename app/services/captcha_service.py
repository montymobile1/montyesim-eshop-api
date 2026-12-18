"""hCaptcha verification for the anonymous login (POST /api/v1/auth/tmp-login).

Per-deployment configuration, nothing deployment-specific in code:

* ``HCAPTCHA_ENABLED`` (env only, default off): exactly ``true`` (case and surrounding spaces ignored) turns it on;
  anything else, unset included, is off. When on, POST /api/v1/auth/tmp-login requires an
  ``X-Captcha-Token`` header. Off, it behaves exactly as before. No other endpoint is gated.
* ``HCAPTCHA_SITEKEY`` (env only, via get_secret): public, but deployment-bound like the secret it pairs with, so
  it is never read from or seeded into app_config. Served in /api/v1/captcha/hcaptcha.html and sent to siteverify.
* ``HCAPTCHA_SECRET`` (env only, via get_secret): never stored in app_config, never logged.
* ``CAPTCHA_BYPASS_SERVICE_KEY`` (env only): trusted server-to-server callers (the MCP service, SDK
  backends) skip the captcha by sending it in ``X-Service-Key``. Unset: nobody is exempt.

Every failure mode fails closed: a missing secret, an unreachable hCaptcha, a timeout, a non-200 answer or
an unparseable body all count as a failed captcha. Neither the token nor the secret is ever logged.
"""

import asyncio
import hmac
import os

import httpx
from loguru import logger

from app.config.helper import MissingSecretError, get_secret

HCAPTCHA_VERIFY_URL = "https://api.hcaptcha.com/siteverify"
#: Total time allowed for one siteverify call (connect + send + read).
HCAPTCHA_TIMEOUT_SECONDS = 5.0
#: Tokens longer than this are rejected without calling hCaptcha (real tokens are a few KB at most).
MAX_CAPTCHA_TOKEN_LENGTH = 16384

#: siteverify error-codes that mean our configuration is wrong rather than the user's answer.
_MISCONFIGURATION_CODES = ("missing-input-secret", "invalid-input-secret", "sitekey-secret-mismatch",
                           "invalid-sitekey", "not-using-dummy-secret")


def hcaptcha_enabled() -> bool:
    """HCAPTCHA_ENABLED from the environment (not a secret, so os.getenv; never read from or written to app_config).
    Only "true" is on."""
    return (os.getenv("HCAPTCHA_ENABLED") or "").strip().lower() == "true"


def hcaptcha_sitekey() -> str:
    """The public site key from the environment, or "" when this client has not configured hCaptcha.

    Env only (get_secret: no app_config read, no seeding into app_config), like HCAPTCHA_SECRET."""
    try:
        return get_secret("HCAPTCHA_SITEKEY").strip()
    except MissingSecretError:
        return ""


def has_valid_service_key(provided: str | None) -> bool:
    """True only when ``provided`` equals CAPTCHA_BYPASS_SERVICE_KEY (constant-time compare)."""
    if not provided:
        return False
    try:
        expected = get_secret("CAPTCHA_BYPASS_SERVICE_KEY")
    except MissingSecretError:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _error_codes(body: dict) -> list[str]:
    codes = body.get("error-codes")
    if not isinstance(codes, list):
        return []
    return [str(code)[:64] for code in codes[:10]]


async def _post_siteverify(data: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=HCAPTCHA_TIMEOUT_SECONDS) as client:
        return await client.post(HCAPTCHA_VERIFY_URL, data=data)


async def verify_hcaptcha(token: str, remote_ip: str | None) -> bool:
    """Ask hCaptcha whether ``token`` is a valid, unused answer. True only on ``success: true``."""
    if not token or len(token) > MAX_CAPTCHA_TOKEN_LENGTH:
        return False
    try:
        secret = get_secret("HCAPTCHA_SECRET")
    except MissingSecretError:
        logger.warning("hCaptcha: HCAPTCHA_SECRET is not set; captcha verification fails closed")
        return False

    data = {"secret": secret, "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip
    sitekey = hcaptcha_sitekey()
    if sitekey:
        data["sitekey"] = sitekey

    try:
        response = await asyncio.wait_for(_post_siteverify(data), timeout=HCAPTCHA_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        logger.warning("hCaptcha: siteverify timed out; captcha verification fails closed")
        return False
    except httpx.HTTPError as exc:
        # The exception type only: its message is not needed and the request body holds the secret.
        logger.warning(f"hCaptcha: siteverify unreachable ({type(exc).__name__}); captcha verification fails closed")
        return False

    if response.status_code != 200:
        logger.warning(f"hCaptcha: siteverify answered HTTP {response.status_code}; captcha verification fails closed")
        return False
    try:
        body = response.json()
    except ValueError:
        logger.warning("hCaptcha: siteverify answered a non-JSON body; captcha verification fails closed")
        return False
    if not isinstance(body, dict):
        logger.warning("hCaptcha: siteverify answered an unexpected body; captcha verification fails closed")
        return False

    if body.get("success") is True:
        return True
    codes = _error_codes(body)
    if any(code in _MISCONFIGURATION_CODES for code in codes):
        logger.warning(f"hCaptcha: verification failed, check HCAPTCHA_SECRET / HCAPTCHA_SITEKEY: error-codes={codes}")
    else:
        logger.info(f"hCaptcha: verification failed: error-codes={codes}")
    return False
