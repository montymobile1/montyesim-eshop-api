"""Tests for the Click payment integration, step 1: starting a payment.

Covered: the payment-type value, the fail-closed enable flag, configuration
validation, the USD -> UZS conversion (env rate, database fallback, fail closed),
the stored quote, the payment link (encoding as in the Click Mini-App PDF), and
the `assign` / `assign_top_up` dispatch.

No test performs a network or database call.
"""

import json
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config.constants import ErrorMessages, PaymentStatusEnum
from app.config.db import OrderStatusEnum, PaymentTypeEnum, UserOrderType
from app.exceptions import BadRequestException, CustomException
from app.models.user import UserOrderModel
from app.schemas.bundle import AssignRequest, AssignTopUpRequest
from app.schemas.home import BundleDTO
from app.services.integration.click import (
    CLICK_PAY_URL,
    CLICK_WEBVIEW_URL,
    ORDER_DATA_KEY,
    TOP_UP_DATA_KEY,
    ClickConfig,
    ClickConfigurationException,
    ClickDisabledException,
    ClickException,
    ClickOrderData,
    ClickService,
    build_payment_link,
    embed_order_data,
    embed_top_up_iccid,
    is_click_enabled,
    read_order_data,
    read_top_up_iccid,
    resolve_usd_to_uzs_rate,
    to_click_amount,
)
from tests.mocks import get_bundle_mock, get_user_model_mock

CLICK_ENV = ("CLICK_ENABLED", "CLICK_SERVICE_ID", "CLICK_MERCHANT_ID", "CLICK_SECRET_KEY",
             "CLICK_USD_TO_UZS_RATE", "CLICK_RETURN_URL")
RETURN_URL = "https://shop.example/plans?order_id={order_id}"
SECRET = "test-secret-not-real"


@pytest.fixture(autouse=True)
def _no_click_env(monkeypatch):
    """Every test starts from an environment with no Click values."""
    for name in CLICK_ENV:
        monkeypatch.delenv(name, raising=False)


def _full_config(**overrides) -> ClickConfig:
    values = dict(enabled=True, service_id="12345", merchant_id="678", secret_key=SECRET,
                  usd_to_uzs_rate="12650", return_url=RETURN_URL)
    values.update(overrides)
    return ClickConfig(**values)


# ---------------------------------------------------------------------------
# 1. Payment-type value
# ---------------------------------------------------------------------------

def test_click_wire_value_is_exactly_click():
    assert PaymentTypeEnum.CLICK == "Click"


def test_click_is_appended_after_the_existing_payment_types():
    assert [p.value for p in PaymentTypeEnum] == ["Card", "Wallet", "DCB", "LinkAja", "Click"]


def test_assign_request_accepts_click():
    request = AssignRequest.model_validate({
        "bundle_code": "B123", "related_search": None,
        "promo_code": None, "affiliate_code": None, "payment_type": "Click",
    })
    assert request.payment_type == PaymentTypeEnum.CLICK


# ---------------------------------------------------------------------------
# 2. Enable flag and configuration
# ---------------------------------------------------------------------------

def test_click_is_disabled_when_the_flag_is_absent():
    assert is_click_enabled() is False
    assert ClickConfig.from_env().enabled is False


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "", "maybe"])
def test_click_is_disabled_for_non_truthy_values(monkeypatch, value):
    monkeypatch.setenv("CLICK_ENABLED", value)
    assert is_click_enabled() is False


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "on", " true "])
def test_click_is_enabled_for_truthy_values(monkeypatch, value):
    monkeypatch.setenv("CLICK_ENABLED", value)
    assert is_click_enabled() is True


def test_config_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("CLICK_ENABLED", "true")
    monkeypatch.setenv("CLICK_SERVICE_ID", " 12345 ")
    monkeypatch.setenv("CLICK_MERCHANT_ID", "678")
    monkeypatch.setenv("CLICK_SECRET_KEY", SECRET)
    monkeypatch.setenv("CLICK_USD_TO_UZS_RATE", "12650")
    monkeypatch.setenv("CLICK_RETURN_URL", RETURN_URL)

    assert ClickConfig.from_env() == _full_config()


def test_config_construction_never_raises_without_any_env():
    config = ClickConfig.from_env()
    assert config.service_id == config.secret_key == config.return_url == ""


def test_config_repr_never_shows_the_secret_key():
    assert SECRET not in repr(_full_config())
    assert "***" in repr(_full_config())


