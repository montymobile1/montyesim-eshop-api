from fastapi import APIRouter

from app.api.captcha.login import router as captcha_login_router
from app.api.captcha.page import router as captcha_page_router
from app.api.captcha.tmp_login_block import router as captcha_tmp_login_block_router
from app.api.v1.admin import router as admin_routes
from app.api.v1.application import router as app_routes
from app.api.v1.authentication import router as auth_routes
from app.api.v1.bundles import router as bundle_routes
from app.api.v1.callback import router as notification_routes
from app.api.v1.health_check import router as health_check_router
from app.api.v1.home import router as home_routes
from app.api.v1.mcp_user_bundle import router as mcp_user_bundle_routes
from app.api.v1.promotion import router as promotion_router
from app.api.v1.user_bundle import router as user_bundle_routes
from app.api.v1.user_wallet import router as user_wallet_router
from app.api.v1.voucher import router as voucher_router

router = APIRouter()

router.include_router(health_check_router, tags=["healthcheck"])
router.include_router(home_routes, prefix="/home", tags=["Home"])
router.include_router(app_routes, prefix="/app", tags=["App"])
# hCaptcha: while HCAPTCHA_ENABLED=true this answers POST /auth/tmp-login with 403 (use /auth/tmp-login-captcha);
# while it is off it never matches. Must be included before auth_routes. See app/api/captcha/tmp_login_block.py.
router.include_router(captcha_tmp_login_block_router, prefix="/auth", tags=["Auth"])
router.include_router(auth_routes, prefix="/auth", tags=["Auth"])
router.include_router(bundle_routes, prefix="/bundles", tags=["Bundles"])
router.include_router(notification_routes, prefix="/callback", tags=["Callback"])
router.include_router(user_bundle_routes, prefix="/user", tags=["User"])
router.include_router(user_wallet_router, prefix="/wallet", tags=["Wallet"])
router.include_router(voucher_router, prefix="/voucher", tags=["Voucher"])
router.include_router(promotion_router, prefix="/promotion", tags=["Promotion"])
# Additive namespace for the external MCP service. Every route inside it is gated by the
# MCP feature flags; no legacy route above is affected by their position.
router.include_router(mcp_user_bundle_routes, prefix="/mcp/user", tags=["MCP"])
# Additive namespace for the admin portal. Its routes use their own route class (admin/_route.py)
# and their own auth (admin_security.py); no route above is affected.
router.include_router(admin_routes, prefix="/admin", tags=["Admin"])
# hCaptcha (docs/hcaptcha.md): POST /auth/tmp-login-captcha and GET /captcha/hcaptcha.html, both 404 unless
# HCAPTCHA_ENABLED=true in the environment, both left out of the OpenAPI schema.
router.include_router(captcha_login_router, prefix="/auth", tags=["Auth"])
router.include_router(captcha_page_router)
