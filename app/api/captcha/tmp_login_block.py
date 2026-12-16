"""Blocks the old POST /api/v1/auth/tmp-login while HCAPTCHA_ENABLED=true, so the anonymous login only works
through POST /api/v1/auth/tmp-login-captcha. With the flag off nothing here matches and /tmp-login is as before.

This is a second route on the same path, registered just before the auth router (app/api/v1/__init__.py), with
``CaptchaFeatureRoute``: while the flag is on it matches first and answers 403 ``CAPTCHA_LOGIN_REQUIRED``
(developerMessage ``use /tmp-login-captcha``) before any validation; while it is off it never matches and the
request reaches the /tmp-login route in app/api/v1/authentication.py, which is not edited. Left out of the
OpenAPI schema, so /tmp-login's documented contract is unchanged.

/tmp-login-captcha is not affected: it calls ``authentication.temporary_login()`` directly, not through routing.
"""

from fastapi import APIRouter

from app.api.captcha._route import CaptchaFeatureRoute
from app.api.captcha.errors import CAPTCHA_LOGIN_REQUIRED, USE_TMP_LOGIN_CAPTCHA, captcha_error

#: Relative to the auth prefix (/api/v1/auth): the path of the route in authentication.py.
TMP_LOGIN_PATH = "/tmp-login"

router = APIRouter(route_class=CaptchaFeatureRoute)


@router.post(TMP_LOGIN_PATH, include_in_schema=False)
async def tmp_login_blocked_while_captcha_is_on() -> None:
    raise captcha_error(403, CAPTCHA_LOGIN_REQUIRED, USE_TMP_LOGIN_CAPTCHA)