def test_missing_payment_settings_are_reported_by_name_only():
    with pytest.raises(ClickConfigurationException) as exc:
        ClickConfig(enabled=True).validate_for_payment()

    assert exc.value.code == 503
    assert exc.value.name == ErrorMessages.CLICK_CONFIGURATION_INVALID
    for name in ("CLICK_SERVICE_ID", "CLICK_MERCHANT_ID", "CLICK_SECRET_KEY", "CLICK_RETURN_URL"):
        assert name in exc.value.details
    assert "CLICK_USD_TO_UZS_RATE" not in exc.value.details  # it has a database fallback


def test_configuration_error_never_contains_the_secret_key():
    with pytest.raises(ClickConfigurationException) as exc:
        _full_config(return_url="").validate_for_payment()
    assert SECRET not in exc.value.details


@pytest.mark.parametrize("field", ["service_id", "merchant_id"])
def test_non_numeric_ids_are_a_configuration_error(field):
    with pytest.raises(ClickConfigurationException):
        _full_config(**{field: "abc"}).validate_for_payment()


def test_full_configuration_passes():
    _full_config().validate_for_payment()


# ---------------------------------------------------------------------------
# 3. Service gates
# ---------------------------------------------------------------------------

def test_disabled_service_raises_a_clean_400():
    with pytest.raises(ClickDisabledException) as exc:
        ClickService(config=ClickConfig(enabled=False)).ensure_payments_available()
    assert exc.value.code == 400
    assert exc.value.name == ErrorMessages.CLICK_DISABLED


def test_disabled_takes_precedence_over_missing_configuration():
    with pytest.raises(ClickDisabledException):
        ClickService(config=ClickConfig(enabled=False, service_id="")).ensure_payments_available()


def test_every_click_error_is_a_translatable_custom_exception():
    for exc in (ClickDisabledException(), ClickConfigurationException(details="x")):
        assert isinstance(exc, ClickException)
        assert isinstance(exc, CustomException)
        assert exc.name in (ErrorMessages.CLICK_DISABLED, ErrorMessages.CLICK_CONFIGURATION_INVALID)


def test_both_click_error_names_are_translated():
    for locale in ("locales/en.json", "locales/ar.json"):
        with open(locale, encoding="utf-8") as handle:
            messages = json.load(handle)
        assert messages[ErrorMessages.CLICK_DISABLED]
        assert messages[ErrorMessages.CLICK_CONFIGURATION_INVALID]


# ---------------------------------------------------------------------------
# 4. USD -> UZS conversion
# ---------------------------------------------------------------------------

def _no_db():
    raise AssertionError("the database must not be read when CLICK_USD_TO_UZS_RATE is set")


def test_the_configured_rate_wins_and_the_database_is_not_read():
    assert resolve_usd_to_uzs_rate("12650", _no_db) == (Decimal("12650"), "env")


@pytest.mark.parametrize("raw", ["abc", "0", "-5", "NaN", "Infinity"])
def test_an_invalid_configured_rate_fails_closed_without_falling_back(raw):
    with pytest.raises(ClickConfigurationException):
        resolve_usd_to_uzs_rate(raw, _no_db)


def test_without_a_configured_rate_the_database_rate_is_used():
    assert resolve_usd_to_uzs_rate("", lambda: 12700.5) == (Decimal("12700.5"), "db")


@pytest.mark.parametrize("db_value", [None, 0, -1])
def test_no_usable_rate_anywhere_fails_closed(db_value):
    with pytest.raises(ClickConfigurationException) as exc:
        resolve_usd_to_uzs_rate("", lambda: db_value)
    assert "CLICK_USD_TO_UZS_RATE" in exc.value.details


def test_a_database_failure_fails_closed():
    def broken():
        raise RuntimeError("connection refused")

    with pytest.raises(ClickConfigurationException):
        resolve_usd_to_uzs_rate("", broken)


def test_amount_is_rounded_half_up_to_whole_soums():
    # 10.99 USD x 12650 = 139023.5 -> 139024
    assert to_click_amount(1099, "USD", Decimal("12650")) == "139024"
    assert to_click_amount(1000, "usd", Decimal("12650.4")) == "126504"


def test_only_usd_orders_can_be_converted():
    with pytest.raises(ClickConfigurationException):
        to_click_amount(1099, "EUR", Decimal("12650"))


def test_a_non_positive_amount_is_refused():
    with pytest.raises(ClickConfigurationException):
        to_click_amount(0, "USD", Decimal("12650"))


