# hCaptcha on the anonymous login

The API offers an anonymous login protected by hCaptcha, **`POST /api/v1/auth/tmp-login-captcha`**, next to the
existing **`POST /api/v1/auth/tmp-login`**, which is unchanged and never asks for a captcha. It is configured per
deployment through environment variables and off by default: a deployment that sets nothing sees no change.
`/auth/login`, `/auth/resend-otp`, `/auth/verify_otp` and every other endpoint are untouched.

## For the mobile team

**1. Show the captcha.** Open this page top-level in the WebView (no auth, no headers needed):

```
https://<api-host>/api/v1/captcha/hcaptcha.html
https://<api-host>/api/v1/captcha/hcaptcha.html?hl=ar      # optional language: 2–5 letters or hyphens (en, ar, pt-BR)
```

- The page is your HTML unchanged, with the deployment's site key in `data-sitekey`. It calls the `Captcha`
  JavaScript channel with `{"type":"success","token":...}`, `{"type":"expired"}` or `{"type":"error","error":...}`.
- An invalid `hl` is ignored (hCaptcha picks the language itself); it never breaks the page.
- **404** = hCaptcha is not enabled on this deployment: skip the captcha and use `/auth/tmp-login`.
- The page is sent with `Cache-Control: no-store` and a Content-Security-Policy that allows only this host and
  hCaptcha (`https://js.hcaptcha.com`, `https://*.hcaptcha.com`), plus the page's own inline script by hash. Don't
  inject extra inline scripts into it (e.g. with `runJavaScript`) and don't rely on `eval`: the CSP blocks both.
  JavaScript channels are fine.
- No `X-Frame-Options`; it is meant to be loaded top-level, not framed.

**2. Log in with the token.** Same request as `/auth/tmp-login` (same body, same `X-Device-ID`), on the new path and
with the token in a header:

```
POST /api/v1/auth/tmp-login-captcha     X-Device-ID: <device id>     X-Captcha-Token: <token>
{"email": "..."}
```

On success the response is exactly the one `/auth/tmp-login` returns (the endpoint runs the `/tmp-login` code after
the captcha). A token is single-use and expires after about 2 minutes: solve a new captcha for every login.

| Response | Meaning | App should |
|---|---|---|
| 404 | hCaptcha not enabled on this deployment | Use `/auth/tmp-login` |
| 400, `developerMessage: "captcha_required"` | No token sent | Show the captcha |
| 403, `developerMessage: "captcha_failed"` | Token rejected, expired, reused, or hCaptcha unreachable | Reset the widget, ask to solve again |
| Anything else | Exactly what `/auth/tmp-login` would answer | Same handling as `/auth/tmp-login` |

`title` carries the captcha error in the request's language (Accept-Language `ar`, otherwise English). Match on
`developerMessage`. The body and `X-Device-ID` are validated before the captcha, exactly as on `/tmp-login`, so a
malformed request gets the usual validation error and does not spend the token.

## For the web portal

The portal can keep calling `/auth/tmp-login`. To use the captcha instead, render hCaptcha's own JS widget with the
same site key and call `/auth/tmp-login-captcha` with `X-Captcha-Token`. CORS already allows the header.

## For operators (per deployment)

All settings are **environment variables**, never read from or written to app_config:

| Setting | Notes |
|---|---|
| `HCAPTCHA_ENABLED` | `true` (case-insensitive) turns on the page and `/auth/tmp-login-captcha`. Anything else, or unset, = both answer 404. `/auth/tmp-login` is never affected. |
| `HCAPTCHA_SITEKEY` | Public site key from the hCaptcha dashboard (not a secret). Unset: the page answers 404. |
| `HCAPTCHA_SECRET` | Required when the flag is on. Never logged. |

The captcha fails closed: with the flag on, a missing `HCAPTCHA_SECRET`, a timeout (5 s) or an hCaptcha outage
refuses the login (403) and logs a warning. Only hCaptcha's `error-codes` are logged, never the token or the secret.
`remoteip` sent to hCaptcha is the real client IP (Cloudflare / trusted proxy hops), not a caller-supplied header.

Both new routes are left out of the OpenAPI schema; this page is their documentation.

Rollout: set `HCAPTCHA_SITEKEY` + `HCAPTCHA_SECRET` + `HCAPTCHA_ENABLED=true` → ship app builds that use the page and
`/auth/tmp-login-captcha`. Older builds keep working on `/auth/tmp-login`. Turning the flag off makes the new
endpoint 404, so builds should fall back to `/auth/tmp-login` on a 404.
