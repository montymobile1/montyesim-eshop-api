"""POST /api/v1/auth/tmp-login-captcha: the anonymous login, behind an hCaptcha check.

Same request as POST /api/v1/auth/tmp-login (``LoginRequest`` body, ``X-Device-ID``) plus ``X-Captcha-Token``.
Once the token is verified it calls the /tmp-login route function itself (app/api/v1/authentication.py, not
edited), so the login logic and the response are exactly those of /tmp-login. /tmp-login is unchanged and still
needs no token; callers that do not show a captcha keep using it.

Order: the flag (route matching, 404 when off) -> FastAPI's validation of the body and X-Device-ID (as on
/tmp-login; an invalid request never spends a token) -> the captcha -> the /tmp-login logic.

Errors: no token -> 400 ``captcha_required``; a token hCaptcha does not accept (wrong, expired, reused) or
hCaptcha unreachable / misconfigured -> 403 ``captcha_failed`` (fails closed). ``developerMessage`` carries the
code; ``title`` the text in the request's language (English / Arabic, kept here rather than in the shared
locale files). Not in the OpenAPI schema; documented in docs/hcaptcha.md.
"""

from fastapi import APIRouter, Depends, Header, Request

from app.api.captcha._route import CaptchaFeatureRoute
from app.api.v1 import authentication
from app.dependencies.admin_security import rate_limit_ip
from app.dependencies.security import device_token
from app.exceptions import CustomException
from app.i18n import get_locale
from app.schemas.auth import AuthResponseDTO, LoginRequest
from app.schemas.response import Response
from app.services.captcha_service import verify_hcaptcha

#: Relative to the auth prefix (/api/v1/auth), next to /tmp-login.
TMP_LOGIN_CAPTCHA_PATH = "/tmp-login-captcha"

CAPTCHA_REQUIRED = "captcha_required"
CAPTCHA_FAILED = "captcha_failed"
_MESSAGES = {
    "en": {CAPTCHA_REQUIRED: "Please complete the captcha challenge.",
           CAPTCHA_FAILED: "Captcha verification failed. Please try again."},
    "ar": {CAPTCHA_REQUIRED: "يرجى إكمال اختبار التحقق (Captcha).",
           CAPTCHA_FAILED: "فشل اختبار التحقق (Captcha). يرجى المحاولة مرة أخرى."},
}

router = APIRouter(route_class=CaptchaFeatureRoute)


def _captcha_error(code: int, reason: str) -> CustomException:
    messages = _MESSAGES.get((get_locale() or "en")[:2].lower(), _MESSAGES["en"])
    # The global CustomException handler uses translate(name) as the title; a text that is not a locale key is
    # returned unchanged, so the title is this message. Not HTTPException: its handler rewrites 403 to 401.
    return CustomException(code=code, name=messages[reason], details=reason)


async def require_valid_captcha(token: str | None, request: Request) -> None:
    token = (token or "").strip()
    if not token:
        raise _captcha_error(400, CAPTCHA_REQUIRED)
    # rate_limit_ip: the client IP behind Cloudflare / the trusted proxy hops, not caller-chosen headers.
    if not await verify_hcaptcha(token, rate_limit_ip(request)):
        raise _captcha_error(403, CAPTCHA_FAILED)


@router.post(TMP_LOGIN_CAPTCHA_PATH, response_model=Response[AuthResponseDTO], dependencies=[Depends(device_token)],
             include_in_schema=False)
async def temporary_login_with_captcha(request: Request, login_request: LoginRequest,
                                       x_device_id: str = Header(None),
                                       x_captcha_token: str | None = Header(None)) -> Response[AuthResponseDTO]:
    await require_valid_captcha(x_captcha_token, request)
    return await authentication.temporary_login(login_request, x_device_id)
