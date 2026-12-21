import logging
import os
from typing import List

from deep_translator import GoogleTranslator
from loguru import logger

from app.models.app import TagModel, BundleModel
from app.repo.bundle_repo import BundleRepo, BundleTranslationRepo
from app.repo.bundle_tage_repo import BundleTagRepo
from app.repo.tag_repo import TagRepo, TagTranslationRepo
from app.schemas.dto_mapper import DtoMapper
from app.schemas.home import CountryDTO, RegionDTO, BundleDTO
from app.schemas.response import ResponseHelper
from app.services.task_executor import TaskExecutor
from app.config.helper import get_env_or_tenant_setting


class GroupingService:
    def __init__(self):
        self.__tag_repo = TagRepo()
        self.__bundle_tag_repo = BundleTagRepo()
        self.__bundle_repo = BundleRepo()
        self.__bundle_translation_repo = BundleTranslationRepo()
        self.__tag_translation_repo = TagTranslationRepo()
        self.__task_executor = TaskExecutor()
        # Do not instantiate SyncService here to avoid circular imports; import lazily where needed

    async def __get_all_tags_by_group_id(self, group_id) -> List[TagModel]:
        tags = self.__tag_repo.select_procedure(function_name="get_active_tag_names_and_data_by_group",
                                                where={"_tag_group_id": group_id})
        return tags

    async def __get_all_tags_by_group_id_with_language(self, group_id: int, locale: str = 'en') -> List[TagModel]:
        tags = self.__tag_repo.select_procedure(function_name="get_translated_tag_by_tag_group_id",
                                                where={"tag_group_id_param": group_id, "locale_param": locale})
        return tags

    async def get_all_countries(self, locale: str) -> List[CountryDTO]:
        if locale == get_env_or_tenant_setting("DEFAULT_LOCALE", "en"):
            tags = await self.__get_all_tags_by_group_id(group_id=1)
        else:
            tags = await self.__get_all_tags_by_group_id_with_language(group_id=1, locale=locale)
        for tag in tags:
            tag.data["country"] = tag.name
        return [CountryDTO.model_validate(tag.data) for tag in tags]

    async def get_all_regions(self, locale: str) -> List[RegionDTO]:
        if locale == get_env_or_tenant_setting("DEFAULT_LOCALE", "en"):
            tags = await self.__get_all_tags_by_group_id(group_id=2)
        else:
            tags = await self.__get_all_tags_by_group_id_with_language(group_id=2, locale=locale)
        for tag in tags:
            tag.data["region_name"] = tag.name
        return [RegionDTO.model_validate(tag.data) for tag in tags]

    async def get_cruise_bundle(self, rate: float, currency_name: str, locale: str) -> List[BundleDTO]:
        tags = await self.__get_all_tags_by_group_id(group_id=3)

        tag_id = tags[0].id if tags else 0
        bundles: List[BundleDTO] = []

        if tag_id:
            bundler_tags = self.__bundle_tag_repo.list(
                where={"tag_id": tag_id}
            )

            for bundle_tag in bundler_tags:
                bundles_list = self.__bundle_repo.list(where={"id": bundle_tag.bundle_id, "is_active": True})
                if len(bundles_list) == 0:
                    continue
                bundle = bundles_list[0]
                if bundle and bundle.data:
                    bundle_dto = BundleDTO(**bundle.data)
                    try:
                        logger.info(f"getting supported ships for {bundle.id}")
                        supported_ships = self.__tag_repo.select_procedure(
                            function_name="get_bundle_tags_by_group_name", where={
                                "p_bundle_id": bundle.id,
                                "p_group_name": "ships"
                            })
                        bundle_dto.supported_ships = [
                            CountryDTO(id=chip.id, country_code="", alternative_country="", country=chip.name,
                                       iso3_code="", zone_name="", icon=chip.icon, operator_list=[]) for chip in
                            supported_ships]
                    except Exception as e:
                        logger.error(f"Failed to support chips: {e}")
                    if locale != get_env_or_tenant_setting("DEFAULT_LOCALE", "en"):
                        tags_id = [bundle_country.id for bundle_country in bundle_dto.countries]
                        country_tags = self.__tag_repo.select_procedure(
                            function_name="get_translated_tag_by_tag_id_list",
                            where={"tag_ids": tags_id,
                                   "locale_param": locale})
                        for country_tag in country_tags:
                            country_tag.data["country"] = country_tag.name
                        countries = [tag.data for tag in country_tags]
                        bundle_dto.countries = countries
                    bundles.append(DtoMapper.bundle_currency_update(bundle_dto, currency_name, rate))

        return bundles

    async def get_global_bundle(self, rate: float, currency_name: str, locale: str) -> List[BundleDTO]:
        tags = await self.__get_all_tags_by_group_id(group_id=4)
        if not tags:
            return []

        tag_id = tags[0].id if tags else 0

        bundles: List[BundleDTO] = []

        if tag_id:
            bundler_tags = self.__bundle_tag_repo.list(
                where={"tag_id": tag_id}
            )

            for bundle_tag in bundler_tags:
                bundles_list = self.__bundle_repo.list(where={"id": bundle_tag.bundle_id, "is_active": True})
                if len(bundles_list) == 0:
                    continue
                bundle = bundles_list[0]
                if bundle and bundle.data:
                    bundle_dto = BundleDTO(**bundle.data)
                    if locale != get_env_or_tenant_setting("DEFAULT_LOCALE", "en"):
                        tags_id = [bundle_country.id for bundle_country in bundle_dto.countries]
                        country_tags = self.__tag_repo.select_procedure(
                            function_name="get_translated_tag_by_tag_id_list",
                            where={"tag_ids": tags_id,
                                   "locale_param": locale})
                        for country_tag in country_tags:
                            country_tag.data["country"] = country_tag.name
                        countries = [tag.data for tag in country_tags]
                        bundle_dto.countries = countries
                    bundles.append(DtoMapper.bundle_currency_update(bundle_dto, currency_name, rate))
        return bundles

    def translate_tags(self, locale: str):

        def task():
            return self.__translate_tags(locale=locale)

        self.__task_executor.add_task(task)
        return ResponseHelper.success_response()

    def translate_bundles(self, locale: str, page_size: int = 1000, page_index: int = 0):

        def task():
            return self.__translate_bundles(locale=locale, page_size=page_size, page_index=page_index)

        self.__task_executor.add_task(task)
        return ResponseHelper.success_response()

    def translate_bundle(self, bundle_code: str, locale: str = "en"):
        bundle = self.__bundle_repo.get_first_by(where={"id": bundle_code})
        self.__translate_bundle(bundle=bundle, locale=locale)
        # lazy import to avoid circular import at module load time
        from app.services.sync_service import SyncService

        SyncService().update_sync_version()
        return ResponseHelper.success_response()

    def update_bundle_translation(self, bundle_code: str):
        bundle = self.__bundle_repo.get_first_by(where={"id": bundle_code})
        translations = self.__bundle_translation_repo.list(where={"bundle_id": bundle_code})
        for translation in translations:
            self.__translate_bundle(bundle=bundle, locale=translation.locale)

    def __translate_tags(self, locale: str):
        tags = self.__tag_repo.list(where={})
        for tag in tags:
            logger.trace(f"translating tag {tag.name} to locale {locale}")
            old_translation = self.__tag_translation_repo.get_first_by(where={"tag_id": tag.id, "locale": locale})
            if old_translation:
                continue
            translated = GoogleTranslator(source='en', target=locale).translate(tag.name)
            data = {
                "tag_id": tag.id,
                "locale": locale,
                "name": translated,
                "data": tag.data
            }
            self.__tag_translation_repo.create(data)
        # lazy import to avoid circular import at module load time
        from app.services.sync_service import SyncService

        SyncService().update_sync_version()

    def __translate_bundles(self, locale: str, page_size: int = 1000, page_index: int = 0):
        bundles = self.__bundle_repo.list(where={}, limit=page_size, offset=page_index * page_size)
        logger.info(f"translating bundles {len(bundles)}")
        for bundle in bundles:
            self.__translate_bundle(bundle=bundle, locale=locale)
        # lazy import to avoid circular import at module load time
        from app.services.sync_service import SyncService

        SyncService().update_sync_version()

    def __translate_bundle(self, bundle: BundleModel, locale: str):

        bundle_dto = BundleDTO(**bundle.data)
        countries = bundle_dto.countries
        translated_countries = []
        for country in countries:
            country.country = GoogleTranslator(source='en', target=locale).translate(country.country)
            translated_countries.append(country)
        bundle_dto.countries = translated_countries

        old = self.__bundle_translation_repo.get_first_by(where={"bundle_id": bundle.id, "locale": locale})
        if old:
            self.__bundle_translation_repo.update(record_id=old.id, data={"data": bundle_dto.model_dump()})
        logger.info(f"translating bundle {bundle.id} to locale {locale}")
        try:

            self.__bundle_translation_repo.create({
                "bundle_id": bundle.id,
                "data": bundle_dto.model_dump(),
                "locale": locale
            })
        except Exception as e:
            logger.error(f"error translating bundle {bundle.id} to locale {locale} error: {e}")