def test_quote_records_the_amount_rate_and_source():
    quote = ClickService(config=_full_config(usd_to_uzs_rate=""), rate_lookup=lambda: 12650.0) \
        .quote_amount(1099, "USD")

    assert quote.amount == "139024"
    assert quote.currency == "UZS"
    assert Decimal(quote.usd_to_uzs_rate) == Decimal("12650")
    assert quote.rate_source == "db"
    assert quote.order_amount_minor_units == 1099
    assert quote.quoted_at


def test_quote_refuses_when_disabled():
    with pytest.raises(ClickDisabledException):
        ClickService(config=ClickConfig(enabled=False), rate_lookup=_no_db).quote_amount(1099, "USD")


# ---------------------------------------------------------------------------
# 5. Payment link (PDF Part 1 §2 "Setting up payment in the MiniApp")
# ---------------------------------------------------------------------------

def _link(order_id="order-1", amount="139024", template=RETURN_URL):
    return build_payment_link(service_id="12345", merchant_id="678", amount=amount, order_id=order_id,
                              return_url_template=template)


def test_link_points_at_the_click_payment_page_with_every_parameter():
    link = _link()
    assert link.startswith(CLICK_PAY_URL + "?")
    params = parse_qs(urlsplit(link).query)
    assert params["service_id"] == ["12345"]
    assert params["merchant_id"] == ["678"]
    assert params["amount"] == ["139024"]
    assert params["transaction_param"] == ["order-1"]
    assert list(params) == ["service_id", "merchant_id", "amount", "transaction_param", "return_url"]


def test_return_url_opens_our_page_in_the_click_webview_with_url_last():
    return_url = parse_qs(urlsplit(_link()).query)["return_url"][0]

    assert return_url.startswith(CLICK_WEBVIEW_URL + "?")
    webview = urlsplit(return_url)
    options = parse_qs(webview.query)
    assert options["auth"] == ["true"]
    assert options["hide_cross"] == ["false"]
    assert options["show_header"] == ["true"]
    assert webview.query.split("&")[-1].startswith("url=")  # Click appends to it
    assert options["url"] == ["https://shop.example/plans?order_id=order-1"]


def test_our_page_is_encoded_twice_inside_the_link_as_in_the_pdf_example():
    # PDF: ...return_url=https%3A%2F%2Fmy.click.uz%2Fapp%2FwebView%3Fauth%3Dtrue...%26url%3Dhttps%253A%252F%252F...
    link = _link()
    assert "return_url=https%3A%2F%2Fmy.click.uz%2Fapp%2FwebView%3Fauth%3Dtrue%26hide_cross%3Dfalse" \
           "%26show_header%3Dtrue%26url%3Dhttps%253A%252F%252Fshop.example%252Fplans%253Forder_id%253D" in link


def test_the_pdf_example_return_url_is_reproduced_exactly():
    link = build_payment_link(service_id="1", merchant_id="2", amount="1000", order_id="o",
                              return_url_template="https://click.test.uz/?transaction_id=")
    expected = ("return_url=https%3A%2F%2Fmy.click.uz%2Fapp%2FwebView%3Fauth%3Dtrue%26hide_cross%3Dfalse"
                "%26show_header%3Dtrue%26url%3Dhttps%253A%252F%252Fclick.test.uz%252F%253Ftransaction_id%253D")
    assert link.endswith(expected)


def test_an_order_id_with_special_characters_cannot_break_the_link():
    link = _link(order_id="a&b=c d")
    params = parse_qs(urlsplit(link).query)
    assert params["transaction_param"] == ["a&b=c d"]
    assert len(params) == 5


def test_service_link_carries_exactly_the_quoted_amount():
    service = ClickService(config=_full_config(), rate_lookup=_no_db)
    quote = service.quote_amount(1099, "USD")
    params = parse_qs(urlsplit(service.payment_link("order-1", quote)).query)
    assert params["amount"] == [quote.amount]


def test_link_never_contains_the_secret_key():
    service = ClickService(config=_full_config(), rate_lookup=_no_db)
    assert SECRET not in service.payment_link("order-1", service.quote_amount(1099, "USD"))


# ---------------------------------------------------------------------------
# 6. Quote stored on the order
# ---------------------------------------------------------------------------

def _quote() -> ClickOrderData:
    return ClickOrderData(amount="139024", currency="UZS", usd_to_uzs_rate="12650", rate_source="env",
                          order_amount_minor_units=1099, quoted_at="2026-12-21T00:00:00+00:00")


