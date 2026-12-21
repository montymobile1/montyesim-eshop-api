import os
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN, ROUND_UP

import stripe
from dateutil import parser as dateutil_parser
from loguru import logger
from stripe import PaymentIntent, Charge

from app.config.config import STRIPE_SECRET_KEY
from app.config.constants import ErrorMessages
from app.config.db import ConfigKeysEnum
from app.config.helper import EnvDefault, get_config, get_env_or_tenant_setting, get_secret
from app.exceptions import CustomException
from app.models.user import UserOrderModel
from app.schemas.bundle import PaymentDetailsDTO
from app.tenancy import is_env_mode, tenant_payment_metadata

# Defaults that used to be os.getenv(...) in the signatures below (read at import): see EnvDefault.
_DEFAULT_CURRENCY_ARG = EnvDefault("DEFAULT_CURRENCY")

if is_env_mode():
    stripe.api_key = STRIPE_SECRET_KEY
else:
    # Multi-tenant mode: no global key. Every Stripe call passes the current tenant's key
    # (stripe_request_options), so a call that forgets it fails with stripe.error.AuthenticationError
    # instead of charging or refunding on another client's Stripe account.
    stripe.api_key = None


def stripe_request_options() -> dict:
    """Extra keyword arguments for every Stripe call.

    Single-tenant mode: none, the call uses the global key exactly as before (same request).
    Multi-tenant mode: the current tenant's STRIPE_SECRET_KEY as a per-request api_key (thread-safe, the
    global key is never changed). MissingSecretError when the tenant has none: never another tenant's key.
    """
    if is_env_mode():
        return {}
    return {"api_key": get_secret("STRIPE_SECRET_KEY")}


def with_tenant_metadata(metadata: dict) -> dict:
    """Metadata of a PaymentIntent / Checkout Session.

    Single-tenant mode: `metadata` itself, so Stripe receives exactly what it received before.
    Multi-tenant mode: a copy with the tenant GUID (tenant_payment_metadata), read back by the webhook to
    find the tenant and its signing secret.
    """
    if is_env_mode():
        return metadata
    return {**(metadata or {}), **tenant_payment_metadata()}


def is_stripe_automatic_tax_enabled() -> bool:
    """STRIPE_AUTOMATIC_TAX: the environment in single-tenant mode (as before), the tenant's setting otherwise."""
    return get_env_or_tenant_setting("STRIPE_AUTOMATIC_TAX", "false").lower() in ("true", "1", "yes")


