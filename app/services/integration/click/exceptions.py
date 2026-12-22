"""Exception vocabulary for the Click integration.

Each failure has its own translatable error name (`ErrorMessages`), so the API
layer never inspects exception messages. No exception here ever carries the
Secret Key or any other credential in `details`.

Step 1 (starting a payment) only needs the two below. The Prepare / Complete
callbacks (step 2) add their own, mapped to Click's error codes (-1 ... -9).
"""

from app.config.constants import ErrorMessages
from app.exceptions import CustomException


class ClickException(CustomException):
    """Base class for every Click failure, so callers and tests can catch the whole family."""


class ClickDisabledException(ClickException):
    """`payment_type="Click"` arrived on a deployment with CLICK_ENABLED off.

    A client-visible 400: the request is well-formed, this deployment simply
    does not offer Click.
    """

    def __init__(self, details: str = "Click payments are not enabled on this deployment"):
        super().__init__(code=400, name=ErrorMessages.CLICK_DISABLED, details=details)


class ClickConfigurationException(ClickException):
    """CLICK_ENABLED is on but a required value is missing or invalid (credentials, exchange rate).

    A 503: the deployment means to offer Click but is not set up correctly. That is an
    operator problem, not a client problem. It is raised per request, so a misconfigured
    Click never blocks startup and never affects the other payment types.
    """

    def __init__(self, details: str):
        super().__init__(code=503, name=ErrorMessages.CLICK_CONFIGURATION_INVALID, details=details)
