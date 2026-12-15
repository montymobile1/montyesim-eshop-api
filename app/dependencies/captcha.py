"""``require_captcha``: the hCaptcha gate on POST /auth/login and POST /auth/resend-otp.

The headers are read from the request instead of being declared as ``Header()`` parameters, so the
OpenAPI contract of those legacy routes is unchanged and clients that never send them see no difference
while HCAPTCHA_ENABLED is off.
"""

from fastapi import Request
from loguru import logger

from app.config.constants import ErrorMessages
from app.dependencies.admin_security import rate_limit_ip
from app.exceptions import CustomException
from app.services.captcha_service import has_valid_service_key, hcaptcha_enabled, verify_hcaptcha

CAPTCHA_TOKEN_HEADER = "X-Captcha-Token"
SERVICE_KEY_HEADER = "X-Service-Key"


async def require_captcha(request: Request) -> None:
    if not hcaptcha_enabled():
        return
    if has_valid_service_key(request.headers.get(SERVICE_KEY_HEADER)):
        logger.info(f"captcha skipped for a trusted service caller on {request.url.path}")
        return
    token = (request.headers.get(CAPTCHA_TOKEN_HEADER) or "").strip()
    if not token:
        raise CustomException(code=400, name=ErrorMessages.CAPTCHA_REQUIRED, details="captcha_required")
    # rate_limit_ip: the client IP behind Cloudflare / the trusted proxy hops, not caller-chosen headers.
    if not await verify_hcaptcha(token, rate_limit_ip(request)):
        raise CustomException(code=403, name=ErrorMessages.CAPTCHA_FAILED, details="captcha_failed")
