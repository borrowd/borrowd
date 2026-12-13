"""
This module contains signals for handling creating notifications and emailing notifications.

Signal handlers for created app models (e.g. Transaction or Membership) will trigger a notify.send()
call which will create a Notification object for each user in the recipient list. Each created
Notification is then handed to dispatch_created_notification(), which records its metadata and
sends it on the channels the recipient has enabled (in-app, email, push). notify.send() creates its
rows with bulk_create, which doesn't fire post_save, so notify_and_dispatch() runs the dispatch
itself. A post_save receiver covers Notification rows saved individually.

To add a new Notification:
    - follow the notification-type checklist in model.py
    - add/update the appropriate signal and call notify.send()

django-notifications-community repo: https://github.com/django-notifications-community/django-notifications-community
"""

from typing import Any, cast

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone
from notifications.models import Notification, notify_handler
from notifications.signals import notify

from borrowd_community_requests.models import CommunityRequest, CommunityRequestResponse
from borrowd_groups.models import BorrowdGroup, Membership, MembershipStatus
from borrowd_items.models import (
    AvailabilitySubscription,
    AvailabilitySubscriptionStatus,
    Item,
    Transaction,
    TransactionStatus,
)
from borrowd_users.models import BorrowdUser

from .models import NotificationMetadata, NotificationType
from .services import NotificationService

# Matches the dispatch_uid `notifications.apps` registers its default handler under.
NOTIFY_HANDLER_DISPATCH_UID = "notifications.models.notification"


def _notify_subscribers_if_available(item: Item) -> None:
    """
    Check if the item is borrowable and notify subscribers.
    """
    item.refresh_from_db()  # Ensure we have the latest data

    if item.is_borrowable():
        subscriptions = AvailabilitySubscription.get_active_subscriptions_for_item(item)
        for subscription in subscriptions:
            notify.send(
                item.owner,
                recipient=[subscription.user],
                verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
                action_object=item,
                target=subscription,
                description=f"{item.name} is now available",
            )

            AvailabilitySubscription.objects.filter(
                pk=subscription.pk,
                status=AvailabilitySubscriptionStatus.ACTIVE,
                notified_at__isnull=True,
            ).update(
                notified_at=timezone.now(),
                status=AvailabilitySubscriptionStatus.NOTIFIED,
            )


def dispatch_created_notification(instance: Notification) -> None:
    """
    Delegates to the service layer to handle notification preferences and channel dispatch.
    """
    NotificationMetadata.objects.create(notification=instance)
    Notification.objects.filter(pk=instance.pk).update(public=False)
    transaction.on_commit(
        lambda: NotificationService.send_notification(instance), robust=True
    )


@receiver(post_save, sender=Notification)
def send_notification(
    sender: type[Notification], instance: Notification, created: bool, **kwargs: Any
) -> None:
    """Dispatches notifications saved one at a time (``save()`` / ``create()``)."""
    if created:
        dispatch_created_notification(instance)


def notify_and_dispatch(verb: str, **kwargs: Any) -> list[Notification]:
    """
    ``notify.send()`` handler: creates the notifications, then dispatches each.

    Wraps the package's own handler, which creates the rows with
    ``bulk_create`` and so never fires ``post_save``.
    """
    notifications = cast(list[Notification], notify_handler(verb, **kwargs))
    for notification in notifications:
        dispatch_created_notification(notification)
    return notifications


# Replace the package's default handler (registered in `notifications.apps`
# under the same dispatch_uid) so there is exactly one receiver and rows are
# never created without being dispatched. `borrowd_notifications` is installed
# after `notifications`, so its `ready()` has already run by this point.
notify.disconnect(dispatch_uid=NOTIFY_HANDLER_DISPATCH_UID)
notify.connect(notify_and_dispatch, dispatch_uid=NOTIFY_HANDLER_DISPATCH_UID)


