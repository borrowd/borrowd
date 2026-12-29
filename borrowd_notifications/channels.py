import json
import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from firebase_admin import App, credentials, initialize_app, messaging
from firebase_admin import exceptions as firebase_exceptions
from notifications.models import Notification
from pywebpush import (
    WebPushException,
    webpush,
)

from borrowd_notifications.exceptions import NativePushUnavailable
from borrowd_notifications.models import (
    ChannelType,
    ConversationNudge,
    DeviceToken,
    NotificationData,
    NotificationType,
    PushSubscription,
)

# pywebpush defaults to no timeout at all (an unresponsive push vendor would
# block the caller indefinitely), which on a 2-worker synchronous gunicorn
# deployment can tie up half of total request capacity for the duration.
_WEBPUSH_TIMEOUT_SECONDS = 5
# firebase-admin's default HTTP timeout is 120 seconds; bounded for the same reason.
_FCM_TIMEOUT_SECONDS = 5
_FIREBASE_APP_NAME = "borrowd"

# FCM errors that mean the token will never work (app uninstalled, token
# rotated, or issued by a different Firebase project), so the row is deleted.
# InvalidArgumentError isn't one: FCM returns it for a malformed token but also
# for a malformed message, and deleting on it would wipe every recipient's
# token if a message were ever invalid.
_STALE_FCM_TOKEN_ERRORS = (
    messaging.UnregisteredError,
    messaging.SenderIdMismatchError,
)

logger = logging.getLogger(__name__)


@dataclass
class _DeliveryOutcome:
    """Result of sending to one mechanism's targets.

    removed counts targets that were deleted as permanently gone; they aren't
    failures, since there's nothing left to deliver to. failed counts the
    remaining targets that didn't receive the message, and errors describes
    them (one entry can cover several targets that failed for the same reason).
    """

    removed: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class NotificationPayload:
    notification: Notification
    notification_type: NotificationType
    template_name: str
    data: NotificationData  # context data to fill the template

    @classmethod
    def from_notification(
        cls, notification: Notification, channels: set[ChannelType]
    ) -> "NotificationPayload":
        notification_type = NotificationType(notification.verb)
        context = NotificationType._get_template_context_for(notification)

        return cls(
            notification=notification,
            notification_type=notification_type,
            template_name=str(notification_type),
            data=NotificationData.create(context, channels),
        )


class NotificationStrategy(ABC):
    @abstractmethod
    def send(self, notification_info: NotificationPayload) -> None:
        pass


class EmailNotificationStrategy(NotificationStrategy):
    @staticmethod
    def _template_context(payload: NotificationPayload) -> dict[str, Any]:
        """The payload's context, plus the values only emails need.

        `payload.data.context` is saved on the notification, so these are
        added to a copy to avoid storing private messages a second time.
        """
        context = {
            **payload.data.context,
            "logo_url": settings.BASE_URL.rstrip("/") + static("email/logo.png"),
            "notification_settings_url": settings.BASE_URL.rstrip("/")
            + reverse("notification-preferences"),
        }
        target = payload.notification.target
        if payload.notification_type is NotificationType.NEW_MESSAGE and isinstance(
            target, ConversationNudge
        ):
            context["message_body"] = target.latest_message.body
        return context

    def send(self, payload: NotificationPayload) -> None:
        """Send an email notification."""

        try:
            context = self._template_context(payload)
            text_message = render_to_string(
                f"notifications/messages/{payload.template_name}.txt",
                context,
            )
            html_message = render_to_string(
                f"notifications/messages/{payload.template_name}.html",
                context,
            )

            self._send_email(
                payload.notification.recipient.email,
                payload.notification.description,
                text=text_message,
                html=html_message,
            )
            payload.notification.emailed = True
            payload.data._success(channel=ChannelType.EMAIL)
        except Exception as e:
            payload.notification.emailed = False
            payload.data._error(channel=ChannelType.EMAIL, error=str(e))
            raise

    def _send_email(self, to_email: str, subject: str, text: str, html: str) -> None:
        if "@" not in to_email:
            raise ValueError("Invalid email address")
        send_mail(
            subject,
            message=text,
            html_message=html,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to_email],
            fail_silently=False,
        )


