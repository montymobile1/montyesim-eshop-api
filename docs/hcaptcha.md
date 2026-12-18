# hCaptcha on the anonymous login

hCaptcha can protect **`POST /api/v1/auth/tmp-login`** (anonymous login) and nothing else. It is configured per
deployment through environment variables and off by default: a deployment that sets nothing sees no change.
`/auth/login`, `/auth/resend-otp`, `/auth/verify_otp` and every other endpoint never require a captcha.

| `HCAPTCHA_ENABLED` (env) | `POST /api/v1/auth/tmp-login` |
|---|---|
| `true` | Requires `X-Captcha-Token` (400 `captcha_required` / 403 `captcha_failed`), then the normal flow and response. |
| anything else, or unset (default) | Exactly as before: no token needed, a token sent anyway is ignored. |

The check is `require_captcha` (`app/dependencies/captcha.py`), declared on the `/tmp-login` route in
`app/api/v1/authentication.py`; it returns immediately when the flag is off.

## For the mobile team

**Page URL** (open it top-level in the WebView, no auth, no headers needed):

```
https://<api-host>/api/v1/captcha/hcaptcha.html
https://<api-host>/api/v1/captcha/hcaptcha.html?hl=ar      # optional language: 2–5 letters or hyphens (en, ar, pt-BR)
```

- The page is your HTML unchanged, with the deployment's site key in `data-sitekey`. It calls the `Captcha`
  JavaScript channel with `{"type":"success","token":...}`, `{"type":"expired"}` or `{"type":"error","error":...}`.
- An invalid `hl` is ignored (hCaptcha picks the language itself); it never breaks the page.
- **404** = hCaptcha is not configured on this deployment: skip the captcha step.
- The page is sent with `Cache-Control: no-store` and a Content-Security-Policy that allows only this host and
  hCaptcha (`https://js.hcaptcha.com`, `https://*.hcaptcha.com`), plus the page's own inline script by hash. Don't
  inject extra inline scripts into it (e.g. with `runJavaScript`) and don't rely on `eval`: the CSP blocks both.
  JavaScript channels are fine.
- No `X-Frame-Options`; it is meant to be loaded top-level, not framed.

**Sending the token:** put it in a header on the anonymous-login request.

```
POST /api/v1/auth/tmp-login     X-Device-ID: <device id>     X-Captcha-Token: <token>
```

A token is single-use and expires after about 2 minutes: solve a new captcha for every anonymous login.

| Response | Meaning | App should |
|---|---|---|
| 400, `developerMessage: "captcha_required"` | No token sent | Show the captcha |
| 403, `developerMessage: "captcha_failed"` | Token rejected, expired, reused, or hCaptcha unreachable | Reset the widget, ask to solve again |

`title` carries the text in the request's language (Accept-Language `ar`, otherwise English). Match on
`developerMessage`. With the captcha on, a request missing `X-Device-ID` also gets `captcha_required` (the captcha is
checked before header validation is reported); sending both headers avoids that.

## For the web portal

If the portal calls `/auth/tmp-login`, use hCaptcha's own JS widget with the same site key and send
`X-Captcha-Token` the same way. CORS already allows the header.

## For operators (per deployment)

All settings are **environment variables**, never read from or written to app_config:

| Setting | Notes |
|---|---|
| `HCAPTCHA_ENABLED` | `true` (case-insensitive) turns the captcha on for `/auth/tmp-login` on this deployment. Anything else, or unset, is off. Turn it on only after every caller of `/auth/tmp-login` there sends a token (or the service key), or their anonymous logins start failing with 400. |
| `HCAPTCHA_SITEKEY` | Public site key (not a secret). Empty or unset: the page is 404. |
| `HCAPTCHA_SECRET` | Required when the flag is on. Never logged. |
| `CAPTCHA_BYPASS_SERVICE_KEY` | Optional. Trusted server-to-server callers (MCP service, SDK backends) send it as `X-Service-Key` to skip the captcha. Unset: nobody is exempt. Never put it in an app or web page. |

The captcha fails closed: with the flag on, a missing `HCAPTCHA_SECRET`, a timeout (5 s) or an hCaptcha outage refuses
the anonymous login (403) and logs a warning. Only hCaptcha's `error-codes` are logged, never the token or the secret.

Rollout: set `HCAPTCHA_SITEKEY` + `HCAPTCHA_SECRET` → ship app (and web) builds that send the token on `/tmp-login` →
if a server-side caller uses `/tmp-login`, set `CAPTCHA_BYPASS_SERVICE_KEY` on both sides → set `HCAPTCHA_ENABLED=true`
in that deployment's environment. To roll back, unset it (or set anything other than `true`).