@receiver(pre_save, sender=Transaction)
def capture_transaction_previous_status(
    sender: type[Transaction], instance: Transaction, **kwargs: Any
) -> None:
    """Store the pre-save status on the instance so post_save can detect transitions."""
    if instance.pk:
        try:
            instance._previous_status = Transaction.objects.values_list(
                "status", flat=True
            ).get(pk=instance.pk)
        except Transaction.DoesNotExist:
            instance._previous_status = None
    else:
        instance._previous_status = None


@receiver(post_save, sender=Transaction)
def send_transaction_notifications(
    sender: type[Transaction], instance: Transaction, created: bool, **kwargs: Any
) -> None:
    """Send notifications when transaction status changes."""

    previous_status = getattr(instance, "_previous_status", None)
    if not created and instance.status == previous_status:
        return

    # A declined giveaway reverts to COLLECTED, which would otherwise fire the
    # collection-confirmed notification. Catch that transition first.
    if (
        previous_status == TransactionStatus.GIVEAWAY_OFFERED
        and instance.status == TransactionStatus.COLLECTED
    ):
        notify.send(
            instance.party2,
            recipient=[instance.party1],
            verb=NotificationType.GIVEAWAY_DECLINED.value,
            action_object=instance.item,
            target=instance,
            description=f"{instance.party2.first_name} declined your giveaway offer for {instance.item.name}",
        )
        return

    match instance.status:
        case TransactionStatus.REQUESTED:
            notify.send(
                instance.party2,
                recipient=[instance.party1],
                verb=NotificationType.ITEM_REQUESTED.value,
                action_object=instance.item,
                target=instance,
                description=f"Someone's hoping to borrow your {instance.item.name}",
            )
        case TransactionStatus.ACCEPTED:
            notify.send(
                instance.party1,
                recipient=[instance.party2],
                verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
                action_object=instance.item,
                target=instance,
                description=f"Your request to borrow {instance.item.name} was approved",
            )
        case TransactionStatus.REJECTED:
            verb = (
                NotificationType.GIVEAWAY_REQUEST_DECLINED
                if previous_status == TransactionStatus.GIVEAWAY_REQUESTED
                else NotificationType.ITEM_REQUEST_DENIED
            )
            notify.send(
                instance.party1,
                recipient=[instance.party2],
                verb=verb.value,
                action_object=instance.item,
                target=instance,
                description=f"Your request for {instance.item.name} was declined",
            )
        case TransactionStatus.COLLECTION_ASSERTED:
            who = "they've" if instance.item.owner != instance.updated_by else "you've"
            notify.send(
                instance.updated_by,
                recipient=[instance.counter_party(instance.updated_by)],
                verb=NotificationType.COLLECTION_ASSERTED.value,
                action_object=instance.item,
                target=instance,
                description=f"{instance.updated_by.first_name} says {who} collected {instance.item.name}. Please confirm.",
            )
        case TransactionStatus.COLLECTED:
            notify.send(
                instance.updated_by,
                recipient=[instance.counter_party(instance.updated_by)],
                verb=NotificationType.COLLECTION_CONFIRMED.value,
                action_object=instance.item,
                target=instance,
                description=f"The collection of {instance.item.name} has been confirmed!",
            )
        case TransactionStatus.GIVEAWAY_OFFERED:
            notify.send(
                instance.party1,
                recipient=[instance.party2],
                verb=NotificationType.GIVEAWAY_OFFER_SENT.value,
                action_object=instance.item,
                target=instance,
                description=f"{instance.party1.first_name} wants to give you {instance.item.name}!",
            )
        case TransactionStatus.GIVEAWAY_REQUESTED:
            notify.send(
                instance.party2,
                recipient=[instance.party1],
                verb=NotificationType.GIVEAWAY_REQUEST_RECEIVED.value,
                action_object=instance.item,
                target=instance,
                description=f"{instance.party2.first_name} would like your {instance.item.name}!",
            )
        case TransactionStatus.OWNERSHIP_TRANSFERRED:
            if previous_status == TransactionStatus.GIVEAWAY_REQUESTED:
                notify.send(
                    instance.party1,
                    recipient=[instance.party2],
                    verb=NotificationType.GIVEAWAY_REQUEST_APPROVED.value,
                    action_object=instance.item,
                    target=instance,
                    description=f"{instance.party1.first_name} approved your request - {instance.item.name} is yours!",
                )
                notify.send(
                    instance.party1,
                    recipient=[instance.party1],
                    verb=NotificationType.GIVEAWAY_COMPLETED.value,
                    action_object=instance.item,
                    target=instance,
                    description=f"You gave {instance.item.name} to {instance.party2.first_name}",
                )
                return
            notify.send(
                instance.party2,
                recipient=[instance.party1],
                verb=NotificationType.GIVEAWAY_ACCEPTED.value,
                action_object=instance.item,
                target=instance,
                description=f"{instance.party2.first_name} accepted your gift of {instance.item.name}",
            )
        case TransactionStatus.RETURN_ASSERTED:
            notify.send(
                instance.updated_by,
                recipient=[instance.counter_party(instance.updated_by)],
                verb=NotificationType.RETURN_ASSERTED.value,
                action_object=instance.item,
                target=instance,
                description=f"{instance.updated_by.first_name} says {instance.item.name} has been returned. Please confirm.",
            )
        case TransactionStatus.RETURNED:
            notify.send(
                instance.updated_by,
                recipient=[instance.counter_party(instance.updated_by)],
                verb=NotificationType.RETURN_CONFIRMED.value,
                action_object=instance.item,
                target=instance,
                description=f"{instance.item.name} return confirmed. Thanks for borrowing!",
            )
        case TransactionStatus.RETURN_REQUESTED:
            notify.send(
                instance.party1,
                recipient=[instance.party2],
                verb=NotificationType.ITEM_RETURN_REQUESTED.value,
                action_object=instance.item,
                target=instance,
                description="Return requested",
            )
        case TransactionStatus.DISPUTED:
            # The party who raised the dispute notifies the other one.
            if instance.dispute_raised_by is None:
                return
            notified_party = (
                instance.party1
                if instance.dispute_raised_by == instance.party2
                else instance.party2
            )
            notify.send(
                instance.dispute_raised_by,
                recipient=[notified_party],
                verb=NotificationType.ITEM_DISPUTED.value,
                action_object=instance.item,
                target=instance,
                description="A dispute has been raised",
            )


