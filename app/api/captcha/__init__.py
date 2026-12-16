"""hCaptcha for the mobile app's anonymous login (docs/hcaptcha.md).

* ``page``: GET /api/v1/captcha/hcaptcha.html, the page the app opens in a WebView.
* ``login``: POST /api/v1/auth/tmp-login-captcha, the anonymous login behind an hCaptcha check.
* ``tmp_login_block``: while the flag is on, POST /api/v1/auth/tmp-login answers 403 CAPTCHA_LOGIN_REQUIRED.
* ``errors``: the captcha error responses (English / Arabic).

All three exist only while HCAPTCHA_ENABLED=true in the environment (``_route.CaptchaFeatureRoute``). With the flag
off, the page and /tmp-login-captcha answer 404 and /tmp-login works as before. authentication.py is not edited.
"""
