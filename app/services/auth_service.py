import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timezone

from fastapi import Request
from gotrue import AuthResponse
from gotrue.errors import AuthApiError
from loguru import logger
from soupsieve.util import lower

from app.config.config import authenticate, supabase_client, dcb_service_instance, get_email_template, send_email, \
    is_user_banned
from app.config.constants import ErrorMessages, OtpChannelEnum
from app.config.db import ConfigKeysEnum
from app.config.helper import _env_mode, get_config, get_secret, MissingSecretError, get_env_or_tenant_setting
from app.config.utils import truncate_two_decimals_decimal
from app.exceptions import CustomException, BadRequestException
from app.models.user import UserModel, UsersCopyModel
from app.repo.device_repo import DeviceRepo
from app.repo.user_order_repo import UserRepo
from app.schemas.auth import LoginRequest, VerifyOtpRequest, UpdateUserInfoRequest, AuthResponseDTO
from app.schemas.dto_mapper import DtoMapper
from app.schemas.response import ResponseHelper, Response
from app.schemas.user_wallet import UserWalletRequestDto, UserWalletResponse
from app.services.task_executor import TaskExecutor
from app.services.user_otp_service import UserOtpService
from app.services.user_wallet_service import UserWalletService

# Same default as LoginRequest.extract_phone in app/schemas/auth.py.
DEFAULT_PHONE_REGEX = r"^\+\d{1,3}\d{4,14}(?:x.+)?$"
# A magic-link token_hash is single use and a newer link for the same user replaces it, so a
# verify racing with another sign-in of the same user (other worker/instance) can fail; retry.
MAX_SESSION_MINT_ATTEMPTS = 3
# Error codes GoTrue returns when a token_hash was replaced or already consumed.
RETRYABLE_VERIFY_ERROR_CODES = ("otp_expired",)


def generate_random_password() -> str:
    """Password for phone users: never stored, logged or returned; phone users sign in by OTP only."""
    return secrets.token_urlsafe(32)


REVIEW_ACCOUNT_ENV = ("REVIEW_ACCOUNT_EMAIL", "REVIEW_ACCOUNT_PIN", "REVIEW_ACCOUNT_PASSWORD")


def review_account() -> tuple[str, str, str] | None:
    """The store-review account (email, pin, password), from the environment only; None (bypass off) unless all
    three are set. Never stored, logged or returned."""
    try:
        email, pin, password = (get_secret(name) for name in REVIEW_ACCOUNT_ENV)
    except MissingSecretError:
        return None
    return email, pin, password


# Multi-tenant mode: no tenant at import, so the review account (a per-tenant secret) is not checked here.
if _env_mode() and review_account() is None:
    logger.warning(f"store-review account disabled: {', '.join(REVIEW_ACCOUNT_ENV)} are not all set")