def create_payment_intent(user_bundle_order: UserOrderModel, user_email: str,
                          metadata: dict, rate: float, currency: str = _DEFAULT_CURRENCY_ARG,
                          ip_address: str = None) -> tuple[
    PaymentIntent, stripe.tax.Calculation | None]:
    currency = _DEFAULT_CURRENCY_ARG.resolve(currency)
    tax = None
    try:
        customers = stripe.Customer.list(email=user_email, **stripe_request_options())
        if not customers:
            customer = stripe.Customer.create(email=user_email, **stripe_request_options())
        else:
            customer = customers.get("data")[0]
        order_amount = user_bundle_order.modified_amount if user_bundle_order.modified_amount else user_bundle_order.amount
        # Use Decimal to avoid float precision issues: order_amount is in cents
        rate_dec = Decimal(str(rate))
        order_amount_cents = Decimal(str(order_amount))
        # compute target currency smallest unit (cents) and round to whole cents
        order_amount = int((order_amount_cents * rate_dec).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        if is_stripe_automatic_tax_enabled():
            logger.info(f"Automatic tax calculation enabled, calculating tax for amount {order_amount}")
            tax = calculate_tax(currency=currency, amount=order_amount,
                                tax_code=get_config(ConfigKeysEnum.STRIPE_TAX_CODE, "txcd_10103101"),
                                tax_behavior=get_config(ConfigKeysEnum.STRIPE_TAX_BEHAVIOR, "exclusive"),
                                request_ip=ip_address,
                                reference=f"bundle:{user_bundle_order.bundle_id}")
            if tax:
                tax_excl = getattr(tax, "tax_amount_exclusive", 0)
                tax_incl = getattr(tax, "tax_amount_inclusive", 0)
                logger.info(f"Tax calculation result: exclusive={tax_excl}, inclusive={tax_incl}")
                order_amount = tax.amount_total
                metadata = {str(k): str(v) for k, v in {**metadata, "tax_calculation": tax.id}.items() if
                            v is not None}

                logger.info(
                    f"applying tax calculation: {tax.id} for order {user_bundle_order.id} with amount {order_amount}")
        payment_intent = stripe.PaymentIntent.create(
            amount=int(order_amount),
            currency=currency,
            payment_method_types=["card"],
            description=f"Bundle order ({user_bundle_order.order_type}) for bundle {user_bundle_order.bundle_id}",
            metadata=with_tenant_metadata(metadata),
            customer=customer.id,
            **stripe_request_options()
        )
        return payment_intent, tax

    except stripe.error.StripeError as e:
        raise CustomException(code=400, name=ErrorMessages.PAYMENT_INTENT_EXCEPTION,
                              details=f"Error while creating payment intent {str(e)}")


def calculate_tax(currency: str, amount: float, reference: str, tax_code: str,
                  tax_behavior: str, request_ip: str = None) -> stripe.tax.Calculation | None:
    try:
        logger.info(f"calculating tax for request ip {request_ip} and tax code {tax_code}")
        calc = stripe.tax.Calculation.create(
            currency=currency,
            line_items=[{
                "amount": int(amount),  # smallest currency unit
                "reference": reference,
                "tax_code": tax_code,
                "tax_behavior": tax_behavior,  # "exclusive" => tax added on top
            }],
            customer_details={
                # "address": customer_address,
                # "address_source": "billing",  # or "billing" depending on your flow
                "ip_address": request_ip,
            },
            **stripe_request_options()
        )
        return calc
    except stripe.error.StripeError as e:
        logger.error(f"Error calculating tax: {str(e)}")
        return None


def create_wallet_top_up_intent(user_email: str, amount: float, currency: str, metadata: dict,
                                ip_address: str = None) -> tuple[PaymentIntent, stripe.tax.Calculation | None]:
    try:
        tax = None
        logger.info("Creating payment intent for wallet top-up")
        customers = stripe.Customer.list(email=user_email, **stripe_request_options())
        if not customers:
            customer = stripe.Customer.create(email=user_email, **stripe_request_options())
        else:
            customer = customers.get("data")[0]
        if is_stripe_automatic_tax_enabled():
            logger.info(f"Automatic tax calculation enabled, calculating tax for amount {amount}")
            tax = calculate_tax(currency=currency, amount=amount,
                                tax_code=get_config(ConfigKeysEnum.STRIPE_TAX_CODE, "txcd_10103101"),
                                tax_behavior="inclusive", request_ip=ip_address,
                                reference=f"wallet_topup:{user_email}")
            if tax:
                tax_excl = getattr(tax, "tax_amount_exclusive", 0)
                tax_incl = getattr(tax, "tax_amount_inclusive", 0)
                logger.info(f"Tax calculation result: exclusive={tax_excl}, inclusive={tax_incl}")
                amount = tax.amount_total
                metadata = {str(k): str(v) for k, v in {**metadata, "tax_calculation": tax.id}.items() if
                            v is not None}

                logger.info(f"applying tax calculation: {tax.id} for wallet top up {user_email} with amount {amount}")

        payment_intent = stripe.PaymentIntent.create(
            amount=amount,
            currency=currency,
            payment_method_types=["card"],
            description=f"Top-up for user {user_email} for amount {amount / 100:.2f} {currency}",
            metadata=with_tenant_metadata(metadata),
            customer=customer.id,
            **stripe_request_options()
        )
        return payment_intent, tax

    except stripe.error.StripeError as e:
        raise CustomException(code=400, name=ErrorMessages.PAYMENT_INTENT_EXCEPTION,
                              details=f"Error while creating payment intent {str(e)}")


def create_payment_ephemeral(customer_id: str):
    try:
        ephemeral = stripe.EphemeralKey.create(
            customer=customer_id,
            stripe_version='2024-09-30.acacia',
            **stripe_request_options()
        )
        logger.info("Ephemeral created: %s", ephemeral)
        return ephemeral
    except stripe.error.StripeError as e:
        raise CustomException(code=400, name=ErrorMessages.PAYMENT_INTENT_EXCEPTION,
                              details=f"Error while creating ephemeral key: {str(e)}")


def stripe_get_payment_details(intent_code) -> PaymentDetailsDTO | None:
    if not intent_code:
        return None
    payment: PaymentIntent = stripe.PaymentIntent.retrieve(intent_code, **stripe_request_options())
    if not payment.latest_charge:
        return None
    charge_id = payment.latest_charge
    charge: Charge = stripe.Charge.retrieve(charge_id, **stripe_request_options())
    address_details = charge.billing_details.address
    if address_details:
        address = (address_details.get("country") or "N/A") + "," + (address_details.get("postal_code") or "N/A")
    else:
        address = "N/A"
    card_number = charge.payment_method_details.card.get("last4")
    card_type = charge.payment_method_details.get("type")
    card_brand = charge.payment_method_details.card.get("brand").title()
    card_display = f"{card_brand} ****{card_number}"
    return PaymentDetailsDTO.model_validate({
        "id": payment.id,
        "description": "",
        "payment_method": card_type,
        "card_number": card_number,
        "receipt_email": charge.receipt_email,
        "address": address,
        "card_display": card_display,
        "display_brand": card_brand,
        "country": charge.payment_method_details.card.get("country"),
    })


def parse_iso_datetime(datetime_str: str):
    """Parse ISO8601 datetime strings robustly.

    Returns a datetime.datetime on success or None on failure.
    Handles fractional seconds and timezone offsets via dateutil.isoparse with a
    fallback to datetime.fromisoformat.
    """
    if not datetime_str:
        return None
    try:
        return dateutil_parser.isoparse(datetime_str)
    except Exception:
        try:
            return datetime.fromisoformat(datetime_str)
        except Exception:
            return None


def truncate_two_decimals_decimal(value: float) -> Decimal:
    d = Decimal(str(value))
    return d.quantize(Decimal('0.00'), rounding=ROUND_DOWN)


def truncate_two_decimals_decimal_rounded(value: float) -> float:
    d = Decimal(str(value))
    return float(d.quantize(Decimal('0.00'), rounding=ROUND_UP))


def create_hosted_checkout_session(user_email: str, amount: int, currency: str, product_name: str,
                                   metadata: dict, success_url: str, cancel_url: str,
                                   expires_at: int, idempotency_key: str,
                                   description: str = None) -> stripe.checkout.Session:
    """Open a Stripe-hosted payment page and return the Session.

    This is the only Stripe surface added for the MCP adapter, and it exists because the
    codebase had none to reuse: ``create_payment_intent`` above builds a PaymentIntent for
    the native SDK payment sheet, which yields a ``client_secret``. A chat client cannot
    use a client secret -- it needs a URL -- so a hosted Checkout Session is created here
    instead. Nothing in the legacy flow calls this function.

    ``payment_intent_data.metadata`` carries the same keys ``__handle_card_payment``
    writes, so the ``payment_intent.succeeded`` event this Session eventually emits is
    fulfilled by the **existing** ``CallbackService.handle_payment_webhook`` through the
    path it already uses. No second webhook, no second provisioning flow.

    ``idempotency_key`` is passed to Stripe so a repeated call for the same order returns
    the Session Stripe already created rather than opening a second payment page.
    """
    try:
        # Multi-tenant mode: the tenant GUID goes on the Session and on its PaymentIntent (the webhook reads it
        # from the PaymentIntent). Single-tenant mode: `metadata` unchanged.
        session_metadata = with_tenant_metadata(metadata)
        session = stripe.checkout.Session.create(
            mode="payment",
            customer_email=user_email,
            line_items=[{
                "price_data": {
                    "currency": currency,
                    "unit_amount": int(amount),
                    "product_data": {"name": product_name},
                },
                "quantity": 1,
            }],
            payment_intent_data={
                "metadata": session_metadata,
                "description": description or product_name,
            },
            metadata=session_metadata,
            success_url=success_url,
            cancel_url=cancel_url,
            expires_at=int(expires_at),
            idempotency_key=idempotency_key,
            **stripe_request_options()
        )
        logger.info(f"created hosted checkout session for order {metadata.get('order_id')}")
        return session
    except stripe.error.StripeError as e:
        # The provider's own message is logged, never returned: it can name internal
        # objects and account state. The caller answers with a stable, safe code.
        logger.error(f"Error while creating hosted checkout session: {str(e)}")
        raise CustomException(code=503, name=ErrorMessages.PAYMENT_INTENT_EXCEPTION,
                              details="The payment provider could not open a checkout page") from e