def test_quote_round_trips_and_the_bundle_snapshot_still_parses():
    original = get_bundle_mock().model_dump_json()
    stored = embed_order_data(original, _quote())

    assert read_order_data(stored) == _quote()
    snapshot = json.loads(stored)
    assert set(snapshot) - set(json.loads(original)) == {ORDER_DATA_KEY}
    assert BundleDTO.model_validate_json(stored) == BundleDTO.model_validate_json(original)


@pytest.mark.parametrize("bundle_data", [None, "", "not json", "[1, 2]"])
def test_quote_cannot_be_embedded_in_something_that_is_not_a_json_object(bundle_data):
    with pytest.raises(ValueError):
        embed_order_data(bundle_data, _quote())


def test_missing_or_broken_quote_reads_as_none():
    assert read_order_data(get_bundle_mock().model_dump_json()) is None
    assert read_order_data(json.dumps({ORDER_DATA_KEY: {"amount": "1"}})) is None


def test_top_up_iccid_is_stored_next_to_the_quote():
    stored = embed_top_up_iccid(embed_order_data(get_bundle_mock().model_dump_json(), _quote()), " 8910 ")
    assert read_top_up_iccid(stored) == "8910"
    assert read_order_data(stored) == _quote()
    assert TOP_UP_DATA_KEY in json.loads(stored)


def test_top_up_needs_an_iccid():
    with pytest.raises(ValueError):
        embed_top_up_iccid(get_bundle_mock().model_dump_json(), "  ")


# ---------------------------------------------------------------------------
# 7. Dispatch from assign / assign_top_up
# ---------------------------------------------------------------------------

@pytest.fixture
def service_and_mocks():
    from app.services.user_service import UserBundleService

    with patch("app.services.user_service.esim_hub_service_instance"), \
            patch("app.services.user_service.NotificationRepo"), \
            patch("app.services.user_service.UserOrderRepo"), \
            patch("app.services.user_service.UserProfileRepo"), \
            patch("app.services.user_service.UserProfileBundleRepo"), \
            patch("app.services.user_service.UserWalletService"), \
            patch("app.services.user_service.PromotionService"), \
            patch("app.services.user_service.BundleService"), \
            patch("app.services.user_service.CurrencyService"), \
            patch("app.services.user_service.UserRepo"), \
            patch("app.services.user_service.TaskExecutor"), \
            patch("app.services.user_service.BundleTranslationRepo"), \
            patch("app.services.user_service.TagRepo"), \
            patch("app.services.user_service.dcb_service_instance"), \
            patch("app.services.user_service.link_aja_service_instance"), \
            patch("app.services.user_service.click_service_instance"):
        service = UserBundleService()

    bundle = get_bundle_mock()
    bundle.original_price = 10.99
    esim_hub = AsyncMock()
    esim_hub.get_bundle_by_id.return_value = bundle
    esim_hub.check_bundle_applicable.return_value = True
    service._UserBundleService__esim_hub_service = esim_hub

    order = UserOrderModel(id="order-1", user_id="user-1", amount=1099, modified_amount=1099,
                           currency="USD", bundle_id="B123", order_type=UserOrderType.ASSIGN,
                           bundle_data=bundle.model_dump_json())
    order_repo = MagicMock()
    order_repo.create.return_value = order
    service._UserBundleService__user_order_repo = order_repo

    profile_repo = MagicMock()
    service._UserBundleService__user_profile_repo = profile_repo

    bundle_service = MagicMock()
    bundle_service.buy_bundle = AsyncMock()
    bundle_service.top_up_bundle = AsyncMock()
    service._UserBundleService__bundle_service = bundle_service

    promo = MagicMock()
    promo.is_referral_code.return_value = False
    service._UserBundleService__promotion_service = promo

    return service, {"order": order, "order_repo": order_repo, "profile_repo": profile_repo,
                     "bundle_service": bundle_service}


def _install_click(user_service, config: ClickConfig, rate_lookup=_no_db) -> ClickService:
    """Install a REAL ClickService, so the enable and configuration gates are exercised."""
    click = ClickService(config=config, rate_lookup=rate_lookup)
    user_service._UserBundleService__click_service = click
    return click


async def _assign(service, payment_type="Click"):
    request = AssignRequest.model_validate({
        "bundle_code": "B123", "related_search": {"region": None, "countries": None},
        "promo_code": None, "affiliate_code": None, "payment_type": payment_type,
    })
    return await service.assign(user=get_user_model_mock(), device_id="d1", assign_request=request,
                                x_currency="USD", locale="en", request=MagicMock())


