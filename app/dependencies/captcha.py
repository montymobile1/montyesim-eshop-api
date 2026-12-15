"""The hCaptcha gate on the anonymous login, POST /api/v1/auth/tmp-login, and nothing else.

The gate is attached from here (``gate_anonymous_login``, called in app/api/v1/__init__.py just before the auth
router is included), so app/api/v1/authentication.py is not edited. FastAPI builds the served routes from each
route's dependency list when ``include_router`` runs, so the dependency added here is part of the included
/tmp-login route and of no other.

The headers are read from the request instead of being declared as ``Header()`` parameters, so the OpenAPI
contract of /tmp-login is unchanged and, while HCAPTCHA_ENABLED is off, callers see no difference.

The error texts live here (English / Arabic, picked from the request's Accept-Language) rather than in the
shared ErrorMessages / locale files. ``developerMessage`` carries the stable codes ``captcha_required`` and
``captcha_failed``.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.routing import APIRoute
from loguru import logger

from app.dependencies.admin_security import rate_limit_ip
from app.exceptions import CustomException
from app.i18n import get_locale
from app.services.captcha_service import has_valid_service_key, hcaptcha_enabled, verify_hcaptcha

CAPTCHA_TOKEN_HEADER = "X-Captcha-Token"
SERVICE_KEY_HEADER = "X-Service-Key"
#: The one route gated, relative to the auth router (mounted at /api/v1/auth).
ANONYMOUS_LOGIN_PATH = "/tmp-login"

CAPTCHA_REQUIRED = "captcha_required"
CAPTCHA_FAILED = "captcha_failed"
_MESSAGES = {
    "en": {CAPTCHA_REQUIRED: "Please complete the captcha challenge.",
           CAPTCHA_FAILED: "Captcha verification failed. Please try again."},
    "ar": {CAPTCHA_REQUIRED: "يرجى إكمال اختبار التحقق (Captcha).",
           CAPTCHA_FAILED: "فشل اختبار التحقق (Captcha). يرجى المحاولة مرة أخرى."},
}


def _captcha_error(code: int, reason: str) -> CustomException:
    messages = _MESSAGES.get((get_locale() or "en")[:2].lower(), _MESSAGES["en"])
    # The global CustomException handler uses translate(name) as the title; a text that is not a locale key is
    # returned unchanged, so the title is this message. Not HTTPException: its handler rewrites 403 to 401.
    return CustomException(code=code, name=messages[reason], details=reason)


async def require_captcha(request: Request) -> None:
    if not hcaptcha_enabled():
        return
    if has_valid_service_key(request.headers.get(SERVICE_KEY_HEADER)):
        logger.info(f"captcha skipped for a trusted service caller on {request.url.path}")
        return
    token = (request.headers.get(CAPTCHA_TOKEN_HEADER) or "").strip()
    if not token:
        raise _captcha_error(400, CAPTCHA_REQUIRED)
    # rate_limit_ip: the client IP behind Cloudflare / the trusted proxy hops, not caller-chosen headers.
    if not await verify_hcaptcha(token, rate_limit_ip(request)):
        raise _captcha_error(403, CAPTCHA_FAILED)


def gate_anonymous_login(auth_router: APIRouter) -> None:
    """Add ``require_captcha`` to POST /tmp-login of ``auth_router``. Call it before the router is included.

    Raises at import if the route is not there, so a renamed or removed route cannot silently lose its gate.
    Calling it twice adds the dependency once."""
    routes = [route for route in auth_router.routes
              if isinstance(route, APIRoute) and route.path == ANONYMOUS_LOGIN_PATH and "POST" in route.methods]
    if len(routes) != 1:
        raise RuntimeError(f"hCaptcha gate: expected one POST {ANONYMOUS_LOGIN_PATH} route, found {len(routes)}")
    route = routes[0]
    if not any(dependency.dependency is require_captcha for dependency in route.dependencies):
        route.dependencies.append(Depends(require_captcha))
