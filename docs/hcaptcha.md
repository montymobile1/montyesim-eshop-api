# hCaptcha on the anonymous login

The anonymous (guest) login can be protected by hCaptcha. It is configured per deployment through environment
variables and **off by default**: a deployment that sets nothing sees no change.

| `HCAPTCHA_ENABLED` | `POST /api/v1/auth/tmp-login` | `POST /api/v1/auth/tmp-login-captcha` | `GET /api/v1/captcha/hcaptcha.html` |
|---|---|---|---|
| not `true` (default) | works exactly as before | 404 | 404 |
| `true` | **403 `CAPTCHA_LOGIN_REQUIRED`** | anonymous login with a captcha token | the captcha page |

With the flag on, the anonymous login **only** works through `/auth/tmp-login-captcha`. `/auth/login`,
`/auth/resend-otp`, `/auth/verify_otp` and every other endpoint are untouched either way.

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

**3. The old endpoint while the flag is on.** `POST /auth/tmp-login` answers, before any validation:

```
403   developerMessage: "use /tmp-login-captcha"   title: "Guest login now requires a captcha. Please update the app."
```

(the title is in Arabic for Accept-Language `ar`). App builds without the captcha show that title; builds with it
should never call `/tmp-login` while the page answers 200.

## Who calls /tmp-login

Nothing in this repository calls it over HTTP. Its callers are front ends: the mobile app and any web portal or
SDK integration that offers guest checkout (the anonymous session it returns is what `POST /user/bundle/assign`,
order cancel and order details accept through `bearer_token_anonymous`). With the flag on, **every** such caller
must use `/auth/tmp-login-captcha` (web: hCaptcha's own JS widget with the same site key, sending
`X-Captcha-Token`; CORS already allows the header). The flag only affects new anonymous logins: sessions
issued before the switch are not revoked. The MCP endpoints do not use anonymous sessions (they reject them).

## For operators (per deployment)

All settings are **environment variables**, never read from or written to app_config:

| Setting | Notes |
|---|---|
| `HCAPTCHA_ENABLED` | `true` (case-insensitive): the page and `/auth/tmp-login-captcha` are on and `/auth/tmp-login` answers 403. Anything else, or unset: the page and `/auth/tmp-login-captcha` answer 404 and `/auth/tmp-login` works as before. |
| `HCAPTCHA_SITEKEY` | Public site key from the hCaptcha dashboard (not a secret). Unset: the page answers 404. |
| `HCAPTCHA_SECRET` | Required when the flag is on. Never logged. |

The captcha fails closed: with the flag on, a missing `HCAPTCHA_SECRET`, a timeout (5 s) or an hCaptcha outage
refuses the login (403) and logs a warning. Only hCaptcha's `error-codes` are logged, never the token or the secret.
`remoteip` sent to hCaptcha is the real client IP (Cloudflare / trusted proxy hops), not a caller-supplied header.

The new routes and the block are left out of the OpenAPI schema (the documented `/auth/tmp-login` contract is
unchanged); this page is their documentation.

### Rollout

Turning the flag on **breaks the guest login of every app build and front end that still calls `/auth/tmp-login`**.

1. Set `HCAPTCHA_SITEKEY` and `HCAPTCHA_SECRET`. Leave `HCAPTCHA_ENABLED` unset.
2. Ship the mobile app version that uses the page and `/auth/tmp-login-captcha` (falling back to `/auth/tmp-login`
   when the page answers 404). Migrate any web portal / SDK guest checkout the same way.
3. Turn `HCAPTCHA_ENABLED=true` **only after that app version is live in the stores and forced** (minimum version /
   force update), and every other front end of the deployment is migrated. Older builds then get the 403 above.
4. To roll back, unset the flag: `/auth/tmp-login` works again at once and new builds fall back to it on the 404.
