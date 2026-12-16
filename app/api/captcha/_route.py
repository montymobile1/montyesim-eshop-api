"""The route class of the hCaptcha routes: they exist only while HCAPTCHA_ENABLED=true (env)."""

from starlette.routing import Match
from starlette.types import Scope

from fastapi.routing import APIRoute

from app.services.captcha_service import hcaptcha_enabled


class CaptchaFeatureRoute(APIRoute):
    """With the flag off the route never matches, so any request to it, whatever its method, headers or body,
    gets the app's ordinary 404, exactly as for a path that does not exist. The flag is read on every request:
    changing it needs no restart beyond the environment change itself."""

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if not hcaptcha_enabled():
            return Match.NONE, {}
        return super().matches(scope)
