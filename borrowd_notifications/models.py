from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.conf import settings
from django.db import models
from django.db.models import (
    CASCADE,
    ForeignKey,
    Model,
    TextChoices,
)
from django.urls import reverse

# from .base.models import AbstractNotification
from notifications.models import Notification

from borrowd_badges.models import UserBadge
from borrowd_community_requests.models import CommunityRequest
from borrowd_groups.models import BorrowdGroup, Membership
from borrowd_items.models import (
    AvailabilitySubscription,
    Item,
    Transaction,
    TransactionStatus,
)
from borrowd_users.models import BorrowdUser

"""
    To add a new notification type:
        1. Add a stable database key to NotificationType. Changing a key later
           requires a data migration for notifications and preferences.
        2. Add its in-app message template to _MESSAGE_TEMPLATES and add the
           required values to NotificationType._get_template_context_for().
        3. Emit it with notify.send(). The description passed there is the email
           subject line. Emitters live in borrowd_notifications/signals.py,
           borrowd_notifications/message_notifications.py,
           borrowd_notifications/services.py, borrowd_groups/signals.py, and
           borrowd_users/services.py.
        4. Add matching email body templates at
           templates/notifications/messages/<notification_type>.html and .txt.
           The filename is the lowercase NotificationType member name. Types in
           NotificationType.email_excluded_types() don't need them.
        5. Add the type and its inbox title to one category in
           NOTIFICATION_CATEGORIES in borrowd_notifications/preferences.py, and
           extend that category's "included" list if the type isn't covered.
        6. If users must not disable the notification, add it to
           NotificationType.mandatory_types().
        7. Create a migration that adds the field choice and seeds a preference
           row for existing users.
        8. Add tests for the emitter, in-app copy, email subject and body, and
           preference behavior.

    User-facing notification copy lives in:
        - In-app messages: _MESSAGE_TEMPLATES in this module.
        - Email subjects: notify.send(description=...) at the emitter.
        - Email bodies: templates/notifications/messages/*.html and *.txt.
        - Inbox titles and preference-page rows: NOTIFICATION_CATEGORIES in
          preferences.py.
"""


