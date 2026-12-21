"""URLs around the single LinkAja `urlParams[0].url`.

LinkAja uses that one URL twice: it POSTs the Inform Payment notify to it
(server to server), and after the payment the LinkAja app opens it to send the
customer back (a GET). We therefore send LINKAJA_NOTIFY_URL with the order id
appended, and the GET on our callback route redirects to the frontend page in
LINKAJA_FRONTEND_RETURN_URL. The notify itself never trusts the query string:
the order comes from the signed body.
"""

import re
import uuid
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ORDER_ID_PARAM = "order_id"
# Multi-tenant mode only: same name as the payment metadata key (app.tenancy.TENANT_METADATA_KEY).
TENANT_GUID_PARAM = "tenant_guid"
ORDER_ID_PLACEHOLDER = "{order_id}"
ICCID_PLACEHOLDER = "{iccid}"
# ICCIDs are 19-20 digits; some carry a trailing hex filler. Anything else is
# treated as "no iccid" so nothing unexpected is put into the redirect.
_ICCID_PATTERN = re.compile(r"^[0-9A-Fa-f]{10,32}$")


def notify_url_for_order(notify_url: str, order_id: str) -> str:
    """`notify_url` with `order_id=<order_id>` added to its query string.

    Any query string already in `notify_url` is kept; an existing `order_id`
    is replaced.
    """
    if not notify_url:
        return notify_url
    parts = urlsplit(notify_url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != ORDER_ID_PARAM]
    query.append((ORDER_ID_PARAM, str(order_id)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def with_tenant_guid(url: str, tenant_guid: str) -> str:
    """Multi-tenant mode: `url` with `tenant_guid=<guid>` added to its query
    string (an existing one is replaced). LinkAja calls this URL back as given
    (notify POST and the customer's return GET), so the shared backend can find
    the tenant before verifying the notify with that tenant's key."""
    if not url or not tenant_guid:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != TENANT_GUID_PARAM]
    query.append((TENANT_GUID_PARAM, str(tenant_guid)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def tenant_guid_from_query(query_string: Optional[str]) -> Optional[str]:
    """The `tenant_guid` added by with_tenant_guid, or None. Untrusted: only
    selects which tenant's key must verify the notify."""
    for key, value in parse_qsl(query_string or "", keep_blank_values=True):
        if key == TENANT_GUID_PARAM and value.strip():
            return value.strip()
    return None


def valid_order_id(raw: Optional[str]) -> Optional[str]:
    """The canonical UUID string for `raw`, or None if it is not a UUID."""
    if not raw:
        return None
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


def frontend_return_url(template: str, order_id: Optional[str]) -> Optional[str]:
    """Where the GET return redirects to, or None if no usable page is configured.

    `template` is LINKAJA_FRONTEND_RETURN_URL, e.g.
    "https://<frontend>/plans?order_id={order_id}". With a valid order id the
    placeholder is replaced; without one, every query parameter holding the
    placeholder is dropped (and a placeholder in the path removed), so the
    customer still lands on the page. Only http(s) URLs are accepted: the
    target always comes from configuration, never from the request.
    """
    template = (template or "").strip()
    parts = urlsplit(template)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    order_id = valid_order_id(order_id)
    if order_id:
        return template.replace(ORDER_ID_PLACEHOLDER, order_id)

    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if ORDER_ID_PLACEHOLDER not in v]
    return urlunsplit(parts._replace(path=parts.path.replace(ORDER_ID_PLACEHOLDER, ""),
                                     query=urlencode(query)))


def valid_iccid(raw: Optional[str]) -> Optional[str]:
    """`raw` stripped if it looks like an ICCID, otherwise None."""
    if not raw or not isinstance(raw, str):
        return None
    iccid = raw.strip()
    return iccid if _ICCID_PATTERN.match(iccid) else None


def frontend_top_up_return_url(template: str, iccid: Optional[str],
                               order_id: Optional[str] = None) -> Optional[str]:
    """Where the GET return sends the customer of a top-up order, or None if no
    usable page is configured.

    `template` is LINKAJA_FRONTEND_TOPUP_RETURN_URL, e.g.
    "https://<frontend>/esim/{iccid}?order_id={order_id}".

    - `{iccid}`: with a valid iccid it is replaced (the eSIM detail page).
      Without one the "/{iccid}" path segment is removed, so the customer lands
      on the eSIM list ("/esim").
    - `{order_id}` (optional): replaced with the order id when it is a valid
      UUID, so the frontend knows the customer just paid for this top-up.

    A query parameter whose placeholder has no valid value is dropped. Both
    values come from the stored order / validated id, never from free text in
    the request; only http(s) URLs are accepted.
    """
    template = (template or "").strip()
    parts = urlsplit(template)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    values = {ICCID_PLACEHOLDER: valid_iccid(iccid), ORDER_ID_PLACEHOLDER: valid_order_id(order_id)}
    path = _fill_path(parts.path, values)
    query = _fill_query(parts.query, values)
    return urlunsplit(parts._replace(path=path or "/", query=urlencode(query)))


def _fill_path(path: str, values: dict) -> str:
    """Replace each placeholder in `path`; drop it (and its "/") when it has no value."""
    for placeholder, value in values.items():
        if value:
            path = path.replace(placeholder, value)
        else:
            path = path.replace("/" + placeholder, "").replace(placeholder, "")
    return path


def _fill_query(query_string: str, values: dict) -> list:
    """Query pairs with placeholders replaced; a pair whose placeholder has no value is dropped."""
    filled = [v for v in values.items() if v[1]]
    missing = [p for p, v in values.items() if not v]
    query = []
    for key, raw in parse_qsl(query_string, keep_blank_values=True):
        if any(placeholder in raw for placeholder in missing):
            continue
        for placeholder, value in filled:
            raw = raw.replace(placeholder, value)
        query.append((key, raw))
    return query
