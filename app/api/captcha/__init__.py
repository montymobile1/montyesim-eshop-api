"""hCaptcha for the mobile app's anonymous login (docs/hcaptcha.md).

* ``page``: GET /api/v1/captcha/hcaptcha.html, the page the app opens in a WebView.
* ``login``: POST /api/v1/auth/tmp-login-captcha, the anonymous login behind an hCaptcha check.

Both exist only while HCAPTCHA_ENABLED=true in the environment (``_route.CaptchaFeatureRoute``). The existing
POST /api/v1/auth/tmp-login is not touched and never asks for a captcha.
"""