class NotificationType(models.TextChoices):
    """Notification types emitted by the application.

    Enum values are persisted as database keys. Renaming a value requires a data
    migration for notifications and notification preferences.
    """

    # Lending lifecycle
    ITEM_REQUESTED = "ITEM_REQUESTED"
    ITEM_REQUEST_ACCEPTED = "ITEM_REQUEST_ACCEPTED"
    ITEM_REQUEST_DENIED = "ITEM_REQUEST_DENIED"
    COLLECTION_ASSERTED = "COLLECTION_ASSERTED"
    COLLECTION_CONFIRMED = "COLLECTION_CONFIRMED"
    RETURN_ASSERTED = "RETURN_ASSERTED"
    RETURN_CONFIRMED = "RETURN_CONFIRMED"

    # Item availability
    ITEM_NOTIFY_WHEN_AVAILABLE = "ITEM_NOTIFY_WHEN_AVAILABLE"
    ITEM_SUBSCRIPTION = "ITEM_SUBSCRIPTION"
    ITEM_RETURN_REQUESTED = "ITEM_RETURN_REQUESTED"
    ITEM_DISPUTED = "ITEM_DISPUTED"

    # Group & membership
    GROUP_MEMBER_JOINED = "GROUP_MEMBER_JOINED"
    GROUP_NEEDS_MODERATOR = "GROUP_NEEDS_MODERATOR"
    MEMBERSHIP_PENDING = "MEMBERSHIP_PENDING"
    MEMBERSHIP_APPROVED = "MEMBERSHIP_APPROVED"

    # Community wishlist
    COMMUNITY_REQUEST_POSTED = "COMMUNITY_REQUEST_POSTED"
    COMMUNITY_REQUEST_FULFILLED = "COMMUNITY_REQUEST_FULFILLED"

    REQUEST_CANCELLED_BORROWER_LEFT = "REQUEST_CANCELLED_BORROWER_LEFT"
    REQUEST_CANCELLED_OWNER_LEFT = "REQUEST_CANCELLED_OWNER_LEFT"
    LOAN_ENDED_OWNER_LEFT = "LOAN_ENDED_OWNER_LEFT"

    # Messaging
    NEW_MESSAGE = "NEW_MESSAGE"

    # Onboarding
    ITEM_ADDED_NEEDS_GROUP = "ITEM_ADDED_NEEDS_GROUP"
    GROUP_CREATED_NEEDS_PHOTO = "GROUP_CREATED_NEEDS_PHOTO"
    PHOTO_ADDED_NEEDS_INVITES = "PHOTO_ADDED_NEEDS_INVITES"
    GROUP_JOINED_NEEDS_ITEM = "GROUP_JOINED_NEEDS_ITEM"

    # Ownership transfer / giveaway
    GIVEAWAY_OFFER_SENT = "GIVEAWAY_OFFER_SENT"
    GIVEAWAY_ACCEPTED = "GIVEAWAY_ACCEPTED"
    GIVEAWAY_DECLINED = "GIVEAWAY_DECLINED"
    GIVEAWAY_REQUEST_RECEIVED = "GIVEAWAY_REQUEST_RECEIVED"
    GIVEAWAY_REQUEST_APPROVED = "GIVEAWAY_REQUEST_APPROVED"
    GIVEAWAY_REQUEST_DECLINED = "GIVEAWAY_REQUEST_DECLINED"
    GIVEAWAY_COMPLETED = "GIVEAWAY_COMPLETED"

    # Badges
    BADGE_EARNED = "BADGE_EARNED"

    @classmethod
    def mandatory_types(cls) -> "frozenset[NotificationType]":
        return frozenset(
            {
                cls.ITEM_REQUESTED,
                cls.COLLECTION_ASSERTED,
                cls.RETURN_ASSERTED,
                cls.MEMBERSHIP_PENDING,
                cls.ITEM_RETURN_REQUESTED,
                cls.GIVEAWAY_OFFER_SENT,
                cls.GIVEAWAY_REQUEST_RECEIVED,
            }
        )

    @classmethod
    def email_excluded_types(cls) -> "frozenset[NotificationType]":
        """Types that never go out over email, regardless of the user's
        preference — the onboarding nudges and badge awards are not the
        kind of thing worth an email alert.
        """
        return _EMAIL_EXCLUDED_TYPES

    def __str__(self) -> str:
        return self.name.lower()

    @property
    def message_template(self) -> str:
        return _MESSAGE_TEMPLATES[self]

    # TODO simplify the logic to make it cleaner.
    @staticmethod
    def _get_template_context_for(notification: Notification) -> dict[str, Any]:
        """Extract context from the notification's action_object."""

        context = {}
        if notification.verb == NotificationType.NEW_MESSAGE.value and isinstance(
            notification.target, ConversationNudge
        ):
            thread = notification.target.thread
            item = thread.item
            return {
                "recipient_name": notification.recipient.first_name,
                "sender_name": notification.actor.first_name,
                "item_name": item.name if item is not None else "an item",
                "conversation_url": settings.BASE_URL.rstrip("/")
                + reverse("chat-thread-detail", args=[thread.pk]),
            }
        if (
            notification.verb == NotificationType.ITEM_ADDED_NEEDS_GROUP.value
            and isinstance(notification.target, Item)
        ):
            return {
                "item_name": notification.target.name,
                "create_group_url": settings.BASE_URL
                + reverse("borrowd_groups:group-create"),
            }
        if notification.verb in (
            NotificationType.REQUEST_CANCELLED_BORROWER_LEFT.value,
            NotificationType.REQUEST_CANCELLED_OWNER_LEFT.value,
            NotificationType.LOAN_ENDED_OWNER_LEFT.value,
        ) and isinstance(notification.target, Transaction):
            return {
                "recipient_name": notification.recipient.first_name,
                "item_name": notification.target.item.name,
                "actor_name": notification.actor.first_name,
            }
        # Giveaway context is keyed off the verb because the decline transition
        # lands back on COLLECTED, which would otherwise match that status case.
        if notification.verb in (
            NotificationType.GIVEAWAY_OFFER_SENT.value,
            NotificationType.GIVEAWAY_ACCEPTED.value,
            NotificationType.GIVEAWAY_DECLINED.value,
            NotificationType.GIVEAWAY_REQUEST_RECEIVED.value,
            NotificationType.GIVEAWAY_REQUEST_APPROVED.value,
            NotificationType.GIVEAWAY_REQUEST_DECLINED.value,
            NotificationType.GIVEAWAY_COMPLETED.value,
        ) and isinstance(notification.target, Transaction):
            giveaway: Transaction = notification.target
            giveaway_context = {
                "recipient_name": notification.recipient.first_name,
                "receiver_name": giveaway.party2.first_name,
                "item_name": giveaway.item.name,
                "item_url": settings.BASE_URL
                + reverse("item-detail", args=[giveaway.item.pk]),
            }
            # A declined requester isn't entitled to the gifter's name.
            if notification.verb != NotificationType.GIVEAWAY_REQUEST_DECLINED.value:
                giveaway_context["gifter_name"] = giveaway.party1.first_name
            return giveaway_context
        if isinstance(notification.target, Transaction):
            transaction: Transaction = notification.target
            match transaction.status:
                case TransactionStatus.REQUESTED:
                    context.update(
                        {
                            "requester_name": transaction.party2.first_name,
                            "item_name": transaction.item.name,
                            "item_owner_name": transaction.party1.first_name,
                            "respond_url": settings.BASE_URL
                            + reverse("item-detail", args=[transaction.item.pk]),
                        }
                    )
                case TransactionStatus.ACCEPTED:
                    context.update(
                        {
                            "requester_name": transaction.party2.first_name,
                            "item_name": transaction.item.name,
                            "item_owner_name": transaction.party1.first_name,
                            "item_owner_email": transaction.party1.email,
                        }
                    )
                case TransactionStatus.REJECTED:
                    # No item_owner_name here: a rejected requester isn't
                    # entitled to the owner's name, and the message template
                    # for this status doesn't display one.
                    context.update(
                        {
                            "requester_name": transaction.party2.first_name,
                            "item_name": transaction.item.name,
                        }
                    )
                case (
                    TransactionStatus.COLLECTION_ASSERTED
                    | TransactionStatus.RETURN_ASSERTED
                ):
                    context.update(
                        {
                            "requester_name": notification.actor.first_name,
                            "item_name": transaction.item.name,
                            "item_owner_name": notification.recipient.first_name,
                        }
                    )
                case TransactionStatus.COLLECTED:
                    context.update(
                        {
                            "requester_name": notification.recipient.first_name,
                            "item_name": transaction.item.name,
                            "item_owner_name": notification.actor.first_name,
                        }
                    )
                case TransactionStatus.RETURNED:
                    context.update(
                        {
                            "requester_name": notification.recipient.first_name,
                            "item_name": transaction.item.name,
                            "item_owner_name": notification.actor.first_name,
                        }
                    )
                case TransactionStatus.RETURN_REQUESTED:
                    context.update(
                        {
                            "borrower_name": transaction.party2.first_name,
                            "owner_name": transaction.party1.first_name,
                            "item_name": transaction.item.name,
                            "inventory_url": settings.BASE_URL
                            + reverse("profile-inventory"),
                        }
                    )
                case TransactionStatus.DISPUTED:
                    context.update(
                        {
                            "recipient_name": notification.recipient.first_name,
                            "item_name": transaction.item.name,
                            "dispute_raiser_name": notification.actor.first_name,
                        }
                    )
        elif isinstance(notification.target, BorrowdGroup):
            if notification.verb == NotificationType.GROUP_NEEDS_MODERATOR.value:
                context.update(
                    {
                        "group_member_name": notification.recipient.first_name,
                        "group_name": notification.target.name,
                        "actor_name": notification.actor.first_name,
                        "group_url": settings.BASE_URL
                        + reverse(
                            "borrowd_groups:group-detail", args=[notification.target.pk]
                        ),
                    }
                )
            elif notification.verb == NotificationType.COMMUNITY_REQUEST_POSTED.value:
                community_request: CommunityRequest = notification.action_object
                context.update(
                    {
                        "group_name": notification.target.name,
                        "item_name": community_request.item_name,
                        "requester_name": community_request.requester.first_name,
                        "requests_url": settings.BASE_URL
                        + reverse("community-request-list"),
                    }
                )
            elif notification.verb == NotificationType.GROUP_CREATED_NEEDS_PHOTO.value:
                context.update(
                    {
                        "group_name": notification.target.name,
                        "profile_url": settings.BASE_URL + reverse("profile"),
                    }
                )
            elif notification.verb == NotificationType.PHOTO_ADDED_NEEDS_INVITES.value:
                context.update(
                    {
                        "group_name": notification.target.name,
                        "invite_url": settings.BASE_URL
                        + reverse(
                            "borrowd_groups:group-invite",
                            args=[notification.target.pk],
                        ),
                    }
                )
            elif notification.verb == NotificationType.GROUP_JOINED_NEEDS_ITEM.value:
                context.update(
                    {
                        "group_name": notification.target.name,
                        "add_item_url": settings.BASE_URL + reverse("item-create"),
                    }
                )
            else:
                membership: Membership = notification.action_object
                context.update(
                    {
                        "group_member_name": notification.recipient.first_name,
                        "new_member_name": membership.user.first_name,
                        "group_name": membership.group.name,
                    }
                )
        elif isinstance(notification.target, CommunityRequest):
            fulfilled_item: Item = notification.action_object
            context.update(
                {
                    "item_name": fulfilled_item.name,
                    "item_url": settings.BASE_URL
                    + reverse("item-detail", args=[fulfilled_item.pk]),
                }
            )
        elif isinstance(notification.target, UserBadge):
            context.update(
                {
                    "badge_name": notification.target.get_badge_display(),
                    "profile_url": settings.BASE_URL.rstrip("/") + reverse("profile"),
                }
            )
        elif isinstance(notification.target, AvailabilitySubscription):
            subscription: AvailabilitySubscription = notification.target
            base_url = settings.BASE_URL.rstrip("/")
            if notification.verb == NotificationType.ITEM_SUBSCRIPTION.value:
                context.update(
                    {
                        "item_name": subscription.item.name,
                        "item_url": base_url
                        + reverse("item-detail", args=[subscription.item.pk]),
                    }
                )
            elif notification.verb == NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value:
                context.update(
                    {
                        "subscriber_name": subscription.user.first_name,
                        "item_name": subscription.item.name,
                        "owner_name": subscription.item.owner.first_name,
                        "item_url": base_url
                        + reverse("item-detail", args=[subscription.item.pk]),
                    }
                )
        return context