@receiver(pre_save, sender=Membership)
def capture_membership_previous_status(
    sender: type[Membership], instance: Membership, **kwargs: Any
) -> None:
    """Store the pre-save status on the instance so post_save can detect transitions."""
    if instance.pk:
        try:
            instance._previous_status = Membership.objects.values_list(
                "status", flat=True
            ).get(pk=instance.pk)
        except Membership.DoesNotExist:
            instance._previous_status = None
    else:
        instance._previous_status = None


@receiver(post_save, sender=Membership)
def send_membership_notifications(
    sender: type[Membership], instance: Membership, created: bool, **kwargs: Any
) -> None:
    """Send notifications for membership lifecycle events."""
    if created:
        if instance.status == MembershipStatus.PENDING:
            moderators = [
                m.user
                for m in Membership.objects.filter(
                    group=instance.group,
                    is_moderator=True,
                    status=MembershipStatus.ACTIVE,
                ).select_related("user")
            ]
            if moderators:
                notify.send(
                    instance.user,
                    recipient=moderators,
                    verb=NotificationType.MEMBERSHIP_PENDING.value,
                    action_object=instance,
                    target=instance.group,
                    description=f"{instance.user.first_name} wants to join {instance.group.name}. Review their request.",
                )
        elif instance.status == MembershipStatus.ACTIVE:
            active_members = BorrowdUser.objects.filter(
                membership__group=instance.group,
                membership__status=MembershipStatus.ACTIVE,
            ).exclude(pk=instance.user.pk)
            notify.send(
                instance.user,
                recipient=active_members,
                verb=NotificationType.GROUP_MEMBER_JOINED.value,
                action_object=instance,
                target=instance.group,
                description=f"{instance.user.first_name} just joined {instance.group.name}",
            )
    else:
        previous_status = getattr(instance, "_previous_status", None)
        if (
            instance.status == MembershipStatus.ACTIVE
            and previous_status == MembershipStatus.PENDING
        ):
            notify.send(
                instance.group,
                recipient=[instance.user],
                verb=NotificationType.MEMBERSHIP_APPROVED.value,
                action_object=instance,
                target=instance.group,
                description=f"You've been approved to join {instance.group.name}!",
            )
            active_members = BorrowdUser.objects.filter(
                membership__group=instance.group,
                membership__status=MembershipStatus.ACTIVE,
            ).exclude(pk=instance.user.pk)
            notify.send(
                instance.user,
                recipient=active_members,
                verb=NotificationType.GROUP_MEMBER_JOINED.value,
                action_object=instance,
                target=instance.group,
                description=f"{instance.user.first_name} just joined {instance.group.name}",
            )