async def _assign_top_up(service, iccid="8900000000000000001"):
    return await service.assign_top_up(
        user=get_user_model_mock(),
        assign_top_up_request=AssignTopUpRequest(iccid=iccid, bundle_code="B123", payment_type="Click"),
        device_id="d1", request=MagicMock(), x_currency="USD", locale="en")


FAILED = {"payment_status": OrderStatusEnum.FAILURE, "order_status": OrderStatusEnum.FAILURE}


def _stored_bundle_data(order_repo) -> str:
    calls = [c for c in order_repo.update_by.call_args_list if "bundle_data" in c.kwargs.get("data", {})]
    assert len(calls) == 1
    return calls[0].kwargs["data"]["bundle_data"]


@pytest.mark.asyncio
async def test_click_is_refused_cleanly_when_disabled(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, ClickConfig(enabled=False))

    with pytest.raises(ClickDisabledException) as exc:
        await _assign(service)

    assert exc.value.code == 400
    m["order_repo"].update_by.assert_called_once_with(where={"id": "order-1"}, data=FAILED)
    m["bundle_service"].buy_bundle.assert_not_called()


@pytest.mark.asyncio
async def test_enabled_but_unconfigured_click_is_a_503_and_the_order_is_failed(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, ClickConfig(enabled=True))

    with pytest.raises(ClickConfigurationException) as exc:
        await _assign(service)

    assert exc.value.code == 503
    m["order_repo"].update_by.assert_called_once_with(where={"id": "order-1"}, data=FAILED)


@pytest.mark.asyncio
async def test_no_exchange_rate_fails_the_order_before_any_link_is_returned(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, _full_config(usd_to_uzs_rate=""), rate_lookup=lambda: None)

    with pytest.raises(ClickConfigurationException):
        await _assign(service)

    m["order_repo"].update_by.assert_called_once_with(where={"id": "order-1"}, data=FAILED)


@pytest.mark.asyncio
async def test_click_assign_stores_the_quote_and_returns_the_payment_link(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, _full_config())

    response = await _assign(service)

    created = m["order_repo"].create.call_args.args[0]
    assert created["payment_type"] == "Click"

    stored = read_order_data(_stored_bundle_data(m["order_repo"]))
    assert stored.amount == "139024"
    assert stored.rate_source == "env"

    body = response.data
    assert body.order_id == "order-1"
    assert body.payment_status == PaymentStatusEnum.PENDING
    params = parse_qs(urlsplit(body.payment_url).query)
    assert params["amount"] == [stored.amount]
    assert params["transaction_param"] == ["order-1"]
    assert "payment_url_expires_in" not in body.model_dump()

    m["bundle_service"].buy_bundle.assert_not_called()  # nothing is provisioned before Click confirms


@pytest.mark.asyncio
async def test_click_assign_uses_the_database_rate_when_none_is_configured(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, _full_config(usd_to_uzs_rate=""), rate_lookup=lambda: 13000.0)

    await _assign(service)

    stored = read_order_data(_stored_bundle_data(m["order_repo"]))
    assert stored.amount == "142870"  # 10.99 x 13000
    assert stored.rate_source == "db"


@pytest.mark.asyncio
async def test_click_top_up_is_an_unknown_payment_type_while_disabled(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, ClickConfig(enabled=False))

    with pytest.raises(CustomException) as exc:
        await _assign_top_up(service)

    assert exc.value.name == ErrorMessages.INVALID_PAYMENT_TYPE
    m["order_repo"].update_by.assert_not_called()


@pytest.mark.asyncio
async def test_click_top_up_stores_the_iccid_with_the_quote(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, _full_config())

    response = await _assign_top_up(service)

    m["profile_repo"].get_first_by.assert_called_once()
    stored = _stored_bundle_data(m["order_repo"])
    assert read_top_up_iccid(stored) == "8900000000000000001"
    assert read_order_data(stored).amount == "139024"
    assert response.data.payment_url.startswith(CLICK_PAY_URL)
    m["bundle_service"].top_up_bundle.assert_not_called()


@pytest.mark.asyncio
async def test_click_top_up_of_someone_elses_esim_is_refused_before_any_link(service_and_mocks):
    service, m = service_and_mocks
    _install_click(service, _full_config())
    m["profile_repo"].get_first_by.return_value = None

    with pytest.raises(BadRequestException):
        await _assign_top_up(service)

    m["order_repo"].update_by.assert_called_once_with(where={"id": "order-1"}, data=FAILED)