# Built once at import time rather than inside email_excluded_types(): that
# classmethod is called per notification dispatch and per preferences-page
# loop iteration.
_EMAIL_EXCLUDED_TYPES: "frozenset[NotificationType]" = frozenset(
    {
        NotificationType.ITEM_ADDED_NEEDS_GROUP,
        NotificationType.GROUP_CREATED_NEEDS_PHOTO,
        NotificationType.PHOTO_ADDED_NEEDS_INVITES,
        NotificationType.GROUP_JOINED_NEEDS_ITEM,
        NotificationType.BADGE_EARNED,
    }
)


_MESSAGE_TEMPLATES: dict[NotificationType, str] = {
    NotificationType.ITEM_REQUESTED: "{requester_name} wants to borrow your {item_name}",
    NotificationType.ITEM_REQUEST_ACCEPTED: "{item_owner_name} accepted your request for {item_name}",
    NotificationType.ITEM_REQUEST_DENIED: "Your request for {item_name} was declined",
    NotificationType.COLLECTION_ASSERTED: "{requester_name} says {item_name} has been collected, please confirm.",
    NotificationType.COLLECTION_CONFIRMED: "{item_owner_name} confirmed collection of {item_name}",
    NotificationType.RETURN_ASSERTED: "{requester_name} says {item_name} has been returned, please confirm.",
    NotificationType.RETURN_CONFIRMED: "{item_owner_name} confirmed the return of {item_name}",
    NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE: "{owner_name} has {item_name} available to borrow",
    NotificationType.ITEM_SUBSCRIPTION: "You've subscribed to be notified when {item_name} becomes available.",
    NotificationType.ITEM_RETURN_REQUESTED: "{owner_name} requested the return of {item_name}",
    NotificationType.ITEM_DISPUTED: "{dispute_raiser_name} raised a dispute over {item_name}",
    NotificationType.GROUP_MEMBER_JOINED: "{new_member_name} joined {group_name}",
    NotificationType.GROUP_NEEDS_MODERATOR: "{actor_name} left {group_name} — the group needs a moderator",
    NotificationType.MEMBERSHIP_PENDING: "{new_member_name} has requested to join {group_name}",
    NotificationType.MEMBERSHIP_APPROVED: "{group_name} approved your membership",
    NotificationType.COMMUNITY_REQUEST_POSTED: "A new community request was posted in {group_name}",
    NotificationType.COMMUNITY_REQUEST_FULFILLED: "Someone responded to your request for {item_name}",
    NotificationType.REQUEST_CANCELLED_BORROWER_LEFT: "{actor_name}'s borrow request for {item_name} was cancelled",
    NotificationType.REQUEST_CANCELLED_OWNER_LEFT: "{actor_name} left — your request for {item_name} was cancelled",
    NotificationType.LOAN_ENDED_OWNER_LEFT: "{actor_name} left — your loan of {item_name} has ended",
    NotificationType.GIVEAWAY_OFFER_SENT: "{gifter_name} wants to give you {item_name}!",
    NotificationType.GIVEAWAY_ACCEPTED: "{receiver_name} accepted your gift of {item_name}",
    NotificationType.GIVEAWAY_DECLINED: "{receiver_name} declined your giveaway offer for {item_name}",
    NotificationType.GIVEAWAY_REQUEST_RECEIVED: "{receiver_name} would like your {item_name}!",
    NotificationType.GIVEAWAY_REQUEST_APPROVED: "{gifter_name} approved your request - {item_name} is yours!",
    NotificationType.GIVEAWAY_REQUEST_DECLINED: "Your request for {item_name} was declined",
    NotificationType.GIVEAWAY_COMPLETED: "You gave {item_name} to {receiver_name}",
    NotificationType.NEW_MESSAGE: "{sender_name} sent you a message about {item_name}",
    NotificationType.ITEM_ADDED_NEEDS_GROUP: "Great job adding {item_name}! Join a group to start sharing it with others.",
    NotificationType.GROUP_CREATED_NEEDS_PHOTO: "Great job creating {group_name}! Add a photo to your profile to help your friends recognize you.",
    NotificationType.PHOTO_ADDED_NEEDS_INVITES: "Great job adding a photo! Now invite friends to join {group_name}.",
    NotificationType.GROUP_JOINED_NEEDS_ITEM: "Add your first item to start sharing with {group_name}.",
    NotificationType.BADGE_EARNED: "Congratulations! You earned the {badge_name} badge.",
}


