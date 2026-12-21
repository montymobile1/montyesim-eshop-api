import os
from typing import List

from fastapi import APIRouter, Depends, Header, Query
from fastapi.params import Path

from app.dependencies.security import device_token
from app.schemas.home import BundleDTO, RegionDTO, CountryDTO
from app.schemas.response import Response
from app.services.bundle_service import BundleService
from app.services.grouping_service import GroupingService
from app.config.helper import import_time_env, tenant_setting_if_missing

router = APIRouter()

service = BundleService()
grouping_service = GroupingService()


@router.get("/by-country", response_model=Response[List[BundleDTO]],
            dependencies=[Depends(device_token)])
async def bundles_by_country(
        country_codes: str = Query(None, title="Country Guids ", description="Country Guids to get bundles from"),
        x_device_id: str = Header(None),
        accept_language: str = Header("en"),
        x_currency: str = Header(import_time_env("DEFAULT_CURRENCY"))) -> Response:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    return await service.get_bundles_by_country(country_codes=country_codes, currency_name=x_currency,
                                                locale=accept_language)


@router.get("/by-region/{region_code}", response_model=Response[List[BundleDTO]],
            dependencies=[Depends(device_token)])
async def bundles_by_region(region_code: str = Path(description="region_code from the returned regions"),
                            x_device_id: str = Header(None),
                            accept_language: str = Header("en"),
                            x_currency: str = Header(import_time_env("DEFAULT_CURRENCY"))) -> Response:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    return await service.get_bundles_by_region(region_code=region_code, currency=x_currency, locale=accept_language)


@router.get("/region", response_model=Response[List[RegionDTO]], dependencies=[Depends(device_token)])
async def list_all_regions(x_device_id: str = Header(None), accept_language: str = Header("en")) -> Response[
    List[RegionDTO]]:
    return await service.get_regions(accept_language)


@router.get("/countries", response_model=Response[List[CountryDTO]], dependencies=[Depends(device_token)])
async def list_all_countries(x_device_id: str = Header(None), accept_language: str = Header("en")) -> Response[
    List[CountryDTO]]:
    return await service.get_countries(accept_language)


@router.get("/translate_tag", dependencies=[Depends(device_token)])
async def translate_tags(accept_language: str = Header("ar")):
    grouping_service.translate_tags(accept_language)


@router.get("/translate_bundle", dependencies=[Depends(device_token)])
async def translate_bundles(accept_language: str = Header("ar"),
                            page_index: int = Query(1, description="Page Index"),
                            page_size: int = Query(10, description="Page Size")):
    grouping_service.translate_bundles(locale=accept_language, page_size=page_size, page_index=page_index)


@router.get("/translate_bundle/{bundle_code}", dependencies=[Depends(device_token)])
async def translate_bundles(bundle_code: str, accept_language: str = Header("ar")):
    grouping_service.translate_bundle(bundle_code=bundle_code, locale=accept_language)


@router.get("/{bundle_code}", response_model=Response[BundleDTO], dependencies=[Depends(device_token)])
async def bundle_by_code(bundle_code: str, x_device_id: str = Header(None), accept_language: str = Header("en"),
                         x_currency: str = Header(import_time_env("DEFAULT_CURRENCY"))) -> \
        Response[BundleDTO]:
    x_currency = tenant_setting_if_missing(x_currency, "DEFAULT_CURRENCY")
    return service.get_bundle(bundle_code, x_currency, accept_language)
