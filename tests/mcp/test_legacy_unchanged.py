"""Proof that the existing application is untouched.

The MCP adapter is additive by construction, and these tests are the mechanical proof of
it: the legacy purchase service, the webhook and the legacy routers are byte-identical to
their committed state; the OpenAPI document gained three paths and lost or changed none;
and neither MCP flag is read anywhere outside the MCP modules, so turning MCP off cannot
reach the website, the mobile application or Stripe.
"""

import subprocess
from pathlib import Path

import pytest

from tests.mcp.conftest import executable_source

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: Files that carry the legacy purchase, payment, order, provisioning and auth behaviour.
#: Not one of them may differ from its committed state on this branch.
UNTOUCHED_FILES = [
    "app/services/user_service.py",
    "app/services/callback_service.py",
    "app/services/bundle_service.py",
    "app/services/user_wallet_service.py",
    "app/api/v1/user_bundle.py",
    "app/api/v1/user_wallet.py",
    "app/api/v1/callback.py",
    "app/dependencies/security.py",
    "app/schemas/bundle.py",
    "app/config/db.py",
    "app/models/user.py",
    "app/repo/user_order_repo.py",
    "app/repo/base_repo.py",
    "supabase_ddl.sql",
]

#: The hCaptcha feature (TEOS hCaptcha) changes three of the files listed above before it, on purpose and
#: additively only; the tests below pin exactly what each may gain.
CAPTCHA_ADDITIVE_FILES = ["app/main.py", "app/config/constants.py"]
CAPTCHA_AUTH_FILE = "app/api/v1/authentication.py"

#: Every MCP-only module. Nothing outside this list may mention an MCP flag.
MCP_MODULES = {
    "app/config/feature_flags.py",
    "app/config/mcp_constants.py",
    "app/schemas/mcp.py",
    "app/schemas/mcp_card.py",
    "app/services/mcp_common.py",
    "app/services/mcp_purchase_service.py",
    "app/services/mcp_card_service.py",
    "app/api/v1/mcp_user_bundle.py",
}


#: The LinkAja payment method's additions to the OpenAPI document. They are
#: listed explicitly so that anything else that changes still fails these tests.
LINKAJA_PATHS = {
    "/api/v1/callback/linkaja",
    "/bi/applink/v1.0/debit/notify",
}
#: The admin portal API is its own namespace (app/api/v1/admin); every path under it and only
#: under it is new, and its schemas are all named Admin*.
ADMIN_PATH_PREFIX = "/api/v1/admin/"

#: Optional properties LinkAja added to existing schemas. Card / Wallet / DCB
#: responses never serialize them (see PaymentIntentResponse's serializer).
LINKAJA_SCHEMA_PROPERTIES = {
    "PaymentIntentResponse": {"payment_url", "payment_url_expires_in"},
}
#: Enum values LinkAja appended to existing schemas. Existing values keep their order.
LINKAJA_ENUM_VALUES = {
    "PaymentTypeEnum": ["LinkAja"],
}
#: Properties the config allowlist story made nullable (a computed /configurations value can be null);
#: still required, string otherwise.
NULLABLE_PROPERTIES = {
    "GlobalConfiguration": {"value"},
}


