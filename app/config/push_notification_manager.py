import base64
import json
import os
from typing import List, Dict, Optional, Union

import firebase_admin
from firebase_admin import messaging, credentials
from firebase_admin.exceptions import InvalidArgumentError
from loguru import logger

from app.config.helper import _env_mode
from app.config.notification_types import NotificationContent
from app.models.notification import NotificationModel
from app.repo.device_repo import DeviceRepo
from app.repo.notification_repo import NotificationRepo

# Multi-tenant mode: each tenant has its own Firebase project. Its service-account JSON is the tenant secret
# FCM_BASE_64 (base64, same format as the env variable today), decoded in memory (never written to a file) into a
# named firebase app (name = tenant GUID). Single-tenant (env) mode: the default app, exactly as before.
FCM_SECRET_KEY = "FCM_BASE_64"
TENANT_FIREBASE_RESOURCE = "firebase_app"


def _new_tenant_firebase_app(tenant) -> firebase_admin.App:
    """The tenant's named firebase app, built from its FCM_BASE_64 secret in memory. An app left under the same
    name (built for an older settings version, or before reset_tenant_resources) is deleted and replaced.
    Errors name the key and tenant, never a value."""
    raw = tenant.secret(FCM_SECRET_KEY)  # MissingSecretError naming the key and tenant
    try:
        service_account = json.loads(base64.b64decode(raw))
    except Exception:
        raise ValueError(f"{FCM_SECRET_KEY} of tenant {tenant.guid} is not base64-encoded JSON") from None
    cred = credentials.Certificate(service_account)
    name = tenant.guid
    try:
        old_app = firebase_admin.get_app(name)
    except ValueError:
        old_app = None
    if old_app is not None:
        firebase_admin.delete_app(old_app)
    app = firebase_admin.initialize_app(cred, name=name)
    logger.info(f"Firebase app initialized for tenant {tenant.guid}.")
    return app


def tenant_firebase_app() -> Optional[firebase_admin.App]:
    """The firebase app messaging calls must use: None (= the default app) in single-tenant mode, the current
    tenant's named app in multi-tenant mode (NoTenantError when no tenant is set)."""
    if _env_mode():
        return None
    from app.tenancy import tenant_resource
    return tenant_resource(TENANT_FIREBASE_RESOURCE, _new_tenant_firebase_app)


def _app_kwargs() -> dict:
    """Keyword arguments for firebase messaging calls: none in single-tenant mode (the default app, calls exactly
    as before), app=<the tenant's app> in multi-tenant mode."""
    app = tenant_firebase_app()
    return {} if app is None else {"app": app}


def initialize_firebase():
    """
    Initialize Firebase Admin SDK with credentials
    """
    if not _env_mode():
        # Multi-tenant mode: no default app and no shared credentials file; each tenant's app is built on first use
        # (tenant_firebase_app).
        return
    try:
        fcm_base_64 = os.getenv("FCM_BASE_64")
        if fcm_base_64:
            config_json = base64.b64decode(fcm_base_64)
            path = "esim-app.json"
            with open(path, "w") as f:
                f.write(config_json.decode())

        fcm_config = os.getenv("FCM_CONFIG_FILE", "esim-app.json")

        if not firebase_admin._apps:
            cred = credentials.Certificate(fcm_config)
            firebase_admin.initialize_app(credential=cred)
            logger.info("Firebase default app initialized successfully.")
        else:
            logger.info("Firebase already initialized.")
    except Exception as e:
        logger.error(f"Failed to initialize Firebase: {e}")
        raise