@receiver(post_save, sender=Transaction)
def send_item_available_notification(
    sender: type[Transaction],
    instance: Transaction,
    created: bool,
    **kwargs: str,
) -> None:
    """
    Send notifications when an item subscribed to becomes available.
    """

    item = cast(Item | None, instance.item)
    if (
        instance.status
        in [
            TransactionStatus.REJECTED,
            TransactionStatus.RETURNED,
            TransactionStatus.CANCELLED,
        ]
        and item is not None
    ):
        transaction.on_commit(lambda: _notify_subscribers_if_available(item))


@receiver(post_save, sender=AvailabilitySubscription)
def send_item_available_notification_on_subscription(
    sender: type[AvailabilitySubscription],
    instance: AvailabilitySubscription,
    created: bool,
    **kwargs: str,
) -> None:
    """
    Send notifications when an availability subscription is created for an item that is not available.
    """

    item = cast(Item | None, instance.item)
    if (
        created
        and instance.status == AvailabilitySubscriptionStatus.ACTIVE
        and item is not None
        and not item.is_borrowable()
    ):
        notify.send(
            instance.item,
            recipient=[instance.user],
            verb=NotificationType.ITEM_SUBSCRIPTION.value,
            action_object=item,
            target=instance,
            description=f"You have subscribed to be notified when {item.name} becomes available. We will let you know when it does!",
        )


def _send_community_request_posted_notifications(instance: CommunityRequest) -> None:
    """One notification per group the requester shares with other active
    members — a user sharing two groups with the requester gets two
    notifications, mirroring GROUP_MEMBER_JOINED's fan-out.
    """
    requester_group_ids = Membership.objects.filter(
        user=instance.requester,
        status=MembershipStatus.ACTIVE,
    ).values_list("group_id", flat=True)

    for group in BorrowdGroup.objects.filter(pk__in=requester_group_ids):
        other_active_members = BorrowdUser.objects.filter(
            membership__group=group,
            membership__status=MembershipStatus.ACTIVE,
        ).exclude(pk=instance.requester_id)
        notify.send(
            instance.requester,
            recipient=other_active_members,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
            action_object=instance,
            target=group,
            description=f"{instance.requester.first_name} is looking for {instance.item_name}",
        )


@receiver(post_save, sender=CommunityRequest)
def send_community_request_posted_notification(
    sender: type[CommunityRequest],
    instance: CommunityRequest,
    created: bool,
    **kwargs: Any,
) -> None:
    """Send COMMUNITY_REQUEST_POSTED when a new request is created."""
    if created:
        _send_community_request_posted_notifications(instance)


@receiver(post_save, sender=CommunityRequestResponse)
def send_community_request_fulfilled_notification(
    sender: type[CommunityRequestResponse],
    instance: CommunityRequestResponse,
    created: bool,
    **kwargs: Any,
) -> None:
    """Send COMMUNITY_REQUEST_FULFILLED when a lender responds. A freshly
    inserted response row is always a genuine, one-shot event — unlike
    CommunityRequest's own saves (e.g. cancel()), there's no unrelated-save
    ambiguity to guard against here.
    """
    if not created:
        return

    notify.send(
        instance.item.owner,
        recipient=[instance.request.requester],
        verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value,
        action_object=instance.item,
        target=instance.request,
        description=f"Someone responded to your request for {instance.request.item_name}",
    )
