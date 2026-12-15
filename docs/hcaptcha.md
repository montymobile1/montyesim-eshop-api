# hCaptcha on login (mobile app, web portal)

Per-client and off by default. A client that sets nothing sees no change.

## For the mobile team

**Page URL** (open it top-level in the WebView, no auth, no headers needed):

```
https://<api-host>/captcha/hcaptcha.html
https://<api-host>/captcha/hcaptcha.html?hl=ar      # optional language: 2–5 letters or hyphens (en, ar, pt-BR)
```

`<api-host>` is the same host the app calls for `/api/v1/...`; the page is at the root, not under `/api/v1`.

- The page is your HTML unchanged, with the client's site key in `data-sitekey`. It calls the `Captcha`
  JavaScript channel with `{"type":"success","token":...}`, `{"type":"expired"}` or `{"type":"error","error":...}`.
- An invalid `hl` is ignored (hCaptcha picks the language itself); it never breaks the page.
- **404** = hCaptcha is not configured for this client: skip the captcha step.
- The page is sent with `Cache-Control: no-store` and a Content-Security-Policy that allows only this host and
  hCaptcha (`https://js.hcaptcha.com`, `https://*.hcaptcha.com`), plus the page's own inline script by hash. Don't
  inject extra inline scripts into it (e.g. with `runJavaScript`): the CSP blocks them. JavaScript channels are fine.
- No `X-Frame-Options`; it is meant to be loaded top-level, not framed.

**Sending the token:** put the token in a header on the request it was solved for.

```
POST /api/v1/auth/login          X-Captcha-Token: <token>
POST /api/v1/auth/resend-otp     X-Captcha-Token: <token>
```

A token is single-use and expires after about 2 minutes: solve a new captcha for every login and every resend.
`/auth/verify_otp` and `/auth/tmp-login` do not take a captcha.

| Response | Meaning | App should |
|---|---|---|
| 400, `developerMessage: "captcha_required"` | No token sent | Show the captcha |
| 403, `developerMessage: "captcha_failed"` | Token rejected, expired, reused, or hCaptcha unreachable | Reset the widget, ask to solve again |

`title` / `message` carry the translated text (Accept-Language `en` / `ar`). Match on `developerMessage`.

## For the web portal

Use hCaptcha's own JS widget with the same site key and send `X-Captcha-Token` the same way. CORS already allows the
header.

## For operators (per client)

| Setting | Where | Notes |
|---|---|---|
| `HCAPTCHA_SITEKEY` | app_config | Public site key. Empty: the page is 404. |
| `HCAPTCHA_SECRET` | env only | Never in app_config, never logged. |
| `HCAPTCHA_ENABLED` | app_config | Default off. Turn on only after the client's mobile app **and** web portal send tokens, or their logins start failing with 400. |
| `CAPTCHA_BYPASS_SERVICE_KEY` | env only | Optional. Trusted server-to-server callers (MCP service, SDK backends) send it as `X-Service-Key` to skip the captcha. Unset: nobody is exempt. Never put it in an app or web page. |

The captcha fails closed: with the flag on, a missing `HCAPTCHA_SECRET`, a timeout (5 s) or an hCaptcha outage refuses
the login (403) and logs a warning. Only hCaptcha's `error-codes` are logged, never the token or the secret.

Rollout: set `HCAPTCHA_SITEKEY` + `HCAPTCHA_SECRET` → ship app and web builds that send the token → if the MCP service
logs in for that client, set `CAPTCHA_BYPASS_SERVICE_KEY` on both sides → set `HCAPTCHA_ENABLED=true`.