class AppNotificationStrategy(NotificationStrategy):
    def send(self, payload: NotificationPayload) -> None:
        try:
            # TODO: Migration to a push-based channel for real-time updates
            # use sse/websocket channel

            payload.data._success(channel=ChannelType.APP)
        except Exception as e:
            payload.data._error(channel=ChannelType.APP, error=str(e))
            raise


class PUSHNotificationStrategy(NotificationStrategy):
    """
    Delivers the PUSH channel through two mechanisms behind the one push_enabled
    preference: Web Push (VAPID) to the user's browsers, and Firebase Cloud
    Messaging to the user's native app installs. Each mechanism is skipped on its
    own when its credentials aren't configured.
    """

    def send(self, payload: NotificationPayload) -> None:
        recipient = payload.notification.recipient
        subscriptions = list(PushSubscription.objects.filter(user=recipient))
        devices = list(DeviceToken.objects.filter(user=recipient))
        if not subscriptions and not devices:
            payload.data._not_subscribed(channel=ChannelType.PUSH)
            return

        title, body, url = self._build_message(payload)

        attempts = 0
        failed = 0
        errors: list[str] = []
        unconfigured: list[str] = []
        outcomes: list[_DeliveryOutcome] = []

        if subscriptions:
            if settings.VAPID_PRIVATE_KEY and settings.VAPID_PUBLIC_KEY:
                attempts += len(subscriptions)
                outcomes.append(self._send_web_push(subscriptions, title, body, url))
            else:
                unconfigured.append("VAPID keys not configured")

        if devices:
            try:
                firebase_app = _get_firebase_app()
            except NativePushUnavailable as exc:
                unconfigured.append(str(exc))
            else:
                attempts += len(devices)
                outcomes.append(
                    self._send_native_push(devices, title, body, url, firebase_app)
                )

        for outcome in outcomes:
            attempts -= outcome.removed
            failed += outcome.failed
            errors += outcome.errors

        for message in unconfigured:
            # Guard required for channels needing external credentials — see the
            # "To add a new channel" checklist on NotificationPreference. An
            # unconfigured deployment logs a warning and records the reason
            # instead of calling the vendor and raising (plus a Sentry event)
            # for every notification.
            logger.warning("PUSH channel skipped a delivery mechanism: %s.", message)

        if attempts == 0:
            if outcomes and not unconfigured:
                # Every target turned out to be permanently gone and was removed:
                # nothing failed, the user just has nowhere left to deliver to.
                payload.data._not_subscribed(channel=ChannelType.PUSH)
            else:
                payload.data._error(
                    channel=ChannelType.PUSH, error="; ".join(unconfigured)
                )
            return

        if failed == attempts:
            error_message = "; ".join(errors)
            payload.data._error(channel=ChannelType.PUSH, error=error_message)
            raise RuntimeError(
                f"Push delivery failed for {failed} of {attempts} "
                f"target(s): {error_message}"
            )

        partial_errors = unconfigured + errors
        payload.data._success(
            channel=ChannelType.PUSH, partial_errors=partial_errors or None
        )

    @staticmethod
    def _build_message(payload: NotificationPayload) -> tuple[str, str, str]:
        context = payload.data.context
        try:
            body = payload.notification_type.message_template.format(**context)
        except KeyError:
            body = payload.notification.description or str(payload.notification_type)

        base_url = settings.BASE_URL.rstrip("/")
        url = (
            context.get("respond_url")
            or context.get("item_url")
            or context.get("group_url")
            or context.get("requests_url")
            or context.get("create_group_url")
            or context.get("profile_url")
            or context.get("invite_url")
            or context.get("add_item_url")
            or f"{base_url}/notifications/"
        )
        return "Borrow'd", body, url

    @staticmethod
    def _send_web_push(
        subscriptions: list[PushSubscription], title: str, body: str, url: str
    ) -> _DeliveryOutcome:
        """Sends to each browser subscription, deleting ones the vendor says are gone."""
        push_data = json.dumps(
            {
                "title": title,
                "body": body,
                # Push payloads are delivered by the vendor's push service, not the
                # browser, so this must be absolute rather than the relative path
                # `static()` returns on its own. Safari doesn't support this field.
                "icon": settings.BASE_URL.rstrip("/") + static("icon.svg"),
                "url": url,
            }
        )

        outcome = _DeliveryOutcome()
        for sub in subscriptions:
            try:
                webpush(
                    subscription_info={
                        "endpoint": sub.endpoint,
                        "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                    },
                    data=push_data,
                    vapid_private_key=settings.VAPID_PRIVATE_KEY,
                    vapid_claims={"sub": f"mailto:{settings.VAPID_ADMIN_EMAIL}"},
                    timeout=_WEBPUSH_TIMEOUT_SECONDS,
                )
            except WebPushException as exc:
                if exc.response is not None and exc.response.status_code in (404, 410):
                    sub.delete()
                    outcome.removed += 1
                else:
                    outcome.failed += 1
                    outcome.errors.append(str(exc))
            except Exception as exc:
                outcome.failed += 1
                outcome.errors.append(str(exc))
        return outcome

    @staticmethod
    def _send_native_push(
        devices: list[DeviceToken], title: str, body: str, url: str, app: App
    ) -> _DeliveryOutcome:
        """Sends to each app install through FCM, deleting tokens FCM says are gone."""
        messages = [
            messaging.Message(
                token=device.token,
                notification=messaging.Notification(title=title, body=body),
                # The app opens this URL in its WebView when the notification is tapped.
                data={"url": url},
            )
            for device in devices
        ]
        try:
            response = messaging.send_each(messages, app=app)
        except Exception as exc:
            return _DeliveryOutcome(failed=len(devices), errors=[str(exc)])

        outcome = _DeliveryOutcome()
        for device, result in zip(devices, response.responses, strict=True):
            if result.success:
                continue
            if isinstance(result.exception, _STALE_FCM_TOKEN_ERRORS):
                device.delete()
                outcome.removed += 1
                continue
            if isinstance(result.exception, firebase_exceptions.InvalidArgumentError):
                logger.warning(
                    "FCM rejected a push as invalid; keeping the token (pk=%s): %s",
                    device.pk,
                    result.exception,
                )
            outcome.failed += 1
            outcome.errors.append(str(result.exception))
        return outcome


class _FirebaseState:
    """Firebase setup for this process, done once on first use."""

    lock = threading.Lock()
    app: App | None = None
    setup_failed = False


def _get_firebase_app() -> App:
    """
    Returns the Firebase app, setting it up from settings on first use.

    Raises NativePushUnavailable when no credentials are set, or when they're
    set but unusable. Unusable credentials are logged once (reaching Sentry)
    and not retried until the process restarts, so a bad key doesn't raise for
    every notification.
    """
    if not settings.FIREBASE_CREDENTIALS_JSON:
        raise NativePushUnavailable("Firebase credentials not configured")

    with _FirebaseState.lock:
        if _FirebaseState.app is None and not _FirebaseState.setup_failed:
            try:
                credential = credentials.Certificate(
                    json.loads(settings.FIREBASE_CREDENTIALS_JSON)
                )
                _FirebaseState.app = initialize_app(
                    credential,
                    options={"httpTimeout": _FCM_TIMEOUT_SECONDS},
                    name=_FIREBASE_APP_NAME,
                )
            except Exception:
                _FirebaseState.setup_failed = True
                logger.exception(
                    "FIREBASE_CREDENTIALS_JSON is set but can't be used; native "
                    "push is off until the server restarts."
                )

        if _FirebaseState.app is None:
            raise NativePushUnavailable("Firebase credentials invalid")
        return _FirebaseState.app
