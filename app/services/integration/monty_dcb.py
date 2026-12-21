import os

import httpx
from loguru import logger

from app.config.constants import ErrorMessages
from app.config.helper import _env_mode
from app.exceptions import DCBException
from app.services.integration.dcb_service import DCBService


class MontyDCBService(DCBService):
    def __init__(self, base_url: str):
        super().__init__(send_otp_url=base_url, charge_url="", verify_otp_url="", api_key="")
        if _env_mode():
            self.__username = os.getenv("DCB_USERNAME", "")
            self.__password = os.getenv("DCB_PASSWORD", "")
            self.__sender_id = os.getenv("DCB_SENDER_ID", "")
            self.__data_coding = os.getenv("DCB_DATA_CODING", "0")
        else:
            # Multi-tenant mode: the current tenant's SMS account (secrets) and sender settings.
            from app.tenancy import current_tenant
            tenant = current_tenant()
            self.__username = tenant.optional_secret("DCB_USERNAME") or ""
            self.__password = tenant.optional_secret("DCB_PASSWORD") or ""
            self.__sender_id = tenant.setting("DCB_SENDER_ID", "")
            self.__data_coding = tenant.setting("DCB_DATA_CODING", "0")

    async def send_otp(self, msisdn: str, otp: str, locale: str = "en") -> bool:
        url = self.get_send_otp_url()
        logger.info(f"[MONTY] Sending OTP to {msisdn=} via {url=}")
        try:
            with httpx.Client() as client:
                body = {
                    "destination": msisdn,
                    "text": f"Your OTP code is {otp}",
                    "source": self.__sender_id,
                    "dataCoding": self.__data_coding
                }
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Username": self.__username,
                    "Password": self.__password
                }
                response = client.request(method="POST",
                                          url=url,
                                          headers=headers,
                                          json=body,
                                          timeout=120)
                json_response = response.json()
                if json_response["ErrorCode"] == 0 and json_response['ErrorDescription'] == 'Ok':
                    return True
                else:
                    logger.error(f"[MONTY] Failed to send OTP: {json_response}")
                    raise DCBException(
                        details=f"Failed to send OTP: {json_response['ErrorCode']} {json_response['ErrorDescription']}",
                        error=ErrorMessages.OTP_SEND_SMS_FAILED)
        except Exception as e:
            logger.error(f"Error sending OTP to {msisdn}: {e}")
            if isinstance(e, DCBException):
                raise e
            return False