class ChannelType(TextChoices):
    """Channel type, and uses labels as field name in the Preferences table"""

    APP = "APP", "in_app_enabled"
    EMAIL = "EMAIL", "email_enabled"
    PUSH = "PUSH", "push_enabled"


def default_preference_values(notification_type: NotificationType) -> dict[str, bool]:
    """The channel settings a user has for a notification type before they
    change anything: in-app on, email on unless the type is email-excluded,
    push off. Used to seed new users, to create a missing row at send time,
    and to display a missing row on the preferences page.
    """
    return {
        "in_app_enabled": True,
        "email_enabled": notification_type
        not in NotificationType.email_excluded_types(),
        "push_enabled": False,
    }


class NotificationPreference(Model):
    """
    To add a new channel:
        1. Add a value to ChannelType above — label must match the field name below (used as setattr key in views.py).
        2. Add a BooleanField here for the new channel (e.g. sms_enabled).
        3. Create and apply a migration.
        4. Add a NotificationStrategy subclass in channels.py and wire it into NotificationService._get_strategy_for() in services.py.
        5. Add the channel column to the preferences UI in templates/notifications/preferences.html.
        6. For channels that require external credentials (like PUSH), guard the send() call with a settings check.
    """

    user: ForeignKey[BorrowdUser] = ForeignKey(
        BorrowdUser,
        null=False,
        blank=False,
        on_delete=CASCADE,
        related_name="notifications_preferences",
        help_text="The user who owns these preferences",
    )
    notification_type: models.CharField[str, str] = models.CharField(
        max_length=100, choices=NotificationType.choices
    )
    in_app_enabled: models.BooleanField[bool, bool] = models.BooleanField(default=True)
    email_enabled: models.BooleanField[bool, bool] = models.BooleanField(default=True)
    push_enabled: models.BooleanField[bool, bool] = models.BooleanField(default=False)

    @staticmethod
    def init_new_user_preferences(user: BorrowdUser) -> None:
        """When a new user is created, the preferences must be initialised."""

        for notification_type in NotificationType:
            NotificationPreference.objects.update_or_create(
                user=user,
                notification_type=notification_type.value,
                defaults=default_preference_values(notification_type),
            )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "notification_type"],
                name="unique_notification_preference",
            )
        ]