class AuthService:

    def __init__(self):
        self.__task_executor = TaskExecutor()
        self.__device_repo = DeviceRepo()
        self.__user_repo = UserRepo()
        self.__user_wallet_service = UserWalletService()
        self.__dcb_service = dcb_service_instance()
        self.__user_otp_service = UserOtpService()

    async def login(self, login_request: LoginRequest, language: str = "en") -> Response:
        if (login_request.phone and login_request.email) or login_request.phone:
            return await self.__handle_phone_login(login_request=login_request, language=language)
        elif login_request.email:
            return self.__handle_email_login(login_request=login_request, language=language)
        else:
            raise BadRequestException("Email or Phone are required.")

    async def temporary_login(self, login_request, x_device_id) -> Response[AuthResponseDTO]:
        try:
            user = self.__user_repo.get_first_by(where={"email": login_request.email})
            response = supabase_client().auth.sign_in_anonymously(
                {
                    "options": {
                        "data": {
                            "email": login_request.email,
                            "user_id": None if user is None else user.id,
                            "device_id": x_device_id,
                            "msisdn": "",
                            "should_notify": False,
                        }
                    }
                }
            )
            return ResponseHelper.success_data_response(DtoMapper.to_auth_response(supabase_response=response), 0)
        except Exception as e:
            logger.error(f"Exception on temporary login: {e}")
            raise CustomException(code=400, name=ErrorMessages.REQUEST_FAILED, details=str(e))

    async def resend_otp(self, login_request: LoginRequest, language: str = "en") -> Response:
        login_type = get_config(ConfigKeysEnum.LOGIN_TYPE, "email")
        if login_type != "email_phone_both":
            return await self.login(login_request=login_request, language=language)
        otp = self.__user_otp_service.reissue_otp(mobile=login_request.phone, email=login_request.email)

        if login_request.otp_channel == OtpChannelEnum.SMS:
            await self.__dcb_service.send_otp(otp=otp, msisdn=login_request.phone, locale="en")
        elif login_request.otp_channel == OtpChannelEnum.EMAIL:
            def task():
                self.__send_otp_email(otp=otp, email=login_request.email, locale="en")

            self.__task_executor.add_task(task)
        else:
            logger.error(f"invalid otp channel: {login_request.otp_channel}")
            raise BadRequestException("Invalid OTP channel")
        return ResponseHelper.success_response()

    async def create_wallet_if_not_exists(self, user_id: str, currency_code: str) -> UserWalletResponse | None:
        user_wallet = await self.__user_wallet_service.get_user_wallet_by_user_id(user_id=user_id,
                                                                                  currency_code=currency_code)
        if not user_wallet:
            user_wallet_request_dto = UserWalletRequestDto(
                user_id=user_id,
                amount=0.0,
                currency=get_env_or_tenant_setting("SYSTEM_CURRENCY", "USD")
            )
            wallet = await self.__user_wallet_service.create_wallet(user_wallet_request_dto)
            if wallet:
                wallet.balance = float(wallet.balance)
                return wallet
            else:
                return None
        user_wallet.balance = float(truncate_two_decimals_decimal(user_wallet.balance))
        return user_wallet

    def validate_token(self, request: Request) -> Response[bool]:
        try:
            authorization: str = request.headers.get("Authorization")

            if not authorization or not authorization.startswith("Bearer "):
                return ResponseHelper.success_data_response(False, 0)
            token = authorization.split("Bearer ")[1]
            supabase_client().auth.get_user(token)
            return ResponseHelper.success_data_response(True, 0)
        except Exception:
            return ResponseHelper.success_data_response(False, 0)

    async def verify_otp(self, verify_otp_request: VerifyOtpRequest, device_id: str) -> Response[
        AuthResponseDTO]:
        if verify_otp_request.phone:
            return await self.__handle_phone_otp_verify(verify_otp_request=verify_otp_request, device_id=device_id)
        elif verify_otp_request.user_email:
            return await self.__handle_email_otp_verify(verify_otp_request=verify_otp_request, device_id=device_id)
        else:
            raise BadRequestException("Phone or Email are required.")

    def logout(self, user: UserModel, device_id: str) -> Response[None]:
        logger.info(f"logging out user {user} device {device_id}")
        try:
            supabase_client().auth.sign_out(options={
                "scope": "global",
                "jwt": user.token,
            })

        except Exception as e:
            logger.error(f"exception on logout: {e}")
        finally:
            self.__upsert_device(user_id=user.id, device_id=device_id, is_logged_in=False)
        return ResponseHelper.success_response()

    def delete_account(self, user: UserModel) -> Response[None]:
        try:
            supabase_client().auth.admin.delete_user(id=user.id)
        except Exception as e:
            logger.error(f"exception on delete account: {e}")
        return ResponseHelper.success_response()

    async def get_user_info(self, user: UserModel, currency_code: str):
        try:
            response = supabase_client().auth.get_user(user.token)
            user_wallet = await self.create_wallet_if_not_exists(user_id=user.id, currency_code=currency_code)
            return ResponseHelper.success_data_response(
                DtoMapper.to_auth_response(supabase_response=response, user_wallet=user_wallet, currency=currency_code),
                0)
        except Exception as e:
            logger.error(f"exception on get user info: {e}")
            raise CustomException(code=400, name=ErrorMessages.REQUEST_FAILED, details=str(e))

    async def update_user_info(self, user: UserModel, update_request: UpdateUserInfoRequest, currency_code: str):
        try:
            login_type = get_config(ConfigKeysEnum.LOGIN_TYPE, "email")
            response = supabase_client().auth.get_user(user.token)
            # Only include fields that are explicitly provided (not None) in the metadata
            user_metadata = response.user.user_metadata
            if getattr(update_request, 'email', None) is not None:
                user_metadata['display_email'] = update_request.email
            if getattr(update_request, 'first_name', None) is not None:
                user_metadata['first_name'] = update_request.first_name
            if getattr(update_request, 'last_name', None) is not None:
                user_metadata['last_name'] = update_request.last_name
            if getattr(update_request, 'msisdn', None) is not None:
                user_metadata['msisdn'] = update_request.msisdn
            # should_notify, language and currency have defaults on the Pydantic model; include them
            # only if they are not None to respect optional updates.
            if getattr(update_request, 'should_notify', None) is not None:
                user_metadata['should_notify'] = update_request.should_notify
            if getattr(update_request, 'language', None) is not None:
                user_metadata['language'] = update_request.language
            if getattr(update_request, 'currency', None) is not None:
                user_metadata['currency'] = update_request.currency
            if user_metadata.get("referral_code", None) is None:
                referral_code = self.__generate_referral_code()
                user_metadata['referral_code'] = referral_code
            login_type = user_metadata.get("login_type", login_type)
            if login_type == "phone":
                # remove fields that shouldn't be present for phone-login users (use safe pop)
                user_metadata.pop("msisdn", None)
                user_metadata.pop("display_email", None)
            elif login_type == "email":
                user_metadata.pop("display_email", None)
                if getattr(update_request, 'msisdn', None) == "":
                    user_metadata['msisdn'] = ""
            logger.info(f"updating user info for user {user.id} with metadata keys {sorted(user_metadata)}")
            response = supabase_client().auth.admin.update_user_by_id(user.id, {
                'user_metadata': user_metadata
            })
            user_wallet = await self.create_wallet_if_not_exists(user_id=user.id, currency_code=currency_code)
            return ResponseHelper.success_data_response(
                DtoMapper.to_auth_response(supabase_response=response, user_wallet=user_wallet, currency=currency_code),
                0)
        except Exception as e:
            logger.error(f"exception on user info: {e}")
            raise CustomException(code=400, name=ErrorMessages.REQUEST_FAILED, details=str(e))

    async def refresh_token(self, x_refresh_token: str, currency_code: str):
        logger.info(f"received refresh token request: {x_refresh_token}")
        try:
            response = supabase_client().auth.refresh_session(refresh_token=x_refresh_token)
            user_wallet = await self.create_wallet_if_not_exists(user_id=response.user.id, currency_code=currency_code)
            return ResponseHelper.success_data_response(
                DtoMapper.to_auth_response(supabase_response=response, user_wallet=user_wallet, currency=currency_code),
                0)
        except Exception as e:
            logger.error(f"exception on refresh token: {e}")
            raise CustomException(code=401, name=ErrorMessages.REQUEST_FAILED, details=str(e))

    def __is_user_banned(self, user_id: str) -> bool:
        return is_user_banned(user_id)

    def __generate_referral_code(self):
        code = uuid.uuid4().hex[:8].upper()
        while self.__user_repo.get_first_by(where={}, filters={"metadata ->> 'referral_code' ": code}) is not None:
            code = uuid.uuid4().hex[:8].upper()
        return code

    def __handle_email_login(self, login_request: LoginRequest, language: str = "en") -> Response[None]:
        user_exists: UserModel = self.__user_repo.get_first_by(
            where={"email": login_request.email})
        review = review_account()
        if review and login_request.email == review[0]:
            if not user_exists:
                supabase_client().auth.sign_up({
                    "email": login_request.email,
                    "password": review[2]
                })
            return ResponseHelper.success_response()

        if user_exists and self.__is_user_banned(user_exists.id):
            raise CustomException(code=403, name=ErrorMessages.USER_BANNED,
                                  details="This account has been banned.")

        referral_code = self.__generate_referral_code()
        logger.info(f"login request received: {login_request}")
        try:
            if user_exists:
                authenticate(email=login_request.email,
                             data={
                                 "display_email": login_request.email,
                                 "login_type": "email",
                                 "language": language
                             })
                return ResponseHelper.success_response()
            else:
                user = self.__user_repo.get_first_by(where={"email": login_request.email}, filters={
                    "metadata->>email": login_request.email})
                if user:
                    supabase_client().auth.admin.update_user_by_id(uid=user["id"], attributes={
                        "email": login_request.email,
                    })
                authenticate(email=login_request.email,
                             data={
                                 "referral_code": referral_code,
                                 "display_email": login_request.email,
                                 "should_notify": False,
                                 "login_type": "email",
                                 "language": language,
                                 "currency": get_env_or_tenant_setting("DEFAULT_CURRENCY", "USD"),
                             })
                return ResponseHelper.success_response()
        except Exception as e:
            error_message = str(e)
            if "you can only request this after" in error_message.lower():
                logger.warning(f"OTP request rate limited for email {login_request.email}: {error_message}")
                raise CustomException(code=429, name=ErrorMessages.OTP_REQUEST_TOO_FREQUENT,
                                      details="Too many login attempts. Please try again after some time.")
            else:
                logger.error(f"Exception on email login: {error_message}")
                raise CustomException(code=400, name=ErrorMessages.REQUEST_FAILED, details=error_message)

    async def __handle_phone_login(self, login_request: LoginRequest, language: str = "en") -> Response:
        old_user: UsersCopyModel = self.__user_repo.get_first_by(where={},
                                                                 filters={
                                                                     "metadata->>msisdn": login_request.phone})
        user_otp_language = language

        review = review_account()
        if (review and "phone" in get_config(ConfigKeysEnum.LOGIN_TYPE, "email")
                and login_request.email == review[0]):
            test_user: UsersCopyModel = self.__user_repo.get_first_by(
                where={"email": review[0]})
            if test_user:
                # Ensure the static test account always has the known password used at verify.
                supabase_client().auth.admin.update_user_by_id(
                    uid=test_user.id, attributes={"password": review[2]})
            else:
                supabase_client().auth.sign_up({
                    "email": login_request.email,
                    "password": review[2]
                })
            return ResponseHelper.success_response()
        # if old_user:
        #     login_request.email = old_user.email
        otp_expiration_time = int(get_config(ConfigKeysEnum.OTP_EXPIRATION_TIME, 5)) * 60
        user_email = login_request.email if login_request.email else f"{login_request.phone}_user@esim.com"
        user_exists: UsersCopyModel = self.__user_repo.get_first_by(where={"email": user_email})
        if user_exists:
            user_msisdn = user_exists.metadata.get("msisdn", None)
            if user_msisdn and user_msisdn != login_request.phone:
                raise CustomException(code=400, name=ErrorMessages.USER_WITH_EMAIL_ALREADY_EXISTS,
                                      details=f"User with email {login_request.email} already exists for another phone number")
            if self.__is_user_banned(user_exists.id):
                raise CustomException(code=403, name=ErrorMessages.USER_BANNED,
                                      details="This account has been banned.")
        otp = self.__user_otp_service.generate_otp(mobile=login_request.phone, email=user_email)
        if user_exists:
            logger.info(f"generating new otp for user: {user_email}")
            supabase_client().auth.admin.update_user_by_id(uid=user_exists.id, attributes={
                'user_metadata': {
                    "msisdn": login_request.phone,
                    "login_type": "phone"
                }
            })
            user_otp_language = lower(user_exists.metadata.get("language", "en"))
        else:
            user = supabase_client().auth.sign_up({
                "email": user_email,
                "password": generate_random_password(),
                "options": {
                    "data": {
                        "msisdn": login_request.phone,
                        "referral_code": self.__generate_referral_code(),
                        "login_type": "phone",
                        "should_notify": False,
                        "display_email": user_email,
                        "language": language,
                        "currency": get_env_or_tenant_setting("DEFAULT_CURRENCY", "USD"),
                    }
                }
            })
            logging.info(f"created new user: {user.user.id if user and user.user else None}")
        logger.info(f"sending otp to phone number {user_otp_language=} {login_request.phone=}")
        login_type = get_config(ConfigKeysEnum.LOGIN_TYPE, "email")
        if login_request.otp_channel is None:
            login_request.otp_channel = OtpChannelEnum.SMS if login_type in ["email_phone",
                                                                             "phone"] else OtpChannelEnum.EMAIL
        if login_request.otp_channel == OtpChannelEnum.SMS:
            await self.__dcb_service.send_otp(otp=otp, msisdn=login_request.phone, locale=user_otp_language)
        elif login_request.otp_channel == OtpChannelEnum.EMAIL:
            def task():
                self.__send_otp_email(otp=otp, email=user_email, locale=user_otp_language)

            self.__task_executor.add_task(task)
        else:
            logger.error(f"invalid otp channel: {login_request.otp_channel}")
            raise BadRequestException("Invalid OTP channel")
        return ResponseHelper.success_data_response(data={"otp_expiration": otp_expiration_time}, total_count=0)

    async def __handle_email_otp_verify(self, verify_otp_request: VerifyOtpRequest, device_id: str) -> Response[
        AuthResponseDTO]:
        logger.info(f"verify_otp email otp request received: {verify_otp_request.model_copy(update={'verification_pin': '******'})}")
        review = review_account()
        if review and verify_otp_request.user_email == review[0] and verify_otp_request.verification_pin == review[1]:
            response = supabase_client().auth.sign_in_with_password({
                "email": verify_otp_request.user_email,
                "password": review[2]
            })
            return ResponseHelper.success_data_response(DtoMapper.to_auth_response(response), 0)
        try:
            response = supabase_client().auth.verify_otp(
                {
                    "email": verify_otp_request.user_email,
                    "token": str(verify_otp_request.verification_pin),
                    "type": "email"
                }
            )
            self.__upsert_device(user_id=response.user.id, device_id=device_id, is_logged_in=True)
            user_wallet = await self.create_wallet_if_not_exists(user_id=response.user.id,
                                                                 currency_code=get_env_or_tenant_setting("DEFAULT_CURRENCY"))
            return ResponseHelper.success_data_response(
                DtoMapper.to_auth_response(supabase_response=response, user_wallet=user_wallet), 0)
        except Exception as e:
            logger.error(f"error while verifying email otp: {str(e)}")
            raise CustomException(code=400, name=ErrorMessages.VERIFY_FAILED, details=str(e))

    async def __handle_phone_otp_verify(self, verify_otp_request: VerifyOtpRequest, device_id: str) -> Response[
        AuthResponseDTO]:
        logger.info(f"verify_otp phone request received: {verify_otp_request.model_copy(update={'verification_pin': '******'})}")
        # Static test account: accept the review pin and return success immediately.
        # No Supabase sign-in, no OTP record, no normal validation, no OTP generation/SMS.
        review = review_account()
        if (review and verify_otp_request.user_email == review[0]
                and verify_otp_request.verification_pin == review[1]):
            response = supabase_client().auth.sign_in_with_password({
                "email": verify_otp_request.user_email,
                "password": review[2]
            })
            return ResponseHelper.success_data_response(DtoMapper.to_auth_response(response), 0)
        if not re.match(get_env_or_tenant_setting("PHONE_REGEX", DEFAULT_PHONE_REGEX), verify_otp_request.phone):
            raise CustomException(code=400, name=ErrorMessages.INVALID_PHONE_NUMBER,
                                  details="Invalid phone number")
        user = self.__user_repo.get_first_by(filters={"metadata ->> msisdn ": verify_otp_request.phone}, where={})
        if not user:
            raise CustomException(code=400, name=ErrorMessages.USER_NOT_FOUND,
                                  details=f"User {verify_otp_request.phone} not found")
        user_email = user.email
        self.__user_otp_service.verify_otp(otp=verify_otp_request.verification_pin,
                                           mobile=verify_otp_request.phone, email=user_email)

        response = self.__create_phone_user_session(user_id=user.id, email=user_email)
        self.__upsert_device(user_id=response.user.id, device_id=device_id, is_logged_in=True)
        user_wallet = await self.create_wallet_if_not_exists(user_id=response.user.id,
                                                             currency_code=get_env_or_tenant_setting("DEFAULT_CURRENCY"))
        return ResponseHelper.success_data_response(
            DtoMapper.to_auth_response(supabase_response=response, user_wallet=user_wallet), 0)

    @staticmethod
    def __create_phone_user_session(user_id: str, email: str) -> AuthResponse:
        """Mint a session for a phone user whose OTP was already verified, without any password.

        An admin magic link is generated (GoTrue does not send an email for admin links) and its
        token_hash is verified at once on a fresh client, so the user's session never lands on a
        client that is used for anything else. Never falls back to a password grant.
        """
        for attempt in range(1, MAX_SESSION_MINT_ATTEMPTS + 1):
            try:
                link = supabase_client().auth.admin.generate_link({"type": "magiclink", "email": email})
                token_hash = link.properties.hashed_token
                verification_type = link.properties.verification_type or "magiclink"
            except Exception as e:
                logger.error(f"phone sign-in: generate_link failed for user {user_id}: {type(e).__name__}")
                raise CustomException(code=500, name=ErrorMessages.VERIFY_FAILED, details="Could not create session")
            if not token_hash:
                logger.error(f"phone sign-in: generate_link returned no token for user {user_id}")
                raise CustomException(code=500, name=ErrorMessages.VERIFY_FAILED, details="Could not create session")
            try:
                response = supabase_client().auth.verify_otp({"token_hash": token_hash, "type": verification_type})
            except AuthApiError as e:
                if e.code in RETRYABLE_VERIFY_ERROR_CODES and attempt < MAX_SESSION_MINT_ATTEMPTS:
                    logger.warning(f"phone sign-in: token replaced by a concurrent sign-in for user {user_id}, "
                                   f"retrying ({attempt}/{MAX_SESSION_MINT_ATTEMPTS})")
                    continue
                logger.error(f"phone sign-in: verify failed for user {user_id}: {e.code} {e.status}")
                raise CustomException(code=500, name=ErrorMessages.VERIFY_FAILED, details="Could not create session")
            except Exception as e:
                logger.error(f"phone sign-in: verify failed for user {user_id}: {type(e).__name__}")
                raise CustomException(code=500, name=ErrorMessages.VERIFY_FAILED, details="Could not create session")
            if response.session is None or response.user is None or response.user.id != user_id:
                logger.error(f"phone sign-in: verify returned no session for user {user_id}")
                raise CustomException(code=500, name=ErrorMessages.VERIFY_FAILED, details="Could not create session")
            return response
        raise CustomException(code=500, name=ErrorMessages.VERIFY_FAILED, details="Could not create session")

    def __upsert_device(self, user_id: str, device_id: str, is_logged_in: bool = False):
        data = {
            "is_logged_in": is_logged_in,
            "device_id": device_id,
        }
        if user_id:
            data["user_id"] = user_id
        if is_logged_in:
            data["timestamp_login"] = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.%f')
        else:
            data["timestamp_logout"] = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.%f')
        self.__device_repo.upsert(data=data, on_conflict="device_id,user_id")

    def __send_otp_email(self, otp, email, locale):

        try:
            template = get_email_template(f"otp_email.htm")
            data = {
                "otp": otp,
                "base_url": get_config("BASE_URL", "http://localhost:8000"),
                "esim_name": get_config("ESIM_NAME", "Monty Esim"),
            }
            html_content = template.render(data=data)
            send_email(subject="Activate Your Esim", html_content=html_content,
                       recipients=email)
        except Exception as e:
            logger.error(f"Error loading email template: {e}")
            return False
