"""The captcha error responses (English / Arabic, from the request's Accept-Language).

Kept here rather than in the shared ErrorMessages / locale files. The global CustomException handler uses
translate(name) as the title; a text that is not a locale key is returned unchanged, so the title is the message
below. ``developerMessage`` carries the stable code. Not HTTPException: its handler rewrites 403 to 401.
"""

from app.exceptions import CustomException
from app.i18n import get_locale

CAPTCHA_REQUIRED = "captcha_required"
CAPTCHA_FAILED = "captcha_failed"
CAPTCHA_LOGIN_REQUIRED = "CAPTCHA_LOGIN_REQUIRED"
#: developerMessage of CAPTCHA_LOGIN_REQUIRED (the blocked POST /auth/tmp-login).
USE_TMP_LOGIN_CAPTCHA = "use /tmp-login-captcha"

_MESSAGES = {
    "en": {CAPTCHA_REQUIRED: "Please complete the captcha challenge.",
           CAPTCHA_FAILED: "Captcha verification failed. Please try again.",
           CAPTCHA_LOGIN_REQUIRED: "Guest login now requires a captcha. Please update the app."},
    "ar": {CAPTCHA_REQUIRED: "يرجى إكمال اختبار التحقق (Captcha).",
           CAPTCHA_FAILED: "فشل اختبار التحقق (Captcha). يرجى المحاولة مرة أخرى.",
           CAPTCHA_LOGIN_REQUIRED: "يتطلب تسجيل الدخول كزائر الآن اختبار التحقق (Captcha). يرجى تحديث التطبيق."},
}


def captcha_message(reason: str) -> str:
    messages = _MESSAGES.get((get_locale() or "en")[:2].lower(), _MESSAGES["en"])
    return messages[reason]


def captcha_error(code: int, reason: str, developer_message: str | None = None) -> CustomException:
    return CustomException(code=code, name=captcha_message(reason), details=developer_message or reason)