class FCMService:
    """
    A service class for handling Firebase Cloud Messaging (FCM) notifications.
    Includes advanced features like batch messaging, topic management, and message scheduling.
    """
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(FCMService, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if not hasattr(self, '_initialized') or not self._initialized:
            if not _env_mode():
                # Multi-tenant mode: no tenant at import time; the repos and the firebase app are the current
                # tenant's, resolved on each call.
                self._initialized = True
                self.__notification_repo = None
                self.__device_repo = None
                return
            initialize_firebase()
            self._initialized = True
            self.__notification_repo = NotificationRepo()
            self.__device_repo = DeviceRepo()

    def _devices(self) -> DeviceRepo:
        """Single-tenant mode: the repo built once (as before). Multi-tenant mode: a repo on the current tenant's
        database, never one built for another tenant."""
        if not _env_mode():
            return DeviceRepo()
        if self.__device_repo is None:
            self.__device_repo = DeviceRepo()
        return self.__device_repo

    def _notifications(self) -> NotificationRepo:
        """Like _devices, for the notification repo."""
        if not _env_mode():
            return NotificationRepo()
        if self.__notification_repo is None:
            self.__notification_repo = NotificationRepo()
        return self.__notification_repo

    def get_user_fcm_tokens(self, user_id: str) -> List[str]:
        """
        Retrieves FCM tokens from the logged-in user devices.
        :param user_id: User ID.
        :return: List of FCM tokens.
        """
        devices = self._devices().list(where={"user_id": user_id, "is_logged_in": True})
        return [device.fcm_token for device in devices if device.fcm_token is not None]

    def get_device_fcm_token(self, device_id: str) -> List[str]:
        """
        Retrieves FCM tokens from the logged-in user devices.
        :param device_id: Device Id
        :return: List of FCM tokens.
        """
        devices = self._devices().list(where={"device_id": device_id})
        return [device.fcm_token for device in devices if device.fcm_token is not None]

    def get_device_user_id(self, device_id: str) -> str:
        devices = self._devices().list(where={"device_id": device_id, "is_logged_in": True})
        if len(devices) > 0:
            return devices[0].user_id
        return ""

    def send_notification_to_user_from_template(self, content_template: NotificationContent, user_id: str) -> List[str]:
        """Send notification using a registered template."""
        notification = content_template

        if not notification:
            raise ValueError(f"Template {notification} not found")

        if notification.is_silent:
            return self.send_data_message_to_user(user_id, notification.data)
        notification_data = NotificationModel.model_validate({
            "user_id": user_id,
            "title": notification.title,
            "content": notification.message,
            "status": False,
            "data": json.dumps(notification.data),
            "image_url": ""
        }).model_dump(exclude={"id", "created_at", "updated_at"})
        self._notifications().create(notification_data)

        return self.send_notification_to_user(user_id, notification.title, notification.message, None,
                                              notification.data)

    def send_notification_to_device_from_template(self, content_template: NotificationContent, device_id: str) -> List[
        str]:
        """Send notification using a registered template."""
        notification = content_template

        if not notification:
            raise ValueError(f"Template {notification} not found")

        if notification.is_silent:
            return self.send_data_message_to_device(device_id, notification.data)

        notification_data = NotificationModel.model_validate({
            "user_id": self.get_device_user_id(device_id),
            "title": notification.title,
            "content": notification.message,
            "status": False,
            "data": json.dumps(notification.data),
            "image_url": ""
        }).model_dump(exclude={"id", "created_at", "updated_at"})
        self._notifications().create(notification_data)

        return self.send_notification_to_device(device_id, notification.title, notification.message, None,
                                                notification.data)

    def send_notification_to_user(self, user_id: str, title: str, body: str,
                                  image: Optional[str] = None,
                                  data: Optional[Dict[str, str]] = None) -> List[str] | None:
        """
        Sends a rich push notification to all logged-in devices of a user.
        :param user_id: User ID.
        :param title: Notification title.
        :param body: Notification body.
        :param image: Optional URL for notification image.
        :param data: Optional data payload to include with notification.
        :return: List of responses.
        """
        tokens = self.get_user_fcm_tokens(user_id)
        if not tokens:
            logger.warning(f"No FCM tokens found for user_id: {user_id}")
            return []

        try:
            self.send_multicast_notification(tokens=tokens, title=title, body=body, image=image, data=data)
            return None
        except Exception as e:
            logger.error(f"Error sending notifications: {e}")
            return [str(e)]

    def send_notification_to_device(self, device_id: str, title: str, body: str,
                                    image: Optional[str] = None,
                                    data: Optional[Dict[str, str]] = None) -> List[str] | None:
        """
        Sends a rich push notification to all logged-in devices of a user.
        :param device_id: Device ID.
        :param title: Notification title.
        :param body: Notification body.
        :param image: Optional URL for notification image.
        :param data: Optional data payload to include with notification.
        :return: List of responses.
        """
        tokens = self.get_device_fcm_token(device_id)
        if not tokens:
            logger.warning(f"No FCM tokens found for device_id: {device_id}")
            return []

        try:
            self.send_multicast_notification(tokens=tokens, title=title, body=body, image=image, data=data)
            return None
        except Exception as e:
            logger.error(f"Error sending notifications: {e}")
            return [str(e)]

    def send_data_message_to_user(self, user_id: str, data: dict) -> List[str] | None:
        """
        Sends a data message (silent notification) to all logged-in devices of a user.
        :param user_id: User ID.
        :param data: Dictionary containing the data payload.
        :return: List of responses.
        """
        tokens = self.get_user_fcm_tokens(user_id)
        if not tokens:
            logger.warning(f"No FCM tokens found for user_id: {user_id}")
            return []

        try:
            self.send_multicast_notification(tokens=tokens, title="", body="", image=None, data=data, is_silent=True)
            return None
        except Exception as e:
            logger.error(f"Error sending data messages: {e}")
            return [str(e)]

    def send_data_message_to_device(self, device_id: str, data: dict) -> List[str] | None:
        """
        Sends a data message (silent notification) to all logged-in devices of a user.
        :param device_id: User ID.
        :param data: Dictionary containing the data payload.
        :return: List of responses.
        """
        tokens = self.get_device_fcm_token(device_id)
        if not tokens:
            logger.warning(f"No FCM tokens found for user_id: {device_id}")
            return []

        try:
            self.send_multicast_notification(tokens=tokens, title="", body="", image=None, data=data, is_silent=True)
            return None
        except Exception as e:
            logger.error(f"Error sending data messages: {e}")
            return [str(e)]

    def send_multicast_notification(self, tokens: List[str], title: str, body: str,
                                    image: Optional[str] = None,
                                    data: Optional[Dict[str, str]] = None,
                                    is_silent: bool = False) -> messaging.BatchResponse | None:
        """
        Sends a notification to multiple devices efficiently using FCM's multicast messaging.
        :param tokens: List of FCM tokens.
        :param title: Notification title.
        :param body: Notification body.
        :param image: Optional URL for notification image.
        :param data: Optional data payload.
        :param is_silent: Optional flag to indicate if notification is silent.
        :return: BatchResponse containing the results.
        """
        if not tokens:
            logger.warning("No tokens provided for multicast notification")
            return None
        try:
            notification = messaging.Notification(
                title=title,
                body=body,
                image=image
            )
            message = messaging.MulticastMessage(
                notification=notification,
                data=data or {},
                tokens=tokens,
            )
            if is_silent:
                message.notification = None

            batch_response = messaging.send_each_for_multicast(message, **_app_kwargs())
            logger.info(f"Multicast sent. Success: {batch_response.success_count}/{len(tokens)}")
            return batch_response
        except Exception as e:
            logger.error(f"Error sending multicast: {e}")
            raise

    def send_topic_notification(self, topic: str, title: str, body: str,
                                image: Optional[str] = None,
                                data: Optional[Dict[str, str]] = None) -> str:
        """
        Sends a notification to all users subscribed to a specific topic.
        :param topic: Topic name.
        :param title: Notification title.
        :param body: Notification body.
        :param image: Optional URL for notification image.
        :param data: Optional data payload.
        :return: Message ID if successful.
        """
        try:
            notification = messaging.Notification(
                title=title,
                body=body,
                image=image
            )

            message = messaging.Message(
                notification=notification,
                data=data or {},
                topic=topic,
            )

            response = messaging.send(message, **_app_kwargs())
            logger.info(f"Topic notification sent successfully: {response}")
            return response
        except Exception as e:
            logger.error(f"Error sending topic notification: {e}")
            raise

    def subscribe_to_topic(self, tokens: Union[str, List[str]], topic: str) -> messaging.TopicManagementResponse:
        """
        Subscribes one or more devices to a topic.
        :param tokens: Single token or list of FCM tokens.
        :param topic: Topic name to subscribe to.
        :return: TopicManagementResponse containing results.
        """
        try:
            tokens_list = [tokens] if isinstance(tokens, str) else tokens
            response = messaging.subscribe_to_topic(tokens_list, topic, **_app_kwargs())
            logger.info(f"Topic subscription successful. Success: {response.success_count}/{len(tokens_list)}")
            return response
        except Exception as e:
            logger.error(f"Error subscribing to topic: {e}")
            raise

    def unsubscribe_from_topic(self, tokens: Union[str, List[str]], topic: str) -> messaging.TopicManagementResponse:
        """
        Unsubscribes one or more devices from a topic.
        :param tokens: Single token or list of FCM tokens.
        :param topic: Topic name to unsubscribe from.
        :return: TopicManagementResponse containing results.
        """
        try:
            tokens_list = [tokens] if isinstance(tokens, str) else tokens
            response = messaging.unsubscribe_from_topic(tokens_list, topic, **_app_kwargs())
            logger.info(f"Topic unsubscription successful. Success: {response.success_count}/{len(tokens_list)}")
            return response
        except Exception as e:
            logger.error(f"Error unsubscribing from topic: {e}")
            raise

    def validate_token(self, token: str) -> bool:
        """
        Validates if an FCM token is still valid by attempting to send a dummy message.
        :param token: FCM token to validate.
        :return: Boolean indicating if token is valid.
        """
        try:
            # Create a minimal message just to test token validity
            message = messaging.Message(
                data={'validate': 'true'},
                token=token
            )
            messaging.send(message, **_app_kwargs())
            return True
        except InvalidArgumentError as e:
            logger.warning(f"Invalid token format: {token}")
            return False
        except messaging.UnregisteredError as e:
            logger.warning(f"Token no longer valid: {token}")
            return False
        except Exception as e:
            logger.error(f"Error validating token: {e}")
            return False


fcm_service = FCMService()
initialize_firebase()
