import os
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request

from app.dependencies.security import bearer_token, device_token
from app.models.user import UserModel
from app.schemas.bundle import PaymentIntentResponse
from app.schemas.response import Response, ResponseHelper
from app.schemas.user_wallet import UserWalletResponse, TopUpWalletRequest
from app.services.user_wallet_service import UserWalletService
from app.config.helper import import_time_env, tenant_setting_if_missing

router = APIRouter()
service = UserWalletService()


@router.get("/user_wallet_by_id/{user_wallet_id}", response_model=Response[UserWalletResponse])
async def get_user_wallet_by_id(user_wallet_id: str) -> Response[UserWalletResponse]:
    wallet = await service.get_user_wallet_by_id(user_wallet_id=user_wallet_id)
    count = 1 if wallet else 0
    return ResponseHelper.success_data_response(wallet, count)


@router.get("/user_wallet_by_user", response_model=Response[UserWalletResponse],
            dependencies=[Depends(bearer_token), Depends(device_token)])
async def get_user_wallet_by_user_id(user: Annotated[UserModel, Depends(bearer_token)],
                                     x_currency: str = Header(import_time_env("DEFAULT_CURRENCY"))) -> Response[
    UserWalletResponse]:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    wallet = await service.get_user_wallet_by_user_id(user_id=user.id, currency_code=x_currency)
    count = 1 if wallet else 0
    return ResponseHelper.success_data_response(wallet, count)


@router.post("/top-up", response_model=Response[PaymentIntentResponse],
             dependencies=[Depends(device_token), Depends(bearer_token)])
async def top_up_wallet(request: Request, top_up_request: TopUpWalletRequest,
                        user: Annotated[UserModel, Depends(bearer_token)],
                        x_currency: str = Header(import_time_env("DEFAULT_CURRENCY"))) -> \
        Response[PaymentIntentResponse]:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    return service.top_up_wallet(top_up_request=top_up_request, user=user, request=request, x_currency=x_currency)
