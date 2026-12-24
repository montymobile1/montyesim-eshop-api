"""Click Shop API answer codes (step 2c).

Click does not look at the HTTP status of our reply: every reply is HTTP 200
with a JSON body, and Click reads its `error` field. These are the codes we may
send, with the exact `error_note` texts from Click's "SHOP API - Errors" page.

Rule from the same page: once Click has withdrawn the money (Complete), our
reply may only be 0 (success), -4 (already paid) or -9 (cancelled). A Complete
answered with another error is retried by Click and may end in a manual
investigation, so the callback service keeps that rule.

`ClickShopError` is internal to the callback flow: it is turned into Click's
JSON reply by the callback service and never reaches the API error handler.
"""

from enum import IntEnum


class ClickShopCode(IntEnum):
    SUCCESS = 0
    SIGN_CHECK_FAILED = -1
    INCORRECT_AMOUNT = -2
    ACTION_NOT_FOUND = -3
    ALREADY_PAID = -4
    USER_DOES_NOT_EXIST = -5          # Click's wording; for us: no such order
    TRANSACTION_DOES_NOT_EXIST = -6   # Complete with no matching Prepare
    FAILED_TO_UPDATE_USER = -7        # we could not save the change
    ERROR_IN_REQUEST_FROM_CLICK = -8  # missing or malformed fields
    TRANSACTION_CANCELLED = -9


ERROR_NOTES = {
    ClickShopCode.SUCCESS: "Success",
    ClickShopCode.SIGN_CHECK_FAILED: "SIGN CHECK FAILED!",
    ClickShopCode.INCORRECT_AMOUNT: "Incorrect parameter amount",
    ClickShopCode.ACTION_NOT_FOUND: "Action not found",
    ClickShopCode.ALREADY_PAID: "Already paid",
    ClickShopCode.USER_DOES_NOT_EXIST: "User does not exist",
    ClickShopCode.TRANSACTION_DOES_NOT_EXIST: "Transaction does not exist",
    ClickShopCode.FAILED_TO_UPDATE_USER: "Failed to update user",
    ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK: "Error in request from click",
    ClickShopCode.TRANSACTION_CANCELLED: "Transaction cancelled",
}


class ClickShopError(Exception):
    """A Prepare / Complete request we answer with a negative Click code.

    `reason` is for our logs only and is never sent to Click.
    """

    def __init__(self, code: ClickShopCode, reason: str):
        self.code = ClickShopCode(code)
        self.reason = reason
        super().__init__(f"{int(self.code)} {ERROR_NOTES[self.code]}: {reason}")

    @property
    def note(self) -> str:
        return ERROR_NOTES[self.code]
