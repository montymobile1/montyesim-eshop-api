"""GET /api/v1/captcha/hcaptcha.html: the hCaptcha page the mobile app opens in a WebView (public, no auth).

The page is the mobile team's HTML, unchanged apart from two substitutions: the site key (HTML-escaped)
into ``data-sitekey``, and an optional ``hl`` language into the api.js URL. Its inline script posts the
result to the app through the ``Captcha`` JavaScript channel; that script is allowed by the CSP through
its sha256 hash, so no other inline script can run.

404 unless HCAPTCHA_ENABLED=true (env, ``CaptchaFeatureRoute``), and 404 while HCAPTCHA_SITEKEY (env) is unset.
"""

import base64
import hashlib
import html
import re

from fastapi import APIRouter, HTTPException
from starlette.responses import HTMLResponse

from app.api.captcha._route import CaptchaFeatureRoute
from app.services.captcha_service import hcaptcha_sitekey

router = APIRouter(route_class=CaptchaFeatureRoute)

#: Relative to the /api/v1 router it is registered on (app/api/v1/__init__.py).
HCAPTCHA_PAGE_PATH = "/captcha/hcaptcha.html"

# As sent by the mobile team. Only the two marked attribute values are substituted.
HCAPTCHA_PAGE_TEMPLATE = """<!doctype html>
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
_SITEKEY_SLOT = 'data-sitekey="YOUR_SITEKEY"'
_API_JS_SLOT = 'src="https://js.hcaptcha.com/1/api.js"'

#: ?hl= values accepted: 2 to 5 letters or hyphens (en, ar, pt-BR, zh-CN). Anything else is ignored and
#: hCaptcha picks the language itself, so a bad value never breaks the login screen.
_HL_PATTERN = re.compile(r"[A-Za-z-]{2,5}")


def _inline_script_hash(page: str) -> str:
    body = re.search(r"<script>(.*?)</script>", page, re.DOTALL).group(1)
    return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii") + "'"


_HCAPTCHA_SOURCES = "https://js.hcaptcha.com https://*.hcaptcha.com"
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    f"script-src 'self' {_inline_script_hash(HCAPTCHA_PAGE_TEMPLATE)} {_HCAPTCHA_SOURCES}",
    f"frame-src 'self' {_HCAPTCHA_SOURCES}",
    f"style-src 'self' {_HCAPTCHA_SOURCES}",
    f"connect-src 'self' {_HCAPTCHA_SOURCES}",
    "object-src 'none'",
    "base-uri 'none'",
])


def render_hcaptcha_page(sitekey: str, hl: str | None = None) -> str:
    page = HCAPTCHA_PAGE_TEMPLATE.replace(_SITEKEY_SLOT, f'data-sitekey="{html.escape(sitekey, quote=True)}"')
    if hl and _HL_PATTERN.fullmatch(hl):
        page = page.replace(_API_JS_SLOT, f'src="https://js.hcaptcha.com/1/api.js?hl={hl}"')
    return page


@router.get(HCAPTCHA_PAGE_PATH, include_in_schema=False)
async def hcaptcha_page(hl: str | None = None) -> HTMLResponse:
    sitekey = hcaptcha_sitekey()
    if not sitekey:
        raise HTTPException(status_code=404, detail="Not Found")
    return HTMLResponse(
        content=render_hcaptcha_page(sitekey, hl),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": CONTENT_SECURITY_POLICY,
            "X-Content-Type-Options": "nosniff",
        },
    )
