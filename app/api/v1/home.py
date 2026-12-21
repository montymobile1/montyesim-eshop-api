import os

from fastapi import APIRouter, Depends, Header

from app.dependencies.security import device_token
from app.schemas.home import HomeResponseDto
from app.schemas.response import Response
from app.services.home_service import HomeService
from app.config.helper import import_time_env, tenant_setting_if_missing

router = APIRouter()

service = HomeService()


@router.get("/", response_model=Response[HomeResponseDto], dependencies=[Depends(device_token)])
async def home(x_currency: str = Header(import_time_env("DEFAULT_CURRENCY")), accept_language: str = Header("en"), ) -> \
        Response[HomeResponseDto]:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    return await service.home_v2(currency=x_currency, locale=accept_language)


@router.get("/cruise", response_model=Response[HomeResponseDto], dependencies=[Depends(device_token)])
async def get_cruise_bundles(x_currency: str = Header(import_time_env("DEFAULT_CURRENCY")),
                             accept_language: str = Header("en")) -> Response[HomeResponseDto]:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    return await service.get_cruise_bundles(currency=x_currency, locale=accept_language)


@router.get("/land", response_model=Response[HomeResponseDto], dependencies=[Depends(device_token)])
async def get_land_bundles(x_currency: str = Header(import_time_env("DEFAULT_CURRENCY")),
                           accept_language: str = Header("en")) -> Response[HomeResponseDto]:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    return await service.get_land_bundles(currency=x_currency, locale=accept_language)
