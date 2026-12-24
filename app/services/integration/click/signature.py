"""Click Shop API request signature (step 2a).

Our Prepare and Complete URLs are public, so anybody could post "order X is
paid". Click therefore signs every request: it joins some of the request fields
and the Secret Key (which only Click and we know) into one string and sends the
md5 of it as `sign_string`. We rebuild the same string with our copy of the key.
The same md5 means the request comes from Click and was not changed on the way.

Source: Click "SHOP API - Requests":

    Prepare  (action=0): md5(click_trans_id + service_id + SECRET_KEY + merchant_trans_id
                             + amount + action + sign_time)
    Complete (action=1): md5(click_trans_id + service_id + SECRET_KEY + merchant_trans_id
                             + merchant_prepare_id + amount + action + sign_time)

Every field is used exactly as received (the raw text): "139024" and "139024.0"
give different md5 values, so nothing is reformatted before signing.
"""

import hashlib
import hmac
from typing import Optional

ACTION_PREPARE = "0"
ACTION_COMPLETE = "1"


def sign_string(*, click_trans_id: str, service_id: str, secret_key: str, merchant_trans_id: str,
                amount: str, action: str, sign_time: str, merchant_prepare_id: Optional[str] = None) -> str:
    """The lowercase hex md5 Click expects for these fields.

    `merchant_prepare_id` is part of the string for Complete only: pass it for
    action "1" and leave it out for action "0".
    """
    parts = [click_trans_id, service_id, secret_key, merchant_trans_id]
    if action == ACTION_COMPLETE:
        parts.append(merchant_prepare_id or "")
    parts += [amount, action, sign_time]
    # md5 is Click's choice, not ours: it is used here only to compare with what
    # Click computed, never to protect stored data.
    return hashlib.md5("".join(parts).encode("utf-8")).hexdigest()  # noqa: S324  # NOSONAR


def is_valid_signature(received: str, expected: str) -> bool:
    """Constant-time comparison, case-insensitive (md5 hex may come in upper case).

    `hmac.compare_digest` takes the same time whatever the input, so the response
    time cannot reveal how many leading characters of a forged signature matched.
    """
    if not received or not expected:
        return False
    return hmac.compare_digest(received.strip().lower().encode("ascii", "ignore"),
                               expected.lower().encode("ascii", "ignore"))