class ConversationNudgeStatus(TextChoices):
    """Lifecycle states for one conversation-notification cycle."""

    ACTIVE = "ACTIVE", "Active"
    CLEARED = "CLEARED", "Cleared"


class ConversationNudge(Model):
    """Tracks one recipient's notification for an unread conversation period."""

    recipient = ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=CASCADE,
        related_name="conversation_nudges",
        help_text="User who may receive this conversation notification.",
    )
    thread = ForeignKey(
        "borrowd_messaging.ChatThread",
        on_delete=CASCADE,
        related_name="notification_nudges",
        help_text="Conversation represented by this nudge.",
    )
    latest_message = ForeignKey(
        "borrowd_messaging.Message",
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Newest message covered by this nudge.",
    )
    status = models.CharField(
        max_length=16,
        choices=ConversationNudgeStatus.choices,
        default=ConversationNudgeStatus.ACTIVE,
        help_text="Whether this nudge can still be refreshed.",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When this notification cycle started.",
    )
    cleared_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the recipient read through the covered message.",
    )

    class Meta:
        constraints = [
            # Completed cycles remain as history while only one cycle stays active:
            # https://docs.djangoproject.com/en/5.2/ref/models/constraints/#uniqueconstraint
            models.UniqueConstraint(
                fields=["recipient", "thread"],
                condition=models.Q(status=ConversationNudgeStatus.ACTIVE),
                name="unique_active_nudge_per_recipient_thread",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status=ConversationNudgeStatus.ACTIVE,
                        cleared_at__isnull=True,
                    )
                    | models.Q(
                        status=ConversationNudgeStatus.CLEARED,
                        cleared_at__isnull=False,
                    )
                ),
                name="conversation_nudge_clear_time_matches_status",
            ),
        ]