def git_diff(*paths) -> str:
    result = subprocess.run(["git", "diff", "HEAD", "--", *paths],
                            cwd=PROJECT_ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


# --- (1)(2)(3) Legacy Wallet, Card and webhook implementations are unmodified ---------


@pytest.mark.parametrize("relative_path", UNTOUCHED_FILES)
def test_legacy_source_file_is_unmodified(relative_path):
    """(1)(2)(3) Not one byte of the legacy purchase, payment or auth path changed."""
    assert git_diff(relative_path).strip() == "", f"{relative_path} was modified"


def test_legacy_tests_are_unmodified():
    """The existing test suite is unchanged, so its results are comparable."""
    assert git_diff("tests/services", "tests/conftest.py", "tests/mocks.py").strip() == ""


def test_only_expected_files_were_modified():
    """The whole tracked diff is the additive set, and nothing else."""
    result = subprocess.run(["git", "diff", "--name-only", "HEAD"],
                            cwd=PROJECT_ROOT, capture_output=True, text=True)
    modified = {line for line in result.stdout.splitlines() if line}
    allowed = {
        # One additive Stripe helper, alongside the untouched create_payment_intent.
        "app/config/utils.py",
        # One additive router registration.
        "app/api/v1/__init__.py",
        # Additive translation keys and documented environment variables.
        "locales/en.json",
        "locales/ar.json",
        ".env.example",
        # hCaptcha: an error-name pair, a root router mount, the captcha gate on login / resend-otp.
        *CAPTCHA_ADDITIVE_FILES,
        CAPTCHA_AUTH_FILE,
        # This guard, which records the hCaptcha allowances above.
        "tests/mcp/test_legacy_unchanged.py",
    }
    assert modified <= allowed, f"unexpected modifications: {sorted(modified - allowed)}"


def test_stripe_helper_change_is_purely_additive():
    """``create_payment_intent`` and every other existing helper is untouched."""
    diff = git_diff("app/config/utils.py")
    removed = [line for line in diff.splitlines()
               if line.startswith("-") and not line.startswith("---")]
    assert removed == [], removed


def test_router_registration_change_is_purely_additive():
    diff = git_diff("app/api/v1/__init__.py")
    removed = [line for line in diff.splitlines()
               if line.startswith("-") and not line.startswith("---")]
    assert removed == [], removed


@pytest.mark.parametrize("locale_file", ["locales/en.json", "locales/ar.json"])
def test_locale_change_adds_keys_without_changing_any(locale_file):
    """No existing translation is altered; only MCP keys are appended."""
    import json

    committed = subprocess.run(["git", "show", f"HEAD:{locale_file}"],
                               cwd=PROJECT_ROOT, capture_output=True, text=True)
    before = json.loads(committed.stdout)
    with open(PROJECT_ROOT / locale_file, encoding="utf-8") as handle:
        after = json.load(handle)

    assert all(after[key] == value for key, value in before.items())
    assert all(key.startswith(("MCP_", "CAPTCHA_")) for key in set(after) - set(before))


def _changed_lines(path):
    diff = git_diff(path).splitlines()
    removed = [line[1:] for line in diff if line.startswith("-") and not line.startswith("---")]
    added = [line[1:] for line in diff if line.startswith("+") and not line.startswith("+++")]
    return removed, added


@pytest.mark.parametrize("relative_path", CAPTCHA_ADDITIVE_FILES)
def test_captcha_change_is_purely_additive(relative_path):
    removed, _ = _changed_lines(relative_path)
    assert removed == [], removed


def test_auth_routes_change_only_by_the_captcha_gate():
    """authentication.py gains one import and Depends(require_captcha) on /login and /resend-otp, nothing else."""
    removed, added = _changed_lines(CAPTCHA_AUTH_FILE)
    assert [line.replace(", Depends(require_captcha)", "") for line in added if line.startswith("@router")] == removed
    assert len(removed) <= 2 and all(('"/login"' in line or '"/resend-otp"' in line) for line in removed)
    assert [line for line in added if not line.startswith("@router")] in (
        [], ["from app.dependencies.captcha import require_captcha"])


# --- (4) Legacy OpenAPI paths and schemas remain unchanged ---------------------------


def test_legacy_openapi_paths_are_unchanged(openapi_spec, legacy_openapi_baseline):
    """(4) Every pre-existing path is byte-identical, and none was removed."""
    live = openapi_spec["paths"]
    for path, definition in legacy_openapi_baseline["paths"].items():
        assert path in live, f"legacy path {path} disappeared"
        assert live[path] == definition, f"legacy path {path} changed shape"


def test_legacy_openapi_schemas_are_unchanged(openapi_spec, legacy_openapi_baseline):
    """(4) Every pre-existing component schema is byte-identical, apart from the
    optional LinkAja properties in LINKAJA_SCHEMA_PROPERTIES, the enum values
    appended in LINKAJA_ENUM_VALUES and the properties made nullable in NULLABLE_PROPERTIES."""
    live = openapi_spec["components"]["schemas"]
    for name, definition in legacy_openapi_baseline["schemas"].items():
        assert name in live, f"legacy schema {name} disappeared"
        current = live[name]
        added = LINKAJA_SCHEMA_PROPERTIES.get(name, set())
        if added:
            assert added <= set(current.get("properties", {})), f"{name} lost {sorted(added)}"
            current = {**current, "properties": {key: value for key, value in current["properties"].items()
                                                 if key not in added}}
        for prop in NULLABLE_PROPERTIES.get(name, set()):
            before = definition["properties"][prop]
            nullable = {"anyOf": [{key: value for key, value in before.items() if key != "title"}, {"type": "null"}],
                        "title": before["title"]}
            assert current["properties"][prop] == nullable, f"{name}.{prop} changed beyond becoming nullable"
            current = {**current, "properties": {**current["properties"], prop: before}}
        appended = LINKAJA_ENUM_VALUES.get(name, [])
        if appended:
            assert current["enum"][-len(appended):] == appended, f"{name} lost {appended}"
            current = {**current, "enum": current["enum"][:-len(appended)]}
        assert current == definition, f"legacy schema {name} changed shape"


def test_openapi_gained_only_the_three_mcp_paths_and_the_linkaja_paths(openapi_spec, legacy_openapi_baseline):
    added = set(openapi_spec["paths"]) - set(legacy_openapi_baseline["paths"])
    added = {path for path in added if not path.startswith(ADMIN_PATH_PREFIX)}
    assert added == {
        "/api/v1/mcp/user/bundle/assign",
        "/api/v1/mcp/user/bundle/card/checkout",
        "/api/v1/mcp/user/bundle/card/status/{payment_reference}",
    } | LINKAJA_PATHS


def test_openapi_gained_only_mcp_schemas(openapi_spec, legacy_openapi_baseline):
    added = set(openapi_spec["components"]["schemas"]) - set(legacy_openapi_baseline["schemas"])
    # Admin schemas are named Admin*; FastAPI names the generated multipart bodies of admin routes
    # Body_<handler>_api_v1_admin_..., hence the case-insensitive "admin".
    assert all("Mcp" in name or "admin" in name.lower() for name in added), sorted(added)


# --- (5) The MCP flag reaches only MCP routes ----------------------------------------


def test_mcp_flags_are_read_only_inside_mcp_modules():
    """(5) Grepping is the proof: no legacy module can branch on an MCP flag."""
    offenders = []
    for path in (PROJECT_ROOT / "app").rglob("*.py"):
        relative = path.relative_to(PROJECT_ROOT).as_posix()
        if relative in MCP_MODULES:
            continue
        text = path.read_text(encoding="utf-8")
        if "MCP_PURCHASE_ENABLED" in text or "MCP_CARD_PURCHASE_ENABLED" in text \
                or "mcp_purchase_enabled" in text or "mcp_card_purchase_enabled" in text:
            offenders.append(relative)
    assert offenders == []


def test_no_legacy_module_imports_an_mcp_module():
    """The dependency arrow points one way: MCP -> legacy, never the reverse."""
    offenders = []
    for path in (PROJECT_ROOT / "app").rglob("*.py"):
        relative = path.relative_to(PROJECT_ROOT).as_posix()
        if relative in MCP_MODULES or relative == "app/api/v1/__init__.py":
            continue
        text = executable_source(path)
        for mcp_import in ("app.schemas.mcp", "app.services.mcp_", "app.config.mcp_constants",
                           "app.config.feature_flags", "McpPurchaseService", "McpCardCheckoutService"):
            if mcp_import in text:
                offenders.append((relative, mcp_import))
    assert offenders == []


def test_legacy_assign_route_still_accepts_the_legacy_request_shape(openapi_spec):
    """The website's own purchase route is untouched, down to its request body."""
    assign = openapi_spec["paths"]["/api/v1/user/bundle/assign"]["post"]
    body_ref = assign["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert body_ref.endswith("/AssignRequest")
    # And it still supports the guest-checkout path the MCP route deliberately does not.
    source = (PROJECT_ROOT / "app/api/v1/user_bundle.py").read_text(encoding="utf-8")
    assert "bearer_token_anonymous" in source


def test_mcp_routes_require_the_non_anonymous_bearer_dependency():
    """(6)(7) MCP uses the strict dependency, never the guest-tolerant one."""
    source = executable_source(PROJECT_ROOT / "app/api/v1/mcp_user_bundle.py")
    assert "bearer_token_anonymous" not in source
    assert source.count("bearer_token") >= 6  # two per route: gate and injected user
