"""Building the Click payment link (PDF Part 1 §2 "Setting up payment in the MiniApp").

    https://my.click.uz/services/pay/?service_id={service_id}&merchant_id={merchant_id}
        &amount={amount}&transaction_param={transaction_param}&return_url={return_url}

- `transaction_param` is our order id. Click sends it back as `merchant_trans_id`
  in its Prepare and Complete requests, which is how a callback finds its order.
- `return_url` is where Click sends the customer after paying: a link to Click's
  own WebView, which opens our page inside the Click app:

    https://my.click.uz/app/webView?auth=true&hide_cross=false&show_header=true&url=<our page>

  `url` must be URL-encoded and placed LAST, because Click appends to it (PDF table:
  "Put it last so that transaction_id can be appended to it"; its example page ends with
  "?transaction_id="). So our page should END with an empty parameter, e.g.
  "https://<host>/plans?order_id={order_id}&transaction_id=": whatever Click appends
  lands there, and `order_id` (filled in by us) stays intact. The whole
  WebView link is URL-encoded again as the value of `return_url`, so our page ends up
  encoded twice inside the payment link. The PDF's example shows exactly that ("%253A").

No request is sent to Click here. The link is only a URL, and nothing is charged
until the customer confirms on Click's page.
"""

from urllib.parse import quote

CLICK_PAY_URL = "https://my.click.uz/services/pay/"
CLICK_WEBVIEW_URL = "https://my.click.uz/app/webView"

# WebView options (PDF Part 1 §2 table): open with the Click user signed in, show the
# top bar (without it the WebView has none), show the close button.
WEBVIEW_OPTIONS = (("auth", "true"), ("hide_cross", "false"), ("show_header", "true"))

ORDER_ID_PLACEHOLDER = "{order_id}"


def _encode(value: str) -> str:
    """Percent-encode everything that is not a letter, digit or one of "-._~"."""
    return quote(value, safe="")


def page_url_for_order(return_url_template: str, order_id: str) -> str:
    """Our page, with `{order_id}` replaced by the (encoded) order id."""
    return return_url_template.replace(ORDER_ID_PLACEHOLDER, _encode(order_id))


def is_open_ended(return_url_template: str) -> bool:
    """True when the template ends with an empty parameter ("...&transaction_id="), so a
    value Click appends cannot change `order_id`."""
    return return_url_template.endswith("=") and not return_url_template.endswith(ORDER_ID_PLACEHOLDER + "=")


def webview_return_url(page_url: str) -> str:
    """Click's WebView link that opens `page_url` in the Click app. `url` comes last."""
    options = "&".join(f"{key}={value}" for key, value in WEBVIEW_OPTIONS)
    return f"{CLICK_WEBVIEW_URL}?{options}&url={_encode(page_url)}"


def build_payment_link(*, service_id: str, merchant_id: str, amount: str, order_id: str,
                       return_url_template: str) -> str:
    """The full Click payment link for one order."""
    return_url = webview_return_url(page_url_for_order(return_url_template, order_id))
    params = (
        ("service_id", service_id),
        ("merchant_id", merchant_id),
        ("amount", amount),
        ("transaction_param", order_id),
        ("return_url", return_url),
    )
    query = "&".join(f"{key}={_encode(str(value))}" for key, value in params)
    return f"{CLICK_PAY_URL}?{query}"