class NotificationMetadata(Model):
    """Borrow'd-specific state for a third-party notification."""

    notification: models.OneToOneField[Notification] = models.OneToOneField(
        Notification,
        on_delete=CASCADE,
        related_name="borrowd_metadata",
    )
    visible_in_app: models.BooleanField[bool, bool] = models.BooleanField(
        default=False,
        db_index=True,
    )


class NotificationState(TextChoices):
    SUCCESS = "SUCCESS"
    PENDING = "PENDING"
    ERROR = "ERROR"
    NOT_SUBSCRIBED = "NOT_SUBSCRIBED"


@dataclass
class ChannelResult:
    status: NotificationState
    error: str | None = None
    # Populated when some, but not all, of a channel's delivery attempts failed
    # (e.g. one of several push devices had a stale subscription) — the channel
    # as a whole still succeeded, but these are worth surfacing for debugging.
    partial_errors: list[str] | None = None


@dataclass
class NotificationData:
    context: dict[str, Any]
    icon: str | None
    channels: dict[ChannelType, ChannelResult]

    def __init__(
        self,
        data: dict[str, Any] | None = None,
        *,
        context: dict[str, Any] | None = None,
        icon: str | None = None,
        channels: dict[ChannelType, ChannelResult] | None = None,
    ) -> None:
        if data is not None:
            context = dict(data.get("context", {}))
            icon = data.get("icon")
            channels = {
                ChannelType(channel): (
                    result
                    if isinstance(result, ChannelResult)
                    else ChannelResult(
                        status=NotificationState(result["status"]),
                        error=result.get("error"),
                        partial_errors=result.get("partial_errors"),
                    )
                )
                for channel, result in data.get("channels", {}).items()
            }

        self.context = context or {}
        self.icon = icon
        self.channels = channels or {}

    @property
    def status(self) -> NotificationState:
        statuses = {r.status for r in self.channels.values()}
        if NotificationState.ERROR in statuses:
            return NotificationState.ERROR
        if NotificationState.PENDING in statuses:
            return NotificationState.PENDING
        if NotificationState.SUCCESS in statuses:
            return NotificationState.SUCCESS
        if NotificationState.NOT_SUBSCRIBED in statuses:
            return NotificationState.NOT_SUBSCRIBED
        return NotificationState.SUCCESS

    def _error(self, channel: ChannelType, error: str) -> None:
        self.channels[channel] = ChannelResult(
            status=NotificationState.ERROR,
            error=error,
        )

    def _success(
        self, channel: ChannelType, partial_errors: list[str] | None = None
    ) -> None:
        self.channels[channel] = ChannelResult(
            status=NotificationState.SUCCESS, partial_errors=partial_errors
        )

    def _not_subscribed(self, channel: ChannelType) -> None:
        """Record that the user has this channel enabled but hasn't completed
        the device-level opt-in yet (e.g. no PushSubscription row). Distinct
        from ERROR: nothing failed, delivery just has nowhere to go."""
        self.channels[channel] = ChannelResult(status=NotificationState.NOT_SUBSCRIBED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "context": self.context,
            "icon": self.icon,
            "channels": {
                channel.value: {
                    "status": result.status.value,
                    "error": result.error,
                    "partial_errors": result.partial_errors,
                }
                for channel, result in self.channels.items()
            },
        }

    @classmethod
    def create(
        cls, context: dict[str, Any], channels: set[ChannelType]
    ) -> "NotificationData":
        return cls(
            context=context,
            icon=None,
            channels={
                ch: ChannelResult(status=NotificationState.PENDING) for ch in channels
            },
        )


class PushSubscription(Model):
    user: ForeignKey[BorrowdUser] = ForeignKey(
        BorrowdUser,
        on_delete=CASCADE,
        related_name="push_subscriptions",
    )
    endpoint: models.TextField[str, str] = models.TextField()
    p256dh: models.TextField[str, str] = models.TextField()
    auth: models.TextField[str, str] = models.TextField()
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "endpoint"],
                name="unique_push_subscription_per_user",
            )
        ]


DEVICE_APP_VERSION_MAX_LENGTH = 50


class DevicePlatform(TextChoices):
    IOS = "ios", "iOS"
    ANDROID = "android", "Android"


class DeviceToken(Model):
    """
    A native app install that can receive push notifications through Firebase
    Cloud Messaging. The native counterpart of PushSubscription: both are
    delivery targets for the PUSH channel, so one push_enabled preference
    covers web and native delivery.
    """

    user = ForeignKey(
        BorrowdUser,
        on_delete=CASCADE,
        related_name="device_tokens",
    )
    platform = models.CharField(max_length=20, choices=DevicePlatform.choices)
    token = models.TextField(
        unique=True,
        help_text=(
            "FCM registration token for this install. Unique because an install "
            "belongs to whichever user last registered it."
        ),
    )
    app_version = models.CharField(
        max_length=DEVICE_APP_VERSION_MAX_LENGTH,
        blank=True,
        help_text="Version of the installed app, for targeting features by version",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="Last time the app re-registered this token",
    )

    def __str__(self) -> str:
        return f"{self.user} ({self.platform})"
