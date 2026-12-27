import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import Any
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, close_old_connections, connection, connections
from django.db.transaction import atomic
from django.http import HttpResponseBase
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from firebase_admin import exceptions as firebase_exceptions
from firebase_admin import messaging
from notifications.models import Notification
from pywebpush import WebPushException

from borrowd_community_requests.models import CommunityRequest
from borrowd_groups.models import BorrowdGroup, Membership, MembershipStatus
from borrowd_items.models import (
    AvailabilitySubscription,
    AvailabilitySubscriptionStatus,
    Item,
    ItemCategory,
    ItemStatus,
    Transaction,
    TransactionStatus,
)
from borrowd_messaging.exceptions import NotThreadParticipant
from borrowd_messaging.models import ChatThread, Message
from borrowd_messaging.read_state import mark_thread_read
from borrowd_messaging.services import MessagingService
from borrowd_notifications.channels import (
    AppNotificationStrategy,
    EmailNotificationStrategy,
    NotificationPayload,
    PUSHNotificationStrategy,
    _FirebaseState,
)
from borrowd_notifications.services import NotificationService
from borrowd_users.models import BorrowdUser, Profile

from .message_notifications import create_or_refresh_message_notification
from .models import (
    ChannelType,
    ConversationNudge,
    ConversationNudgeStatus,
    DevicePlatform,
    DeviceToken,
    NotificationData,
    NotificationMetadata,
    NotificationPreference,
    NotificationState,
    NotificationType,
    PushSubscription,
)
from .preferences import (
    NOTIFICATION_CATEGORIES,
    _build_preferences_context,
    _get_notification_icon,
)
from .views import (
    _notification_action_url,
    _notification_avatar_content,
    app_channel_qs,
)


class GroupMemberJoinedNotificationTests(TestCase):
    """Tests for group member joined notifications."""

    def setUp(self) -> None:
        """Set up test users."""
        # Create and delete a dummy user to offset user IDs, otherwise UserID and MembershipID will match.
        dummy = BorrowdUser.objects.create_user(
            username="dummy", email="dummy@example.com", password="password"
        )
        dummy.delete()

        self.user1 = BorrowdUser.objects.create_user(
            username="user1", email="user1@example.com", password="password1"
        )
        self.user2 = BorrowdUser.objects.create_user(
            username="user2", email="user2@example.com", password="password2"
        )
        self.user3 = BorrowdUser.objects.create_user(
            username="user3", email="user3@example.com", password="password3"
        )

    def test_group_creator_does_not_receive_self_notification(self) -> None:
        """Test that group creator does not receive notification about their own join."""
        group = BorrowdGroup.objects.create_group(
            name="Test Group",
            created_by=self.user1,
            updated_by=self.user1,
        )

        membership = Membership.objects.get(user=self.user1, group=group)

        creator_notifications = Notification.objects.filter(recipient=self.user1)

        self.assertEqual(
            creator_notifications.count(),
            0,
            f"Group creator should not receive notification about their own join (user_id={self.user1.id}, membership_id={membership.id})",
        )

    def test_new_member_does_not_receive_self_notification(self) -> None:
        """Test that a user joining a group does not receive notification about their own join."""
        group = BorrowdGroup.objects.create_group(
            name="Test Group",
            created_by=self.user1,
            updated_by=self.user1,
        )

        # Clear any notifications from group creation
        Notification.objects.all().delete()

        group.add_user(self.user2)

        membership = Membership.objects.get(user=self.user2, group=group)

        user2_notifications = Notification.objects.filter(recipient=self.user2)

        self.assertEqual(
            user2_notifications.count(),
            0,
            f"New member should not receive notification about their own join (user_id={self.user2.id}, membership_id={membership.id})",
        )

    def test_group_creator_receives_notification_when_first_member_joins(
        self,
    ) -> None:
        """Test that creator receives notification when the first member joins."""
        group = BorrowdGroup.objects.create_group(
            name="Test Group",
            created_by=self.user1,
            updated_by=self.user1,
        )

        # Clear any notifications from group creation
        Notification.objects.all().delete()

        group.add_user(self.user2)

        # User1 (creator) should receive a notification
        user1_notifications = Notification.objects.filter(recipient=self.user1)
        self.assertEqual(
            user1_notifications.count(),
            1,
            "Existing member should receive notification when the first new member joins",
        )

        # Notification is proper type and mentions user 2 wanting to join
        notification = user1_notifications.first()
        self.assertEqual(notification.verb, NotificationType.MEMBERSHIP_PENDING.value)
        self.assertEqual(notification.target, group)
        self.assertIn("join", notification.description.lower())

    def test_group_creator_receives_notification_when_multiple_members_join(
        self,
    ) -> None:
        """Test that creator receives notification when multiple new members join."""
        group = BorrowdGroup.objects.create_group(
            name="Test Group",
            created_by=self.user1,
            updated_by=self.user1,
        )

        # Clear any notifications from group creation
        Notification.objects.all().delete()

        group.add_user(self.user2)
        group.add_user(self.user3)

        # User1 (creator) should receive 2 notifications
        user1_notifications = Notification.objects.filter(recipient=self.user1)
        self.assertEqual(
            user1_notifications.count(),
            2,
            "Existing member should receive multiple notifications when multiple new members join",
        )

        notifications_list = list(user1_notifications.order_by("timestamp"))

        # First notification should be about user2 requesting to join
        first_notification = notifications_list[0]
        self.assertEqual(
            first_notification.verb, NotificationType.MEMBERSHIP_PENDING.value
        )
        self.assertEqual(first_notification.target, group)
        self.assertIn("join", first_notification.description.lower())
        self.assertIsInstance(first_notification.action_object, Membership)
        self.assertEqual(first_notification.action_object.user, self.user2)

        # Second notification should be about user3 requesting to join
        second_notification = notifications_list[1]
        self.assertEqual(
            second_notification.verb, NotificationType.MEMBERSHIP_PENDING.value
        )
        self.assertEqual(second_notification.target, group)
        self.assertIn("join", second_notification.description.lower())
        self.assertIsInstance(second_notification.action_object, Membership)
        self.assertEqual(second_notification.action_object.user, self.user3)

    def test_only_moderators_receive_membership_pending_notification(self) -> None:
        """Test that only moderators receive notification when a new member requests to join."""
        group = BorrowdGroup.objects.create_group(
            name="Test Group",
            created_by=self.user1,
            updated_by=self.user1,
        )

        group.add_user(self.user2)

        # Clear notifications about user2's request
        Notification.objects.all().delete()

        group.add_user(self.user3)

        # Only user1 (moderator) should receive notification; user2 is not a moderator
        user1_notifications = Notification.objects.filter(recipient=self.user1)
        user2_notifications = Notification.objects.filter(recipient=self.user2)

        self.assertEqual(
            user1_notifications.count(),
            1,
            "Moderator should receive notification when user3 requests to join",
        )
        self.assertEqual(
            user2_notifications.count(),
            0,
            "Non-moderator user2 should not receive notification for a pending membership",
        )


class ItemAvailableNotificationTests(TransactionTestCase):
    """Tests for item available notifications."""

    def setUp(self) -> None:
        """Set up test users and item."""
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.subscriber = BorrowdUser.objects.create_user(
            username="subscriber", email="subscriber@example.com", password="password"
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        self.subscription = AvailabilitySubscription.objects.create(
            user=self.subscriber,
            item=self.item,
            status=AvailabilitySubscriptionStatus.ACTIVE,
        )

    def test_notification_sent_when_transaction_returned(self) -> None:
        """Test that subscriber receives notification when item is returned."""
        # Create a transaction and set to RETURNED
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.RETURNED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        # Check notification is sent
        notifications = Notification.objects.filter(
            recipient=self.subscriber,
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(notifications.count(), 1)
        notification = notifications.first()
        self.assertEqual(notification.target, self.subscription)
        self.assertIn("now available", notification.description)

        # Check subscription is updated
        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.NOTIFIED
        )
        self.assertIsNotNone(self.subscription.notified_at)

    def test_notification_sent_when_transaction_cancelled(self) -> None:
        """Test that subscriber receives notification when request is cancelled."""
        # Create a transaction and set to CANCELLED
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.CANCELLED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        # Check notification is sent
        notifications = Notification.objects.filter(
            recipient=self.subscriber,
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            1,
            "Subscriber should receive notification when transaction is cancelled",
        )

        # Check subscription is updated
        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.NOTIFIED
        )

    def test_notification_sent_when_transaction_rejected(self) -> None:
        """Test that subscriber receives notification when request is rejected."""
        # Create a transaction and set to REJECTED
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.REJECTED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        # Check notification is sent
        notifications = Notification.objects.filter(
            recipient=self.subscriber,
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            1,
            "Subscriber should receive notification when transaction is rejected",
        )

        # Check subscription is updated
        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.NOTIFIED
        )

    def test_no_notification_if_item_not_borrowable(self) -> None:
        """Test that no notification is sent if item is not borrowable."""
        # Make item not available (e.g., set status to BORROWED)
        self.item.status = ItemStatus.BORROWED
        self.item.save()

        # Create a transaction and set to RETURNED
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            created_by=self.subscriber,
            status=TransactionStatus.RETURNED,
            updated_by=self.owner,
        )

        # Check no notification is sent
        notifications = Notification.objects.filter(
            recipient=self.subscriber,
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(notifications.count(), 0)

        # Subscription should remain ACTIVE
        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.ACTIVE
        )

    def test_multiple_subscribers_receive_notifications(self) -> None:
        """Test that multiple subscribers receive notifications."""
        subscriber2 = BorrowdUser.objects.create_user(
            username="subscriber2", email="subscriber2@example.com", password="password"
        )
        subscription2 = AvailabilitySubscription.objects.create(
            user=subscriber2,
            item=self.item,
            status=AvailabilitySubscriptionStatus.ACTIVE,
        )

        # Create a transaction and set to RETURNED
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.RETURNED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        # Check both subscribers receive notifications
        notifications = Notification.objects.filter(
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            2,
            "Both subscribers should receive notifications when item becomes available",
        )

        recipients = [n.recipient for n in notifications]
        self.assertIn(self.subscriber, recipients)
        self.assertIn(subscriber2, recipients)

        # Both subscriptions updated
        self.subscription.refresh_from_db()
        subscription2.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.NOTIFIED
        )
        self.assertEqual(subscription2.status, AvailabilitySubscriptionStatus.NOTIFIED)

    def test_no_notification_on_requested_status(self) -> None:
        """Test that no notification is sent when transaction is REQUESTED."""
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.REQUESTED,
            created_by=self.subscriber,
            updated_by=self.subscriber,
        )

        notifications = Notification.objects.filter(
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            0,
            "No notification should be sent when transaction status is REQUESTED",
        )

        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.ACTIVE
        )

    def test_no_notification_on_accepted_status(self) -> None:
        """Test that no notification is sent when transaction is ACCEPTED."""
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.ACCEPTED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        notifications = Notification.objects.filter(
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            0,
            "No notification should be sent when transaction status is ACCEPTED",
        )

        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.ACTIVE
        )

    def test_no_notification_on_collection_asserted_status(self) -> None:
        """Test that no notification is sent when transaction is COLLECTION_ASSERTED."""
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.COLLECTION_ASSERTED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        notifications = Notification.objects.filter(
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            0,
            "No notification should be sent when transaction status is COLLECTION_ASSERTED",
        )

        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.ACTIVE
        )

    def test_no_notification_on_collected_status(self) -> None:
        """Test that no notification is sent when transaction is COLLECTED."""
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.COLLECTED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        notifications = Notification.objects.filter(
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            0,
            "No notification should be sent when transaction status is COLLECTED",
        )

        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.ACTIVE
        )

    def test_no_notification_on_return_asserted_status(self) -> None:
        """Test that no notification is sent when transaction is RETURN_ASSERTED."""
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.subscriber,
            status=TransactionStatus.RETURN_ASSERTED,
            created_by=self.subscriber,
            updated_by=self.owner,
        )

        notifications = Notification.objects.filter(
            verb=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        )
        self.assertEqual(
            notifications.count(),
            0,
            "No notification should be sent when transaction status is RETURN_ASSERTED",
        )

        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.status, AvailabilitySubscriptionStatus.ACTIVE
        )


class TransactionNotificationTests(TestCase):
    """Tests for lending lifecycle notifications fired by the Transaction post_save signal."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )

    def _create_transaction(
        self, status: TransactionStatus, updated_by: BorrowdUser | None = None
    ) -> Transaction:
        return Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=status,
            created_by=self.borrower,
            updated_by=updated_by if updated_by else self.owner,
        )

    def test_requested_notifies_owner(self) -> None:
        """Owner receives ITEM_REQUESTED from the borrower; borrower receives nothing."""
        self._create_transaction(TransactionStatus.REQUESTED)

        notifications = Notification.objects.filter(
            recipient=self.owner, verb=NotificationType.ITEM_REQUESTED.value
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, self.borrower)
        self.assertEqual(
            Notification.objects.filter(recipient=self.borrower).count(), 0
        )

    def test_accepted_notifies_borrower(self) -> None:
        """Borrower receives ITEM_REQUEST_ACCEPTED from the owner; owner receives nothing."""
        self._create_transaction(TransactionStatus.ACCEPTED)

        notifications = Notification.objects.filter(
            recipient=self.borrower, verb=NotificationType.ITEM_REQUEST_ACCEPTED.value
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, self.owner)
        self.assertEqual(Notification.objects.filter(recipient=self.owner).count(), 0)

    def test_rejected_notifies_borrower(self) -> None:
        """Borrower receives ITEM_REQUEST_DENIED from the owner; owner receives nothing."""
        self._create_transaction(TransactionStatus.REJECTED)

        notifications = Notification.objects.filter(
            recipient=self.borrower, verb=NotificationType.ITEM_REQUEST_DENIED.value
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, self.owner)
        self.assertEqual(Notification.objects.filter(recipient=self.owner).count(), 0)

    def test_rejected_context_excludes_owner_name(self) -> None:
        """A rejected requester isn't entitled to the owner's name, and the
        ITEM_REQUEST_DENIED template doesn't display one, so it must not be
        computed into the persisted notification context either."""
        self._create_transaction(TransactionStatus.REJECTED)
        notification = Notification.objects.get(
            recipient=self.borrower, verb=NotificationType.ITEM_REQUEST_DENIED.value
        )
        context = NotificationType._get_template_context_for(notification)
        self.assertNotIn("item_owner_name", context)

    def test_collection_asserted_notifies_owner(self) -> None:
        """Counterpartie receives COLLECTION_ASSERTED from the asserter; asserter receives nothing."""
        transaction = self._create_transaction(TransactionStatus.COLLECTION_ASSERTED)
        updated_by = transaction.updated_by

        notifications = Notification.objects.filter(
            recipient=transaction.counter_party(updated_by),
            verb=NotificationType.COLLECTION_ASSERTED.value,
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, updated_by)
        self.assertEqual(Notification.objects.filter(recipient=updated_by).count(), 0)

    def test_collection_confirmed_notifies_counterparty(self) -> None:
        """Counterpartie receives COLLECTION_CONFIRMED from the confirmer; confirmer receives nothing."""
        transaction = self._create_transaction(TransactionStatus.COLLECTED)
        updated_by = transaction.updated_by

        notifications = Notification.objects.filter(
            recipient=transaction.counter_party(updated_by),
            verb=NotificationType.COLLECTION_CONFIRMED.value,
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, updated_by)
        self.assertEqual(Notification.objects.filter(recipient=updated_by).count(), 0)

    def test_return_asserted_notifies_counterpartie(self) -> None:
        """Counterparty receives RETURN_ASSERTED from the the asserter; and asserter receives nothing themselves."""
        transaction = self._create_transaction(TransactionStatus.RETURN_ASSERTED)
        updated_by = transaction.updated_by

        notifications = Notification.objects.filter(
            recipient=transaction.counter_party(updated_by),
            verb=NotificationType.RETURN_ASSERTED.value,
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, updated_by)
        self.assertEqual(Notification.objects.filter(recipient=updated_by).count(), 0)

    def test_return_confirmed_notifies_borrower(self) -> None:
        """Borrower receives RETURN_CONFIRMED from the owner; owner receives nothing."""
        transaction = self._create_transaction(TransactionStatus.RETURNED)
        updated_by = transaction.updated_by

        notifications = Notification.objects.filter(
            recipient=transaction.counter_party(updated_by),
            verb=NotificationType.RETURN_CONFIRMED.value,
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, updated_by)
        self.assertEqual(Notification.objects.filter(recipient=updated_by).count(), 0)


class GiveawayNotificationTests(TestCase):
    """Tests for giveaway notifications fired by the Transaction post_save signal."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner",
            email="owner@example.com",
            password="password",
            first_name="Priya",
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower",
            email="borrower@example.com",
            password="password",
            first_name="Marcus",
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )

    def _create_transaction(self, status: TransactionStatus) -> Transaction:
        return Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=status,
            created_by=self.borrower,
            updated_by=self.owner,
        )

    def test_offer_notifies_borrower(self) -> None:
        """Borrower receives GIVEAWAY_OFFER_SENT from the owner."""
        self._create_transaction(TransactionStatus.GIVEAWAY_OFFERED)

        notifications = Notification.objects.filter(
            recipient=self.borrower, verb=NotificationType.GIVEAWAY_OFFER_SENT.value
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, self.owner)
        self.assertEqual(Notification.objects.filter(recipient=self.owner).count(), 0)

    def test_accept_notifies_owner(self) -> None:
        """Owner receives GIVEAWAY_ACCEPTED from the borrower."""
        self._create_transaction(TransactionStatus.OWNERSHIP_TRANSFERRED)

        notifications = Notification.objects.filter(
            recipient=self.owner, verb=NotificationType.GIVEAWAY_ACCEPTED.value
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, self.borrower)

    def test_decline_notifies_owner(self) -> None:
        """A declined offer (reverting to COLLECTED) notifies the owner, not a
        spurious collection-confirmed."""
        tx = self._create_transaction(TransactionStatus.GIVEAWAY_OFFERED)
        tx.status = TransactionStatus.COLLECTED
        tx.save()

        declined = Notification.objects.filter(
            recipient=self.owner, verb=NotificationType.GIVEAWAY_DECLINED.value
        )
        self.assertEqual(declined.count(), 1)
        self.assertEqual(declined.first().actor, self.borrower)
        self.assertEqual(
            Notification.objects.filter(
                verb=NotificationType.COLLECTION_CONFIRMED.value
            ).count(),
            0,
        )

    def test_offer_in_app_copy(self) -> None:
        """The in-app message renders with the giveaway context."""
        self._create_transaction(TransactionStatus.GIVEAWAY_OFFERED)
        notification = Notification.objects.get(
            verb=NotificationType.GIVEAWAY_OFFER_SENT.value
        )
        ntype = NotificationType(notification.verb)
        context = NotificationType._get_template_context_for(notification)
        message = ntype.message_template.format(**context)
        self.assertIn(self.owner.first_name, message)
        self.assertIn(self.item.name, message)


class GiveawayRequestNotificationTests(TestCase):
    """Tests for giveaway-listing request notifications fired by the
    Transaction post_save signal."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner",
            email="owner@example.com",
            password="password",
            first_name="Sofia",
        )
        self.requester = BorrowdUser.objects.create_user(
            username="requester",
            email="requester@example.com",
            password="password",
            first_name="Marcus",
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )

    def _create_request(self) -> Transaction:
        return Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.requester,
            status=TransactionStatus.GIVEAWAY_REQUESTED,
            created_by=self.requester,
            updated_by=self.requester,
        )

    def test_request_notifies_owner(self) -> None:
        """Owner receives GIVEAWAY_REQUEST_RECEIVED from the requester."""
        self._create_request()

        notifications = Notification.objects.filter(
            recipient=self.owner,
            verb=NotificationType.GIVEAWAY_REQUEST_RECEIVED.value,
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().actor, self.requester)
        self.assertEqual(
            Notification.objects.filter(recipient=self.requester).count(), 0
        )

    def test_approve_notifies_both_parties(self) -> None:
        """An approved request confirms both sides, without the offer-flow
        GIVEAWAY_ACCEPTED."""
        tx = self._create_request()
        tx.status = TransactionStatus.OWNERSHIP_TRANSFERRED
        tx.save()

        approved = Notification.objects.filter(
            recipient=self.requester,
            verb=NotificationType.GIVEAWAY_REQUEST_APPROVED.value,
        )
        self.assertEqual(approved.count(), 1)
        self.assertEqual(approved.first().actor, self.owner)
        completed = Notification.objects.filter(
            recipient=self.owner,
            verb=NotificationType.GIVEAWAY_COMPLETED.value,
        )
        self.assertEqual(completed.count(), 1)
        self.assertEqual(completed.first().actor, self.owner)
        self.assertEqual(
            Notification.objects.filter(
                verb=NotificationType.GIVEAWAY_ACCEPTED.value
            ).count(),
            0,
        )

    def test_decline_notifies_requester(self) -> None:
        """A declined request notifies the requester, not a spurious
        borrow-request denial."""
        tx = self._create_request()
        tx.status = TransactionStatus.REJECTED
        tx.save()

        declined = Notification.objects.filter(
            recipient=self.requester,
            verb=NotificationType.GIVEAWAY_REQUEST_DECLINED.value,
        )
        self.assertEqual(declined.count(), 1)
        self.assertEqual(declined.first().actor, self.owner)
        self.assertEqual(
            Notification.objects.filter(
                verb=NotificationType.ITEM_REQUEST_DENIED.value
            ).count(),
            0,
        )

    def test_cancel_sends_nothing(self) -> None:
        """A cancelled request fires no notification beyond the initial one."""
        tx = self._create_request()
        tx.status = TransactionStatus.CANCELLED
        tx.save()

        self.assertEqual(
            Notification.objects.exclude(
                verb=NotificationType.GIVEAWAY_REQUEST_RECEIVED.value
            ).count(),
            0,
        )

    def test_request_in_app_copy(self) -> None:
        """The in-app message renders with the giveaway context."""
        self._create_request()
        notification = Notification.objects.get(
            verb=NotificationType.GIVEAWAY_REQUEST_RECEIVED.value
        )
        ntype = NotificationType(notification.verb)
        context = NotificationType._get_template_context_for(notification)
        message = ntype.message_template.format(**context)
        self.assertIn(self.requester.first_name, message)
        self.assertIn(self.item.name, message)

    def test_decline_context_and_message_exclude_gifter_name(self) -> None:
        """A declined requester isn't entitled to the gifter's name, so it
        must not be computed into the persisted notification context, nor
        appear in the rendered in-app message."""
        tx = self._create_request()
        tx.status = TransactionStatus.REJECTED
        tx.save()

        notification = Notification.objects.get(
            recipient=self.requester,
            verb=NotificationType.GIVEAWAY_REQUEST_DECLINED.value,
        )
        ntype = NotificationType(notification.verb)
        context = NotificationType._get_template_context_for(notification)
        self.assertNotIn("gifter_name", context)

        message = ntype.message_template.format(**context)
        self.assertNotIn(self.owner.first_name, message)

    def test_decline_email_excludes_gifter_name(self) -> None:
        """The declined-request email must not name the gifter either."""
        tx = self._create_request()
        with self.captureOnCommitCallbacks(execute=True):
            tx.status = TransactionStatus.REJECTED
            tx.save()

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [self.requester.email])
        self.assertNotIn(self.owner.first_name, email.body)


class CommunityRequestPostedNotificationTests(TestCase):
    """Tests for COMMUNITY_REQUEST_POSTED, fired by CommunityRequest's
    post_save signal on creation -- one notification per group the
    requester shares with other active members."""

    def setUp(self) -> None:
        self.requester = BorrowdUser.objects.create_user(
            username="requester",
            email="requester@example.com",
            password="password",
            first_name="Riya",
        )
        self.member_a = BorrowdUser.objects.create_user(
            username="member_a", email="member_a@example.com", password="password"
        )
        self.member_b = BorrowdUser.objects.create_user(
            username="member_b", email="member_b@example.com", password="password"
        )
        self.category = ItemCategory.objects.create(name="Tools")

        self.group1 = BorrowdGroup.objects.create_group(
            name="Group One",
            created_by=self.requester,
            updated_by=self.requester,
            membership_requires_approval=False,
        )
        self.group2 = BorrowdGroup.objects.create_group(
            name="Group Two",
            created_by=self.requester,
            updated_by=self.requester,
            membership_requires_approval=False,
        )
        # member_a shares both groups with the requester; member_b shares
        # only group1.
        self.group1.add_user(self.member_a)
        self.group2.add_user(self.member_a)
        self.group1.add_user(self.member_b)

        # Clear the GROUP_MEMBER_JOINED notifications from the setup above.
        Notification.objects.all().delete()

    def _create_request(self) -> CommunityRequest:
        return CommunityRequest.objects.create(
            requester=self.requester, category=self.category, item_name="Drill"
        )

    def test_posted_notifies_shared_group_members_and_excludes_requester(
        self,
    ) -> None:
        self._create_request()

        recipients = set(
            Notification.objects.filter(
                verb=NotificationType.COMMUNITY_REQUEST_POSTED.value
            ).values_list("recipient_id", flat=True)
        )
        self.assertIn(self.member_a.id, recipients)
        self.assertIn(self.member_b.id, recipients)
        self.assertNotIn(self.requester.id, recipients)

    def test_posted_fans_out_once_per_shared_group(self) -> None:
        """member_a shares two groups with the requester and must receive
        one notification per shared group -- not deduplicated, mirroring
        GROUP_MEMBER_JOINED's existing fan-out. This is deliberate, not a
        bug: a regression here should fail loudly rather than silently
        collapsing to one notification."""
        self._create_request()

        member_a_notifications = Notification.objects.filter(
            recipient=self.member_a,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
        )
        self.assertEqual(member_a_notifications.count(), 2)
        self.assertEqual(
            {n.target for n in member_a_notifications},
            {self.group1, self.group2},
        )

    def test_posted_notifies_a_member_of_only_one_shared_group_once(self) -> None:
        self._create_request()

        member_b_notifications = Notification.objects.filter(
            recipient=self.member_b,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
        )
        self.assertEqual(member_b_notifications.count(), 1)
        self.assertEqual(member_b_notifications.first().target, self.group1)

    def test_posted_action_object_is_the_community_request(self) -> None:
        community_request = self._create_request()

        notification = Notification.objects.filter(
            recipient=self.member_b,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
        ).get()
        self.assertEqual(notification.action_object, community_request)

    def test_get_template_context_for_posted_returns_expected_keys(self) -> None:
        """Regression test for the sequencing fix: COMMUNITY_REQUEST_POSTED
        must be its own elif checked before the BorrowdGroup-target branch's
        Membership-assuming catch-all else, or this crashes trying to treat
        the CommunityRequest action_object as a Membership."""
        community_request = self._create_request()
        notification = Notification.objects.filter(
            recipient=self.member_b,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
        ).get()

        context = NotificationType._get_template_context_for(notification)

        self.assertEqual(context["item_name"], community_request.item_name)
        self.assertEqual(context["requester_name"], self.requester.first_name)
        self.assertEqual(context["group_name"], self.group1.name)
        self.assertEqual(
            context["requests_url"],
            settings.BASE_URL + reverse("community-request-list"),
        )

    def test_posted_in_app_copy_renders(self) -> None:
        self._create_request()
        notification = Notification.objects.filter(
            recipient=self.member_b,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
        ).get()

        ntype = NotificationType(notification.verb)
        context = NotificationType._get_template_context_for(notification)
        message = ntype.message_template.format(**context)
        self.assertIn(self.group1.name, message)


class CommunityRequestFulfilledNotificationTests(TestCase):
    """Tests for COMMUNITY_REQUEST_FULFILLED, fired from
    CommunityRequestResponse's post_save signal. Each newly-created response
    is its own one-shot event -- there's no "unrelated save" ambiguity to
    guard against the way CommunityRequest's own saves (e.g. cancel())
    needed a previous-value comparison for the old single-FK design."""

    def setUp(self) -> None:
        self.requester = BorrowdUser.objects.create_user(
            username="requester", email="requester@example.com", password="password"
        )
        self.lender = BorrowdUser.objects.create_user(
            username="lender", email="lender@example.com", password="password"
        )
        self.other_lender = BorrowdUser.objects.create_user(
            username="other_lender",
            email="other_lender@example.com",
            password="password",
        )
        self.category = ItemCategory.objects.create(name="Tools")
        self.group = BorrowdGroup.objects.create_group(
            name="Shared Group",
            created_by=self.requester,
            updated_by=self.requester,
            membership_requires_approval=False,
        )
        self.group.add_user(self.lender)
        self.group.add_user(self.other_lender)
        self.community_request = CommunityRequest.objects.create(
            requester=self.requester, category=self.category, item_name="Drill"
        )
        # Clear the POSTED notifications from the creation above.
        Notification.objects.all().delete()

    def _make_item(self, owner: BorrowdUser, name: str = "Drill") -> Item:
        item = Item.objects.create(
            name=name,
            description="A description",
            owner=owner,
            created_by=owner,
            updated_by=owner,
        )
        item.categories.add(self.category)
        return item

    def test_fulfilled_fires_exactly_once_on_first_fulfillment(self) -> None:
        item = self._make_item(self.lender)

        self.community_request.add_response(item)

        notifications = Notification.objects.filter(
            recipient=self.requester,
            verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value,
        )
        self.assertEqual(notifications.count(), 1)
        notification = notifications.get()
        self.assertEqual(notification.action_object, item)
        self.assertEqual(notification.target, self.community_request)
        self.assertEqual(notification.actor, self.lender)

    def test_fulfilled_fires_once_per_response_for_multiple_lenders(self) -> None:
        """Multiple lenders may respond to the same request -- each
        CommunityRequestResponse is its own event, so the requester gets a
        separate FULFILLED notification for each one."""
        first_item = self._make_item(self.lender, name="First drill")
        second_item = self._make_item(self.other_lender, name="Second drill")

        self.community_request.add_response(first_item)
        self.community_request.add_response(second_item)

        notifications = Notification.objects.filter(
            recipient=self.requester,
            verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value,
        )
        self.assertEqual(notifications.count(), 2)
        self.assertEqual(
            set(notifications.values_list("action_object_object_id", flat=True)),
            {str(first_item.pk), str(second_item.pk)},
        )

    def test_add_response_after_close_fires_no_notification(self) -> None:
        """A response rejected because the request is no longer OPEN (e.g.
        cancelled first) never creates a CommunityRequestResponse row, so
        there's nothing to trigger a notification."""
        self.community_request.cancel()
        item = self._make_item(self.lender)

        result = self.community_request.add_response(item)

        self.assertIsNone(result)
        self.assertEqual(
            Notification.objects.filter(
                verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value
            ).count(),
            0,
        )

    def test_creating_a_request_does_not_fire_fulfilled(self) -> None:
        """Creation goes through the same post_save signal as fulfillment;
        the `created` branch must short-circuit before the fulfillment
        check runs."""
        CommunityRequest.objects.create(
            requester=self.requester, category=self.category, item_name="Ladder"
        )

        self.assertEqual(
            Notification.objects.filter(
                verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value
            ).count(),
            0,
        )

    def test_get_template_context_for_fulfilled_returns_item_name_and_url(
        self,
    ) -> None:
        item = self._make_item(self.lender)
        self.community_request.add_response(item)
        notification = Notification.objects.get(
            verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value
        )

        context = NotificationType._get_template_context_for(notification)

        self.assertEqual(context["item_name"], item.name)
        self.assertEqual(
            context["item_url"],
            settings.BASE_URL + reverse("item-detail", args=[item.pk]),
        )

    def test_message_template_formats_against_the_real_context_without_keyerror(
        self,
    ) -> None:
        """Reconciliation regression test: the FULFILLED entry in
        _MESSAGE_TEMPLATES used to reference {group_name}, which the context
        this phase builds never provides -- .format() would KeyError and the
        intended templated text would never actually render."""
        item = self._make_item(self.lender)
        self.community_request.add_response(item)
        notification = Notification.objects.get(
            verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value
        )

        context = NotificationType._get_template_context_for(notification)
        message = NotificationType(notification.verb).message_template.format(**context)

        self.assertIn(item.name, message)


class CommunityRequestNotificationEmailTests(TestCase):
    """Both COMMUNITY_REQUEST_POSTED and COMMUNITY_REQUEST_FULFILLED must
    render real subject/body via EmailNotificationStrategy without template
    errors -- exercising the actual .html/.txt templates, not just the
    in-app message template."""

    def setUp(self) -> None:
        self.requester = BorrowdUser.objects.create_user(
            username="requester",
            email="requester@example.com",
            password="password",
            first_name="Riya",
        )
        self.lender = BorrowdUser.objects.create_user(
            username="lender", email="lender@example.com", password="password"
        )
        self.category = ItemCategory.objects.create(name="Tools")
        self.group = BorrowdGroup.objects.create_group(
            name="Shared Group",
            created_by=self.requester,
            updated_by=self.requester,
            membership_requires_approval=False,
        )
        self.group.add_user(self.lender)

    def test_posted_email_renders_without_error(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            CommunityRequest.objects.create(
                requester=self.requester, category=self.category, item_name="Drill"
            )

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [self.lender.email])
        self.assertIn("Drill", email.body)

    def test_fulfilled_email_renders_without_error(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            community_request = CommunityRequest.objects.create(
                requester=self.requester, category=self.category, item_name="Drill"
            )
        mail.outbox.clear()

        item = Item.objects.create(
            name="DeWalt Drill",
            description="A description",
            owner=self.lender,
            created_by=self.lender,
            updated_by=self.lender,
        )
        item.categories.add(self.category)

        with self.captureOnCommitCallbacks(execute=True):
            community_request.add_response(item)

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [self.requester.email])
        self.assertIn("DeWalt Drill", email.body)
        # The CTA nudges the requester straight into the borrow flow rather
        # than a generic "view item" link.
        self.assertIn("request to borrow", email.body)
        self.assertIn(item.get_absolute_url(), email.body)


class CommunityRequestNotificationCategoryTests(TestCase):
    """Both community-request types must be user-toggleable on the
    preferences page: POSTED with the rest of a user's group activity, and
    FULFILLED with their own loans and giveaways."""

    def _types_in(self, slug: str) -> list[NotificationType]:
        category = next(cat for cat in NOTIFICATION_CATEGORIES if cat["slug"] == slug)
        return [ntype for ntype, _ in category["types"]]

    def test_posted_is_listed_under_your_groups(self) -> None:
        self.assertIn(
            NotificationType.COMMUNITY_REQUEST_POSTED, self._types_in("groups")
        )

    def test_fulfilled_is_listed_under_your_loans(self) -> None:
        self.assertIn(
            NotificationType.COMMUNITY_REQUEST_FULFILLED, self._types_in("loans")
        )

    def test_preferences_page_describes_both_types(self) -> None:
        user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(user)

        response = self.client.get(reverse("notification-preferences"))

        self.assertContains(response, "A member posted a community request")
        self.assertContains(response, "Someone responded to your community request")


class CommunityRequestActionUrlAndAvatarTests(TestCase):
    """In-app inbox action-url/avatar resolution for both verbs:
    COMMUNITY_REQUEST_POSTED (action_object=CommunityRequest) and
    COMMUNITY_REQUEST_FULFILLED (action_object=Item, which already has full
    inbox support with zero extra wiring)."""

    def setUp(self) -> None:
        self.requester = BorrowdUser.objects.create_user(
            username="requester", email="requester@example.com", password="password"
        )
        self.lender = BorrowdUser.objects.create_user(
            username="lender", email="lender@example.com", password="password"
        )
        self.category = ItemCategory.objects.create(name="Tools")
        self.group = BorrowdGroup.objects.create_group(
            name="Shared Group",
            created_by=self.requester,
            updated_by=self.requester,
            membership_requires_approval=False,
        )
        self.group.add_user(self.lender)

    def test_posted_action_url_resolves_to_the_requests_list(self) -> None:
        CommunityRequest.objects.create(
            requester=self.requester, category=self.category, item_name="Drill"
        )
        notification = Notification.objects.get(
            recipient=self.lender,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
        )

        self.assertEqual(
            _notification_action_url(notification),
            reverse("community-request-list"),
        )

    def test_posted_avatar_resolves_to_none_without_error(self) -> None:
        """CommunityRequest has no avatar image of its own -- this must
        resolve to None gracefully rather than raising."""
        CommunityRequest.objects.create(
            requester=self.requester, category=self.category, item_name="Drill"
        )
        notification = Notification.objects.get(
            recipient=self.lender,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
        )

        self.assertIsNone(_notification_avatar_content(notification))

    def test_fulfilled_action_url_resolves_to_the_item_detail_page(self) -> None:
        community_request = CommunityRequest.objects.create(
            requester=self.requester, category=self.category, item_name="Drill"
        )
        item = Item.objects.create(
            name="Drill",
            description="A description",
            owner=self.lender,
            created_by=self.lender,
            updated_by=self.lender,
        )
        item.categories.add(self.category)
        community_request.add_response(item)
        notification = Notification.objects.get(
            recipient=self.requester,
            verb=NotificationType.COMMUNITY_REQUEST_FULFILLED.value,
        )

        self.assertEqual(
            _notification_action_url(notification),
            reverse("item-detail", kwargs={"pk": item.pk}),
        )


class CommunityRequestPreferenceSeedMigrationTests(TestCase):
    """The 0006 migration backfills an enabled preference row for every
    existing user for both community-request notification types, so
    every user has a stored preference row for them.

    Runs the migration's RunPython function directly against the live apps
    registry (equivalent here to the historical StateApps the real
    migration runner passes in, since the function only does a plain
    values_list/bulk_create untouched by any later schema change) rather
    than exercising the full migration executor, to keep this fast.
    """

    def test_seeds_both_types_enabled_for_an_existing_user(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        # Simulate a user who signed up before this migration existed: their
        # preference rows for the two new types are missing.
        NotificationPreference.objects.filter(
            user=user,
            notification_type__in=[
                NotificationType.COMMUNITY_REQUEST_POSTED.value,
                NotificationType.COMMUNITY_REQUEST_FULFILLED.value,
            ],
        ).delete()

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0006_seed_community_request_preferences"
        )
        migration_module.seed_community_request_preferences(live_apps, None)

        for ntype in (
            NotificationType.COMMUNITY_REQUEST_POSTED,
            NotificationType.COMMUNITY_REQUEST_FULFILLED,
        ):
            pref = NotificationPreference.objects.get(
                user=user, notification_type=ntype.value
            )
            self.assertTrue(pref.in_app_enabled)
            self.assertTrue(pref.email_enabled)

    def test_is_idempotent_against_existing_rows(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0006_seed_community_request_preferences"
        )
        # init_new_user_preferences already created rows for this user; the
        # migration's ignore_conflicts=True bulk_create must not error or
        # duplicate them.
        migration_module.seed_community_request_preferences(live_apps, None)

        self.assertEqual(
            NotificationPreference.objects.filter(
                user=user,
                notification_type=NotificationType.COMMUNITY_REQUEST_POSTED.value,
            ).count(),
            1,
        )


@override_settings(
    VAPID_PRIVATE_KEY="test-private-key", VAPID_PUBLIC_KEY="test-public-key"
)
class PushRequestsUrlFallbackTests(TransactionTestCase):
    """The push payload's deep-link URL must resolve to `requests_url` for
    COMMUNITY_REQUEST_POSTED -- none of the existing fallback chain's other
    context keys (respond_url/item_url/group_url) exist in that context, so
    without this the push would silently deep-link to the generic inbox
    instead of the community requests list."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        PushSubscription.objects.create(
            user=self.user,
            endpoint="https://fcm.googleapis.com/fcm/send/test-device",
            p256dh="test-p256dh",
            auth="test-auth",
        )

    def test_requests_url_used_as_the_push_deep_link_for_posted(self) -> None:
        notification = Notification(
            recipient=self.user,
            verb=NotificationType.COMMUNITY_REQUEST_POSTED.value,
            description="test",
        )
        expected_url = settings.BASE_URL + reverse("community-request-list")
        payload = NotificationPayload(
            notification=notification,
            notification_type=NotificationType.COMMUNITY_REQUEST_POSTED,
            template_name=str(NotificationType.COMMUNITY_REQUEST_POSTED),
            data=NotificationData.create(
                {"requests_url": expected_url}, {ChannelType.PUSH}
            ),
        )

        with patch("borrowd_notifications.channels.webpush") as mock_webpush:
            PUSHNotificationStrategy().send(payload)

        sent_data = json.loads(mock_webpush.call_args.kwargs["data"])
        self.assertEqual(sent_data["url"], expected_url)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class NotificationPreferenceRoutingTests(TransactionTestCase):
    """Tests that NotificationService dispatches to channels according to user preferences."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )

    def _set_preference(
        self,
        user: BorrowdUser,
        ntype: NotificationType,
        *,
        in_app: bool,
        email: bool,
    ) -> NotificationPreference:
        obj, _ = NotificationPreference.objects.get_or_create(
            user=user,
            notification_type=ntype.value,
            defaults={
                "in_app_enabled": in_app,
                "email_enabled": email,
                "push_enabled": False,
            },
        )
        obj.in_app_enabled = in_app
        obj.email_enabled = email
        obj.save()
        return obj

    def _trigger_accepted(self) -> Notification:
        """owner accepts → borrower gets ITEM_REQUEST_ACCEPTED (optional type)."""
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=TransactionStatus.ACCEPTED,
            created_by=self.borrower,
            updated_by=self.owner,
        )
        n = Notification.objects.get(
            recipient=self.borrower,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
        )
        n.refresh_from_db()
        return n

    def _trigger_requested(self) -> Notification:
        """borrower requests → owner gets ITEM_REQUESTED (mandatory type)."""
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=TransactionStatus.REQUESTED,
            created_by=self.borrower,
            updated_by=self.borrower,
        )
        n = Notification.objects.get(
            recipient=self.owner,
            verb=NotificationType.ITEM_REQUESTED.value,
        )
        n.refresh_from_db()
        return n

    def test_no_preference_row_suppresses_optional_notification(self) -> None:
        """Without a preference row, an optional notification is not dispatched to any channel."""
        n = self._trigger_accepted()
        self.assertEqual(
            NotificationService._dispatched_channels(n), set({"EMAIL", "APP"})
        )
        self.assertTrue(n.borrowd_metadata.visible_in_app)

    def test_in_app_only_dispatches_app_channel(self) -> None:
        """With in_app_enabled=True and email_enabled=False, only APP channel is dispatched."""
        self._set_preference(
            self.borrower,
            NotificationType.ITEM_REQUEST_ACCEPTED,
            in_app=True,
            email=False,
        )
        n = self._trigger_accepted()
        channels = NotificationService._dispatched_channels(n)
        self.assertIn("APP", channels)
        self.assertNotIn("EMAIL", channels)
        self.assertTrue(n.borrowd_metadata.visible_in_app)

    def test_email_only_dispatches_email_channel(self) -> None:
        """With in_app_enabled=False and email_enabled=True, only EMAIL channel is dispatched."""
        self._set_preference(
            self.borrower,
            NotificationType.ITEM_REQUEST_ACCEPTED,
            in_app=False,
            email=True,
        )
        n = self._trigger_accepted()
        channels = NotificationService._dispatched_channels(n)
        self.assertNotIn("APP", channels)
        self.assertIn("EMAIL", channels)
        self.assertFalse(n.borrowd_metadata.visible_in_app)

    def test_both_disabled_suppresses_optional_notification(self) -> None:
        """With both channels disabled, an optional notification is not dispatched."""
        self._set_preference(
            self.borrower,
            NotificationType.ITEM_REQUEST_ACCEPTED,
            in_app=False,
            email=False,
        )
        n = self._trigger_accepted()
        self.assertEqual(NotificationService._dispatched_channels(n), set())
        self.assertFalse(n.borrowd_metadata.visible_in_app)

    def test_both_enabled_dispatches_all_channels(self) -> None:
        """With both channels enabled, APP and EMAIL are both dispatched."""
        self._set_preference(
            self.borrower,
            NotificationType.ITEM_REQUEST_ACCEPTED,
            in_app=True,
            email=True,
        )
        n = self._trigger_accepted()
        channels = NotificationService._dispatched_channels(n)
        self.assertIn("APP", channels)
        self.assertIn("EMAIL", channels)
        self.assertTrue(n.borrowd_metadata.visible_in_app)

    def test_mandatory_type_bypasses_disabled_preferences(self) -> None:
        """A mandatory notification dispatches to APP+EMAIL even when both are disabled in preferences."""
        self._set_preference(
            self.owner,
            NotificationType.ITEM_REQUESTED,
            in_app=False,
            email=False,  # should never happen, by just in case
        )
        n = self._trigger_requested()
        channels = NotificationService._dispatched_channels(n)
        self.assertIn("APP", channels)
        self.assertIn("EMAIL", channels)
        self.assertTrue(n.borrowd_metadata.visible_in_app)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class NotificationChannelErrorTests(TransactionTestCase):
    """Tests that a failing channel records an error without blocking other channels."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        NotificationPreference.objects.update_or_create(
            user=self.borrower,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

    def _trigger_accepted(self) -> Notification:
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=TransactionStatus.ACCEPTED,
            created_by=self.borrower,
            updated_by=self.owner,
        )
        n = Notification.objects.get(
            recipient=self.borrower,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
        )
        n.refresh_from_db()
        return n

    def test_email_failure_recorded_and_app_still_succeeds(self) -> None:
        """When EMAIL raises, the error is recorded and APP is still dispatched successfully."""
        with patch.object(
            EmailNotificationStrategy,
            "send",
            side_effect=RuntimeError("SMTP unavailable"),
        ):
            n = self._trigger_accepted()

        results = NotificationService._channel_results(n)
        self.assertEqual(results.get("APP", {}).get("status"), "SUCCESS")
        self.assertEqual(results.get("EMAIL", {}).get("status"), "ERROR")
        self.assertIn("SMTP unavailable", results.get("EMAIL", {}).get("error", ""))
        self.assertTrue(n.borrowd_metadata.visible_in_app)

    def test_app_failure_recorded_and_email_still_succeeds(self) -> None:
        """When APP raises, the error is recorded and EMAIL is still dispatched successfully."""
        with patch.object(
            AppNotificationStrategy,
            "send",
            side_effect=RuntimeError("Push service down"),
        ):
            n = self._trigger_accepted()

        results = NotificationService._channel_results(n)
        self.assertEqual(results.get("APP", {}).get("status"), "ERROR")
        self.assertFalse(n.borrowd_metadata.visible_in_app)
        self.assertIn("Push service down", results.get("APP", {}).get("error", ""))
        self.assertEqual(results.get("EMAIL", {}).get("status"), "SUCCESS")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class NotificationEmailThrottleTests(TransactionTestCase):
    """Tests for the per-recipient hourly email cap and summary digest scheduling."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        NotificationPreference.objects.update_or_create(
            user=self.borrower,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

    def _trigger_accepted(self) -> Notification:
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=TransactionStatus.ACCEPTED,
            created_by=self.borrower,
            updated_by=self.owner,
        )
        n = Notification.objects.get(
            recipient=self.borrower,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
        )
        n.refresh_from_db()
        return n

    def test_throttled_email_drops_email_and_keeps_app(self) -> None:
        """When the hourly email cap is reached, EMAIL is not dispatched but APP still is."""
        with patch.object(
            NotificationService, "_is_email_throttled", return_value=True
        ):
            n = self._trigger_accepted()

        channels = (
            set(n.data.get("channels", {}).keys())
            if isinstance(n.data, dict)
            else set()
        )
        self.assertIn("APP", channels)
        self.assertNotIn("EMAIL", channels)

    def test_throttled_email_schedules_summary_digest(self) -> None:
        """When EMAIL is throttled, a summary_digest entry is added to notification.data."""
        with patch.object(
            NotificationService, "_is_email_throttled", return_value=True
        ):
            n = self._trigger_accepted()

        self.assertIsInstance(n.data, dict)
        self.assertIn("summary_digest", n.data)
        digest = n.data["summary_digest"]
        self.assertEqual(digest.get("recipient_id"), self.borrower.pk)
        self.assertEqual(digest.get("status"), "PENDING")
        self.assertIn("scheduled_for", digest)

    def test_email_only_preference_throttled_saves_digest_and_skips_dispatch(
        self,
    ) -> None:
        """When only EMAIL is enabled and it is throttled, no channels fire but digest is saved."""
        NotificationPreference.objects.filter(
            user=self.borrower,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED.value,
        ).update(in_app_enabled=False, email_enabled=True)

        with patch.object(
            NotificationService, "_is_email_throttled", return_value=True
        ):
            n = self._trigger_accepted()

        self.assertIsInstance(n.data, dict)
        self.assertEqual(n.data.get("channels", {}), {})
        self.assertIn("summary_digest", n.data)

    def test_mandatory_type_throttled_still_dispatches_app(self) -> None:
        """Mandatory notifications still dispatch APP when EMAIL is throttled."""
        NotificationPreference.objects.update_or_create(
            user=self.owner,
            notification_type=NotificationType.ITEM_REQUESTED.value,
            defaults={
                "in_app_enabled": False,
                "email_enabled": False,
                "push_enabled": False,
            },
        )
        with patch.object(
            NotificationService, "_is_email_throttled", return_value=True
        ):
            Transaction.objects.create(
                item=self.item,
                party1=self.owner,
                party2=self.borrower,
                status=TransactionStatus.REQUESTED,
                created_by=self.borrower,
                updated_by=self.borrower,
            )

        n = Notification.objects.get(
            recipient=self.owner,
            verb=NotificationType.ITEM_REQUESTED.value,
        )
        n.refresh_from_db()
        channels = (
            set(n.data.get("channels", {}).keys())
            if isinstance(n.data, dict)
            else set()
        )
        self.assertIn("APP", channels)
        self.assertNotIn("EMAIL", channels)
        self.assertIn("summary_digest", n.data)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_emailed_is_persisted_after_successful_send(self) -> None:
        """A successful email dispatch writes emailed=True to the DB row."""
        n = self._trigger_accepted()
        self.assertTrue(n.emailed)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_throttle_to_digest_to_send_full_flow(self) -> None:
        """End-to-end: throttled notification schedules a digest; the command sends it."""
        from io import StringIO

        from django.contrib.contenttypes.models import ContentType
        from django.core.management import call_command

        ct = ContentType.objects.get_for_model(self.owner)

        # Hit the hourly email cap so the next notification is throttled.
        Notification.objects.bulk_create(
            [
                Notification(
                    actor_content_type=ct,
                    actor_object_id=str(self.owner.pk),
                    recipient=self.borrower,
                    verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
                    emailed=True,
                )
                for _ in range(10)
            ]
        )

        max_seeded_pk = (
            Notification.objects.order_by("-pk").values_list("pk", flat=True).first()
        )

        # Trigger a real notification — email is throttled, digest is scheduled.
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=TransactionStatus.ACCEPTED,
            created_by=self.borrower,
            updated_by=self.owner,
        )
        n = Notification.objects.filter(
            recipient=self.borrower,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            pk__gt=max_seeded_pk,
        ).get()
        n.refresh_from_db()
        self.assertIsInstance(n.data, dict)
        self.assertEqual(n.data["summary_digest"]["status"], "PENDING")

        # Move scheduled_for into the past so the command considers it due.
        past = (timezone.now() - timedelta(minutes=5)).isoformat()
        data = dict(n.data)
        data["summary_digest"]["scheduled_for"] = past
        Notification.objects.filter(pk=n.pk).update(data=data)

        mail.outbox = []
        call_command("send_summary_digests", stdout=StringIO())

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.borrower.email])
        n.refresh_from_db()
        self.assertEqual(n.data["summary_digest"]["status"], "SUCCESS")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_email_throttle_engages_after_ten_real_rows(self) -> None:
        """_is_email_throttled counts real DB rows; the cap fires when 10 exist."""
        from django.contrib.contenttypes.models import ContentType

        ct = ContentType.objects.get_for_model(self.owner)
        Notification.objects.bulk_create(
            [
                Notification(
                    actor_content_type=ct,
                    actor_object_id=str(self.owner.pk),
                    recipient=self.borrower,
                    verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
                    emailed=True,
                )
                for _ in range(10)
            ]
        )

        max_seeded_pk = (
            Notification.objects.order_by("-pk").values_list("pk", flat=True).first()
        )
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=TransactionStatus.ACCEPTED,
            created_by=self.borrower,
            updated_by=self.owner,
        )
        n = Notification.objects.filter(
            recipient=self.borrower,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            pk__gt=max_seeded_pk,
        ).get()
        n.refresh_from_db()

        self.assertFalse(n.emailed)
        channels = (
            set(n.data.get("channels", {}).keys())
            if isinstance(n.data, dict)
            else set()
        )
        self.assertNotIn("EMAIL", channels)
        self.assertIn("APP", channels)


class NotificationPreferenceToggleViewTests(TestCase):
    """Tests for the bulk_toggle_preferences endpoint."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def _bulk_toggle(self, scope: str, channel: str, enabled: bool) -> HttpResponseBase:
        return self.client.post(
            "/settings/notifications/bulk-toggle/",
            {"scope": scope, "channel": channel, "enabled": str(enabled).lower()},
        )

    def test_bulk_toggle_disables_all_optional_types_in_category(self) -> None:
        """Bulk-disable EMAIL for the loans category updates all existing rows in that scope."""
        for ntype, _ in [
            (NotificationType.ITEM_REQUEST_ACCEPTED, "accepted"),
            (NotificationType.ITEM_REQUEST_DENIED, "denied"),
        ]:
            NotificationPreference.objects.update_or_create(
                user=self.user,
                notification_type=ntype.value,
                defaults={
                    "in_app_enabled": True,
                    "email_enabled": True,
                    "push_enabled": False,
                },
            )

        response = self._bulk_toggle("loans", "EMAIL", False)
        self.assertEqual(response.status_code, 204)

        for ntype in [
            NotificationType.ITEM_REQUEST_ACCEPTED,
            NotificationType.ITEM_REQUEST_DENIED,
        ]:
            pref = NotificationPreference.objects.get(
                user=self.user, notification_type=ntype.value
            )
            self.assertFalse(pref.email_enabled, f"{ntype} should have email disabled")
            self.assertTrue(pref.in_app_enabled, f"{ntype} in_app should be unchanged")

    def test_bulk_toggle_invalid_channel_returns_400(self) -> None:
        """An unrecognised channel in a bulk-toggle returns 400."""
        response = self._bulk_toggle("loans", "FAX", False)
        self.assertEqual(response.status_code, 400)

    def test_bulk_toggle_invalid_scope_returns_400(self) -> None:
        """An unrecognised scope in a bulk-toggle returns 400."""
        response = self._bulk_toggle("nonexistent-scope", "EMAIL", False)
        self.assertEqual(response.status_code, 400)

    def test_bulk_toggle_email_for_onboarding_scope_returns_400(self) -> None:
        """Every type in the onboarding category is email-excluded, so
        there's nothing for a bulk EMAIL toggle in that scope to update."""
        response = self._bulk_toggle("onboarding", "EMAIL", True)
        self.assertEqual(response.status_code, 400)

    def test_bulk_toggle_in_app_for_onboarding_scope_still_works(self) -> None:
        """Bulk in-app toggling for onboarding types is unaffected."""
        response = self._bulk_toggle("onboarding", "APP", False)
        self.assertEqual(response.status_code, 204)
        pref = NotificationPreference.objects.get(
            user=self.user,
            notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value,
        )
        self.assertFalse(pref.in_app_enabled)


class PreferencesContextEmailExclusionTests(TestCase):
    """_build_preferences_context's handling of email-excluded types: the
    per-type flag, forcing email off despite a stale enabled row, and the
    per-category flag that drives whether a category's bulk EMAIL switch is
    rendered as toggleable (see templates/notifications/preferences.html)."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )

    def _type_ctx(
        self, context: dict[str, Any], ntype: NotificationType
    ) -> dict[str, Any]:
        for cat in context["categories"]:
            for type_ctx in cat["types"]:
                if type_ctx["type_value"] == ntype.value:
                    result: dict[str, Any] = type_ctx
                    return result
        raise AssertionError(f"{ntype} not found in preferences context")

    def test_marks_email_excluded_types(self) -> None:
        context = _build_preferences_context(self.user)

        type_ctx = self._type_ctx(context, NotificationType.ITEM_ADDED_NEEDS_GROUP)
        self.assertTrue(type_ctx["is_email_excluded"])

    def test_forces_email_off_despite_a_stale_enabled_row(self) -> None:
        NotificationPreference.objects.update_or_create(
            user=self.user,
            notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

        context = _build_preferences_context(self.user)

        type_ctx = self._type_ctx(context, NotificationType.ITEM_ADDED_NEEDS_GROUP)
        self.assertFalse(type_ctx["email_enabled"])

    def test_onboarding_category_email_switch_is_not_togglable(self) -> None:
        """Every type in the onboarding category is email-excluded, so its
        EMAIL cell must render "n/a" rather than as a live control that
        400s when clicked."""
        context = _build_preferences_context(self.user)

        onboarding = next(
            cat for cat in context["categories"] if cat["slug"] == "onboarding"
        )
        self.assertFalse(onboarding["has_togglable_email"])

    def test_loans_category_email_switch_is_togglable(self) -> None:
        context = _build_preferences_context(self.user)

        loans = next(cat for cat in context["categories"] if cat["slug"] == "loans")
        self.assertTrue(loans["has_togglable_email"])


class NotificationCategoriesTests(TestCase):
    """The settings page's rows must cover every notification type, so no
    type is left without a switch."""

    def test_every_type_is_in_exactly_one_category(self) -> None:
        listed = [ntype for cat in NOTIFICATION_CATEGORIES for ntype, _ in cat["types"]]
        self.assertCountEqual(listed, list(NotificationType))

    def test_rows_are_in_display_order(self) -> None:
        self.assertEqual(
            [cat["slug"] for cat in NOTIFICATION_CATEGORIES],
            ["loans", "availability", "messages", "groups", "badges", "onboarding"],
        )

    def test_rows_with_required_types_list_them_as_always_sent(self) -> None:
        """A row that holds a type users can't turn off says so under
        "What's included"; a row without one doesn't claim any."""
        mandatory = NotificationType.mandatory_types()
        for cat in NOTIFICATION_CATEGORIES:
            has_mandatory = any(ntype in mandatory for ntype, _ in cat["types"])
            with self.subTest(slug=cat["slug"]):
                self.assertEqual(bool(cat["always_sent"]), has_mandatory)


class PreferencesContextMissingRowTests(TestCase):
    """A type with no stored preference row shows what NotificationService
    would send for it, not "off"."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        NotificationPreference.objects.filter(user=self.user).delete()

    def test_missing_rows_show_the_senders_defaults(self) -> None:
        prefs = _build_preferences_context(self.user)["prefs_json"]

        for ntype in (
            NotificationType.ITEM_REQUEST_ACCEPTED,
            NotificationType.ITEM_ADDED_NEEDS_GROUP,
        ):
            NotificationService._get_enabled_channels(self.user, ntype)
            stored = NotificationPreference.objects.get(
                user=self.user, notification_type=ntype.value
            )
            with self.subTest(ntype=ntype):
                self.assertEqual(prefs[ntype.value]["in_app"], stored.in_app_enabled)
                self.assertEqual(prefs[ntype.value]["email"], stored.email_enabled)
                self.assertEqual(prefs[ntype.value]["push"], stored.push_enabled)

    def test_missing_rows_show_in_app_and_email_on_and_push_off(self) -> None:
        prefs = _build_preferences_context(self.user)["prefs_json"]

        accepted = prefs[NotificationType.ITEM_REQUEST_ACCEPTED.value]
        self.assertTrue(accepted["in_app"])
        self.assertTrue(accepted["email"])
        self.assertFalse(accepted["push"])
        self.assertFalse(prefs[NotificationType.ITEM_ADDED_NEEDS_GROUP.value]["email"])


@override_settings(MESSAGING_ENABLED=True)
class NotificationPreferencesPageTests(TestCase):
    """The settings page shows one row per category, with one switch per
    channel and no per-event controls."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def test_shows_one_row_per_category_with_named_switches(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        for cat in NOTIFICATION_CATEGORIES:
            with self.subTest(slug=cat["slug"]):
                self.assertContains(
                    response, f'id="notification-category-{cat["slug"]}"'
                )
                self.assertContains(
                    response, f'aria-label="{escape(cat["name"])}, In-app"'
                )
        self.assertContains(response, 'aria-label="Your groups, Email"')
        self.assertContains(
            response,
            'aria-controls="notification-category-',
            count=sum(
                1
                for cat in NOTIFICATION_CATEGORIES
                if cat["included"] or cat["always_sent"]
            ),
        )

    def test_onboarding_and_messages_rows_have_no_whats_included(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertContains(
            response, "Tips for getting set up, like adding an item or joining a group."
        )
        for slug in ("onboarding", "messages"):
            with self.subTest(slug=slug):
                self.assertNotContains(
                    response, f'id="notification-category-{slug}-included"'
                )
        self.assertContains(response, 'id="notification-category-groups-included"')

    def test_lists_always_sent_notifications_in_their_rows(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertContains(response, "Someone asks to borrow your item")
        self.assertContains(response, "Someone asks to join a group you moderate")
        self.assertContains(
            response,
            "Always sent in the app and by email",
            count=sum(len(cat["always_sent"]) for cat in NOTIFICATION_CATEGORIES),
        )

    def test_has_no_per_event_or_all_notifications_controls(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertNotContains(response, "All notifications")
        self.assertNotContains(response, "Required for transaction handshakes")
        self.assertNotContains(response, "Borrow request received")
        self.assertNotContains(response, "bulkToggle('master'")

    def test_onboarding_row_shows_na_instead_of_an_email_switch(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertNotContains(response, "bulkToggle('onboarding', 'EMAIL'")
        self.assertNotContains(response, 'aria-label="Onboarding, Email"')
        self.assertContains(response, "n/a")

    def test_explains_which_notifications_are_always_sent(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertContains(
            response,
            "Some notifications are always sent in the app and by email",
        )


class ReturnFlowNotificationTests(TestCase):
    """Tests for return-request and dispute notification emails."""

    def setUp(self) -> None:
        """Set up a lender, borrower, and item."""
        self.lender = BorrowdUser.objects.create_user(
            username="lender",
            email="lender@example.com",
            password="password",
            first_name="Lena",
            last_name="Lender",
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower",
            email="borrower@example.com",
            password="password",
            first_name="Bo",
            last_name="Borrower",
        )
        self.item = Item.objects.create(
            name="Test Drill",
            description="A test item",
            owner=self.lender,
            created_by=self.lender,
            updated_by=self.lender,
        )
        for user in (self.lender, self.borrower):
            NotificationPreference.objects.update_or_create(
                user=user,
                notification_type=NotificationType.ITEM_DISPUTED.value,
                defaults={
                    "in_app_enabled": True,
                    "email_enabled": True,
                    "push_enabled": False,
                },
            )

    def _create_transaction(
        self,
        status: TransactionStatus,
        dispute_raised_by: BorrowdUser | None = None,
    ) -> Transaction:
        with self.captureOnCommitCallbacks(execute=True):
            return Transaction.objects.create(
                item=self.item,
                party1=self.lender,
                party2=self.borrower,
                status=status,
                dispute_raised_by=dispute_raised_by,
                created_by=self.borrower,
                updated_by=self.lender,
            )

    def test_return_request_emails_borrower(self) -> None:
        """Borrower is notified when the lender requests the item back."""
        self._create_transaction(TransactionStatus.RETURN_REQUESTED)

        notifications: Notification = Notification.objects.filter(
            recipient=self.borrower,
            verb=NotificationType.ITEM_RETURN_REQUESTED.value,
        )
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.subject, "Return requested")
        self.assertEqual(email.to, [self.borrower.email])
        self.assertIn("Test Drill", email.body)
        self.assertIn("requested", email.body)
        self.assertIn("/inventory/", email.body)

    def test_borrower_raised_dispute_emails_lender(self) -> None:
        """Lender is notified when the borrower raises the dispute."""
        self._create_transaction(
            TransactionStatus.DISPUTED, dispute_raised_by=self.borrower
        )

        notifications = Notification.objects.filter(
            recipient=self.lender,
            verb=NotificationType.ITEM_DISPUTED.value,
        )
        self.assertEqual(notifications.count(), 1)

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.subject, "A dispute has been raised")
        self.assertEqual(email.to, [self.lender.email])
        self.assertIn("Hi Lena", email.body)
        self.assertIn("Test Drill", email.body)
        self.assertIn(
            "good faith effort to resolve this directly with the other person",
            email.body,
        )
        self.assertIn(
            "disputes are reflected on user profiles within Borrow'd", email.body
        )

    def test_lender_raised_dispute_emails_borrower(self) -> None:
        """Borrower is notified when the lender raises the dispute."""
        self._create_transaction(
            TransactionStatus.DISPUTED, dispute_raised_by=self.lender
        )

        notifications = Notification.objects.filter(
            recipient=self.borrower,
            verb=NotificationType.ITEM_DISPUTED.value,
        )
        self.assertEqual(notifications.count(), 1)

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.subject, "A dispute has been raised")
        self.assertEqual(email.to, [self.borrower.email])
        self.assertIn("Hi Bo", email.body)
        self.assertIn(
            "good faith effort to resolve this directly with the other person",
            email.body,
        )
        self.assertIn(
            "disputes are reflected on user profiles within Borrow'd", email.body
        )

    def test_dispute_without_raiser_sends_nothing(self) -> None:
        """No notification goes out if a dispute has no recorded raiser."""
        self._create_transaction(TransactionStatus.DISPUTED)

        self.assertEqual(Notification.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)


class NotificationTypeTests(TestCase):
    def test_values_are_stable_database_keys(self) -> None:
        for notification_type in NotificationType:
            self.assertEqual(notification_type.value, notification_type.name)

    def test_every_type_has_a_message_template(self) -> None:
        for notification_type in NotificationType:
            self.assertTrue(notification_type.message_template)


class NewUserPreferenceInitTests(TestCase):
    """Creating a new user auto-populates NotificationPreference rows via init_new_user_preferences."""

    def _make_user(self) -> BorrowdUser:
        return BorrowdUser.objects.create_user(
            username="fresh", email="fresh@example.com", password="password"
        )

    def test_creates_rows_for_all_notification_types(self) -> None:
        """Every NotificationType value gets a preference row on signup."""
        user = self._make_user()
        pref_types = set(
            NotificationPreference.objects.filter(user=user).values_list(
                "notification_type", flat=True
            )
        )
        self.assertEqual(pref_types, set(NotificationType.values))

    def test_mandatory_types_are_enabled_by_default(self) -> None:
        """Mandatory types start with in_app and email enabled."""
        user = self._make_user()
        for ntype in NotificationType.mandatory_types():
            pref = NotificationPreference.objects.get(
                user=user, notification_type=ntype.value
            )
            self.assertTrue(pref.in_app_enabled, f"{ntype} in_app should be enabled")
            self.assertTrue(pref.email_enabled, f"{ntype} email should be enabled")

    def test_optional_types_are_disabled_by_default(self) -> None:
        """Optional types start with in_app and email Enabled, except the
        email-excluded onboarding nudges, which start with email off."""
        user = self._make_user()
        mandatory = NotificationType.mandatory_types()
        email_excluded = NotificationType.email_excluded_types()
        for ntype in NotificationType:
            if ntype in mandatory:
                continue
            pref = NotificationPreference.objects.get(
                user=user, notification_type=ntype.value
            )
            self.assertTrue(pref.in_app_enabled, f"{ntype} in_app should be Enabled")
            if ntype in email_excluded:
                self.assertFalse(
                    pref.email_enabled, f"{ntype} email should be disabled"
                )
            else:
                self.assertTrue(pref.email_enabled, f"{ntype} email should be Enabled")

    def test_push_disabled_for_all_types(self) -> None:
        """Push is off for every type at signup."""
        user = self._make_user()
        self.assertFalse(
            NotificationPreference.objects.filter(user=user, push_enabled=True).exists()
        )


class BulkToggleCreatesRowsTests(TestCase):
    """bulk_toggle_preferences creates preference rows when they don't already exist."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def test_bulk_enable_creates_rows_for_deleted_types(self) -> None:
        """Bulk-enabling a category creates rows for types that had been deleted."""
        optional_loans = [
            NotificationType.ITEM_REQUEST_ACCEPTED.value,
            NotificationType.ITEM_REQUEST_DENIED.value,
        ]
        NotificationPreference.objects.filter(
            user=self.user, notification_type__in=optional_loans
        ).delete()

        response = self.client.post(
            "/settings/notifications/bulk-toggle/",
            {"scope": "loans", "channel": "EMAIL", "enabled": "true"},
        )
        self.assertEqual(response.status_code, 204)

        for ntype_value in optional_loans:
            pref = NotificationPreference.objects.get(
                user=self.user, notification_type=ntype_value
            )
            self.assertTrue(
                pref.email_enabled, f"{ntype_value} email should be enabled"
            )

    def test_created_rows_use_the_sender_defaults_for_other_channels(self) -> None:
        """A row created by a toggle matches what the sender would create,
        so an email-excluded type keeps email off when in-app is toggled."""
        NotificationPreference.objects.filter(
            user=self.user,
            notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value,
        ).delete()

        response = self.client.post(
            "/settings/notifications/bulk-toggle/",
            {"scope": "onboarding", "channel": "APP", "enabled": "true"},
        )
        self.assertEqual(response.status_code, 204)

        pref = NotificationPreference.objects.get(
            user=self.user,
            notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value,
        )
        self.assertTrue(pref.in_app_enabled)
        self.assertFalse(pref.email_enabled)
        self.assertFalse(pref.push_enabled)


class NormalizeMixedCategoryPreferencesMigrationTests(TestCase):
    """The 0018 migration turns on the off events in any row and channel
    whose switch controls some on and some off events, and leaves rows whose
    events are all off alone."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )

    def _set(self, ntype: NotificationType, **fields: bool) -> None:
        NotificationPreference.objects.filter(
            user=self.user, notification_type=ntype.value
        ).update(**fields)

    def _get(self, ntype: NotificationType) -> NotificationPreference:
        return NotificationPreference.objects.get(
            user=self.user, notification_type=ntype.value
        )

    def _migrate(self) -> None:
        from django.apps import apps as live_apps

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0018_normalize_mixed_category_preferences"
        )
        migration_module.normalize_mixed_category_preferences(live_apps, None)

    def test_turns_on_the_off_events_in_a_mixed_row(self) -> None:
        self._set(NotificationType.ITEM_REQUEST_DENIED, email_enabled=False)
        self._set(NotificationType.ITEM_DISPUTED, in_app_enabled=False)

        self._migrate()

        self.assertTrue(self._get(NotificationType.ITEM_REQUEST_DENIED).email_enabled)
        self.assertTrue(self._get(NotificationType.ITEM_DISPUTED).in_app_enabled)

    def test_leaves_a_row_that_is_all_off(self) -> None:
        optional_groups = [
            NotificationType.GROUP_MEMBER_JOINED,
            NotificationType.COMMUNITY_REQUEST_POSTED,
            NotificationType.GROUP_NEEDS_MODERATOR,
            NotificationType.MEMBERSHIP_APPROVED,
        ]
        for ntype in optional_groups:
            self._set(ntype, email_enabled=False)

        self._migrate()

        for ntype in optional_groups:
            self.assertFalse(self._get(ntype).email_enabled, ntype)

    def test_ignores_mandatory_and_email_excluded_types(self) -> None:
        """A mandatory type that's off doesn't make the row mixed, and an
        email-excluded type's email stays off."""
        self._set(NotificationType.MEMBERSHIP_PENDING, email_enabled=False)
        self._set(NotificationType.ITEM_ADDED_NEEDS_GROUP, in_app_enabled=False)

        self._migrate()

        self.assertFalse(self._get(NotificationType.MEMBERSHIP_PENDING).email_enabled)
        self.assertTrue(
            self._get(NotificationType.ITEM_ADDED_NEEDS_GROUP).in_app_enabled
        )
        for ntype in NotificationType.email_excluded_types():
            self.assertFalse(self._get(ntype).email_enabled, ntype)

    def test_turns_on_push_in_a_mixed_row(self) -> None:
        self._set(NotificationType.ITEM_SUBSCRIPTION, push_enabled=True)

        self._migrate()

        self.assertTrue(
            self._get(NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE).push_enabled
        )

    def test_leaves_push_off_when_the_row_is_all_off(self) -> None:
        self._migrate()

        self.assertFalse(
            NotificationPreference.objects.filter(
                user=self.user, push_enabled=True
            ).exists()
        )

    def test_creates_a_missing_row_that_needs_turning_on(self) -> None:
        """A missing row counts as its defaults (push off), so it's created
        with push on when the rest of its row has push on."""
        self._set(NotificationType.ITEM_SUBSCRIPTION, push_enabled=True)
        NotificationPreference.objects.filter(
            user=self.user,
            notification_type=NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE.value,
        ).delete()

        self._migrate()

        pref = self._get(NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE)
        self.assertTrue(pref.push_enabled)
        self.assertTrue(pref.in_app_enabled)
        self.assertTrue(pref.email_enabled)


class NotificationIconTests(TestCase):
    """_get_notification_icon picks a type's own icon over its row's."""

    def test_giveaway_types_keep_the_gift_icon(self) -> None:
        self.assertEqual(
            _get_notification_icon(NotificationType.GIVEAWAY_ACCEPTED, "loans"), "gift"
        )

    def test_community_request_types_keep_the_megaphone_icon(self) -> None:
        self.assertEqual(
            _get_notification_icon(NotificationType.COMMUNITY_REQUEST_POSTED, "groups"),
            "megaphone",
        )

    def test_other_types_use_their_category_icon(self) -> None:
        self.assertEqual(
            _get_notification_icon(NotificationType.ITEM_REQUESTED, "loans"),
            "arrows-right-left",
        )

    def test_unknown_type_uses_category_icon(self) -> None:
        self.assertEqual(_get_notification_icon(None, "groups"), "user-group")


class NotificationInboxViewTests(TestCase):
    """Tests for the notification inbox view and unread count."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def _make_notification(self, *, with_app_channel: bool) -> Notification:
        from notifications.signals import notify

        notify.send(
            self.user,
            recipient=[self.user],
            verb=NotificationType.ITEM_REQUESTED.value,
            description="test",
        )
        n = Notification.objects.filter(recipient=self.user).latest("timestamp")
        if with_app_channel:
            n.data = {
                "context": {},
                "icon": None,
                "channels": {"APP": {"status": "SUCCESS", "error": None}},
            }
            n.unread = True
        else:
            n.data = {
                "context": {},
                "icon": None,
                "channels": {"EMAIL": {"status": "SUCCESS", "error": None}},
            }
            n.unread = True
        n.save()
        NotificationMetadata.objects.update_or_create(
            notification=n,
            defaults={"visible_in_app": with_app_channel},
        )
        return n

    def test_unread_notification_count_only_includes_app_channel_notifications(
        self,
    ) -> None:
        """Notifications without APP channel don't inflate the unread badge count."""
        self._make_notification(with_app_channel=False)
        response = self.client.get("/notifications/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["unread_notification_count"], 0)

    def test_unread_notification_count_includes_app_channel_notifications(self) -> None:
        """Notifications with APP channel are counted in the unread badge."""
        self._make_notification(with_app_channel=True)
        response = self.client.get("/notifications/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["unread_notification_count"], 1)

    def test_notification_bell_count_returns_indicator_contents_only(self) -> None:
        """The poll endpoint must not return another polling wrapper."""
        self._make_notification(with_app_channel=True)

        response = self.client.get("/notifications/notification-count/")

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(
            response, "notifications/_notification_count_indicator.html"
        )
        self.assertContains(response, "badge-primary")
        self.assertContains(response, "1")
        self.assertNotContains(response, 'id="notification-indicator"')
        self.assertNotContains(response, "hx-trigger")
        self.assertNotContains(response, "notification-popup-content")

    def test_inbox_excludes_non_app_channel_notifications(self) -> None:
        """Notifications routed only to EMAIL don't appear in the inbox list."""
        self._make_notification(with_app_channel=False)
        response = self.client.get("/notifications/")
        self.assertEqual(response.context["page_obj"].paginator.count, 0)

    def test_inbox_includes_app_channel_notifications(self) -> None:
        """Notifications routed to APP appear in the inbox list."""
        self._make_notification(with_app_channel=True)
        response = self.client.get("/notifications/")
        self.assertEqual(response.context["page_obj"].paginator.count, 1)

    def test_notification_delete_button_uses_htmx_card_swap(self) -> None:
        """Rendered delete controls remove their card without a full-page redirect."""
        notification = self._make_notification(with_app_channel=True)

        response = self.client.get("/notifications/")

        self.assertContains(response, f'id="notification-card-{notification.pk}"')
        self.assertContains(
            response,
            f'hx-post="/notifications/{notification.pk}/delete/"',
        )
        self.assertContains(
            response,
            f'hx-target="#notification-card-{notification.pk}"',
        )
        self.assertContains(response, 'hx-swap="outerHTML swap:200ms"')

    def test_notification_mark_read_button_uses_htmx_card_swap(self) -> None:
        """Rendered mark-read controls update their card without a redirect."""
        notification = self._make_notification(with_app_channel=True)

        response = self.client.get("/notifications/")

        self.assertContains(
            response,
            f'hx-post="/notifications/{notification.pk}/read/"',
        )
        self.assertContains(
            response,
            f'hx-target="#notification-card-{notification.pk}"',
        )
        self.assertContains(
            response,
            "notification-card-reading",
        )

    def test_recent_notification_uses_relative_timestamp(self) -> None:
        """Notifications less than seven days old retain relative timestamps."""
        notification = self._make_notification(with_app_channel=True)
        Notification.objects.filter(pk=notification.pk).update(
            timestamp=timezone.now() - timedelta(days=6)
        )

        response = self.client.get("/notifications/")

        displayed = response.context["page_obj"].object_list[0]
        self.assertFalse(displayed.show_absolute_timestamp)

    def test_old_notification_uses_absolute_timestamp(self) -> None:
        """Notifications switch to an absolute date once seven days old."""
        notification = self._make_notification(with_app_channel=True)
        timestamp = timezone.now() - timedelta(days=8)
        Notification.objects.filter(pk=notification.pk).update(timestamp=timestamp)

        response = self.client.get("/notifications/")

        displayed = response.context["page_obj"].object_list[0]
        self.assertTrue(displayed.show_absolute_timestamp)
        local_timestamp = timezone.localtime(timestamp)
        expected_date = (
            f"{local_timestamp:%b} {local_timestamp.day}, {local_timestamp.year}"
        )
        self.assertContains(response, expected_date)

    def test_mark_notification_read_rejects_hidden_notification(self) -> None:
        """A notification outside the inbox cannot be changed via its read endpoint."""
        notification = self._make_notification(with_app_channel=False)

        response = self.client.post(f"/notifications/{notification.pk}/read/")

        self.assertEqual(response.status_code, 404)

    def test_mark_notification_read_htmx_returns_read_card(self) -> None:
        """HTMX mark-read returns the card re-rendered in its read state."""
        notification = self._make_notification(with_app_channel=True)

        response = self.client.post(
            f"/notifications/{notification.pk}/read/",
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        notification.refresh_from_db()
        self.assertFalse(notification.unread)
        self.assertContains(response, f'id="notification-card-{notification.pk}"')
        self.assertNotContains(response, "Mark as read")
        self.assertNotContains(response, "notification-card-reading")

    def test_mark_all_read_only_updates_visible_notifications(self) -> None:
        """Mark-all leaves non-app notification state untouched."""
        visible = self._make_notification(with_app_channel=True)
        hidden = self._make_notification(with_app_channel=False)

        response = self.client.post("/notifications/read-all/")

        self.assertEqual(response.status_code, 302)
        visible.refresh_from_db()
        hidden.refresh_from_db()
        self.assertFalse(visible.unread)
        self.assertTrue(hidden.unread)


class NotificationPopupViewTests(TestCase):
    """Tests for the header bell's dropdown popup."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def _make_notification(self) -> Notification:
        from notifications.signals import notify

        notify.send(
            self.user,
            recipient=[self.user],
            verb=NotificationType.ITEM_REQUESTED.value,
            description="test",
        )
        n = Notification.objects.filter(recipient=self.user).latest("timestamp")
        n.data = {
            "context": {},
            "icon": None,
            "channels": {"APP": {"status": "SUCCESS", "error": None}},
        }
        n.unread = True
        n.save()
        NotificationMetadata.objects.update_or_create(
            notification=n,
            defaults={"visible_in_app": True},
        )
        return n

    def test_popup_shows_up_to_ten_notifications(self) -> None:
        """PRD AC 6.1: the dropdown shows the most recent 10 notifications."""
        for _ in range(12):
            self._make_notification()

        response = self.client.get("/notifications/popup/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["notifications"]), 10)


class NotificationDeleteTests(TestCase):
    """Tests for remove_app_notification and remove_all_app_notifications."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def _make_app_notification(self) -> Notification:
        from notifications.signals import notify

        notify.send(
            self.user,
            recipient=[self.user],
            verb=NotificationType.ITEM_REQUESTED.value,
            description="test",
        )
        n = Notification.objects.filter(recipient=self.user).latest("timestamp")
        n.data = {
            "context": {},
            "icon": None,
            "channels": {"APP": {"status": "SUCCESS", "error": None}},
        }
        n.unread = True
        n.save()
        NotificationMetadata.objects.update_or_create(
            notification=n,
            defaults={"visible_in_app": True},
        )
        return n

    def test_remove_notification_hides_app_metadata(self) -> None:
        """Deleting a notification hides it without changing dispatch data."""
        n = self._make_app_notification()
        response = self.client.post(f"/notifications/{n.pk}/delete/")
        self.assertEqual(response.status_code, 302)
        n.refresh_from_db()
        n.borrowd_metadata.refresh_from_db()
        self.assertFalse(n.borrowd_metadata.visible_in_app)
        self.assertIn("APP", (n.data or {}).get("channels", {}))
        self.assertFalse(n.unread)

    def test_remove_notification_htmx_returns_oob_badge_update(self) -> None:
        """HTMX deletion removes the card (an empty main swap, since there's
        no notification content left to show) without forcing a full-page
        redirect, and carries an out-of-band header badge update so the
        unread count refreshes immediately instead of waiting for the next
        30s poll.
        """
        n = self._make_app_notification()

        response = self.client.post(
            f"/notifications/{n.pk}/delete/",
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, f'id="notification-card-{n.pk}"')
        self.assertContains(response, 'id="notification-indicator"')
        self.assertContains(response, 'hx-swap-oob="true"')
        n.refresh_from_db()
        n.borrowd_metadata.refresh_from_db()
        self.assertFalse(n.borrowd_metadata.visible_in_app)
        self.assertFalse(n.unread)

    def test_remove_notification_disappears_from_inbox(self) -> None:
        """After deletion, the notification no longer appears in the inbox list."""
        n = self._make_app_notification()
        self.client.post(f"/notifications/{n.pk}/delete/")
        response = self.client.get("/notifications/")
        self.assertEqual(response.context["page_obj"].paginator.count, 0)

    def test_remove_all_notifications_clears_inbox(self) -> None:
        """Delete-all removes every APP notification from the inbox."""
        self._make_app_notification()
        self._make_app_notification()
        response = self.client.post("/notifications/delete-all/")
        self.assertEqual(response.status_code, 302)
        inbox_response = self.client.get("/notifications/")
        self.assertEqual(inbox_response.context["page_obj"].paginator.count, 0)

    def test_remove_notification_from_other_user_returns_404(self) -> None:
        """Cannot delete another user's notification."""
        other = BorrowdUser.objects.create_user(
            username="other", email="other@example.com", password="password"
        )
        n = self._make_app_notification()
        self.client.force_login(other)
        response = self.client.post(f"/notifications/{n.pk}/delete/")
        self.assertEqual(response.status_code, 404)

    def test_remove_hidden_notification_returns_404(self) -> None:
        """A notification already hidden from the inbox cannot be removed again."""
        notification = self._make_app_notification()
        NotificationMetadata.objects.filter(notification=notification).update(
            visible_in_app=False
        )

        response = self.client.post(f"/notifications/{notification.pk}/delete/")

        self.assertEqual(response.status_code, 404)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SummaryDigestTests(TestCase):
    """Tests for NotificationService.send_pending_digests() and the management command."""

    def setUp(self) -> None:
        mail.outbox = []
        self.sender = BorrowdUser.objects.create_user(
            username="sender",
            email="sender@example.com",
            password="password",
            first_name="Alice",
        )
        self.recipient = BorrowdUser.objects.create_user(
            username="recipient",
            email="recipient@example.com",
            password="password",
            first_name="Bob",
        )

    def _make_pending_digest_notification(
        self,
        recipient: BorrowdUser | None = None,
        scheduled_for_delta: timedelta = timedelta(minutes=-5),
        status: str = "PENDING",
    ) -> Notification:
        """Insert a notification row carrying a summary_digest entry."""
        if recipient is None:
            recipient = self.recipient
        from django.contrib.contenttypes.models import ContentType

        ct = ContentType.objects.get_for_model(self.sender)
        n = Notification.objects.create(
            actor_content_type=ct,
            actor_object_id=str(self.sender.pk),
            recipient=recipient,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            description="Item request accepted",
        )
        Notification.objects.filter(pk=n.pk).update(
            data={
                "summary_digest": {
                    "recipient_id": recipient.pk,
                    "scheduled_for": (timezone.now() + scheduled_for_delta).isoformat(),
                    "status": status,
                }
            }
        )
        n.refresh_from_db()
        return n

    def test_returns_zero_with_no_pending_digests(self) -> None:
        """Returns 0 and sends no email when there are no pending digests."""
        sent = NotificationService.send_pending_digests()
        self.assertEqual(sent, 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_sends_email_for_due_pending_digest(self) -> None:
        """A pending digest past its scheduled_for time is emailed to the recipient."""
        self._make_pending_digest_notification()
        sent = NotificationService.send_pending_digests()
        self.assertEqual(sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.recipient.email])

    def test_marks_notification_success_after_send(self) -> None:
        """After a successful send the summary_digest.status on the row is SUCCESS."""
        n = self._make_pending_digest_notification()
        NotificationService.send_pending_digests()
        n.refresh_from_db()
        self.assertEqual(n.data["summary_digest"]["status"], "SUCCESS")

    def test_email_addresses_recipient_by_first_name(self) -> None:
        """The digest email body includes the recipient's first name."""
        self._make_pending_digest_notification()
        NotificationService.send_pending_digests()
        self.assertIn("Bob", mail.outbox[0].body)

    def test_skips_digest_not_yet_due(self) -> None:
        """A pending digest whose scheduled_for is still in the future is not sent."""
        self._make_pending_digest_notification(scheduled_for_delta=timedelta(hours=1))
        sent = NotificationService.send_pending_digests()
        self.assertEqual(sent, 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_skips_already_succeeded_digest(self) -> None:
        """A digest already marked SUCCESS is not re-sent."""
        self._make_pending_digest_notification(status="SUCCESS")
        sent = NotificationService.send_pending_digests()
        self.assertEqual(sent, 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_batches_multiple_notifications_per_recipient_into_one_email(self) -> None:
        """Multiple due digests for the same recipient are sent as a single email."""
        for _ in range(3):
            self._make_pending_digest_notification()
        sent = NotificationService.send_pending_digests()
        self.assertEqual(sent, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_sends_separate_email_per_recipient(self) -> None:
        """Each recipient with due digests gets their own email."""
        other = BorrowdUser.objects.create_user(
            username="other",
            email="other@example.com",
            password="p",
            first_name="Carol",
        )
        self._make_pending_digest_notification(recipient=self.recipient)
        self._make_pending_digest_notification(recipient=other)
        sent = NotificationService.send_pending_digests()
        self.assertEqual(sent, 2)
        self.assertEqual(len(mail.outbox), 2)
        sent_to = {m.to[0] for m in mail.outbox}
        self.assertEqual(sent_to, {self.recipient.email, other.email})

    def test_marks_notification_error_when_send_fails(self) -> None:
        """When send_mail raises, the row's summary_digest.status is set to ERROR."""
        n = self._make_pending_digest_notification()
        with patch(
            "borrowd_notifications.services.send_mail",
            side_effect=Exception("SMTP down"),
        ):
            NotificationService.send_pending_digests()
        n.refresh_from_db()
        self.assertEqual(n.data["summary_digest"]["status"], "ERROR")

    def test_failure_for_one_recipient_does_not_block_others(self) -> None:
        """A send failure for one recipient does not prevent digests for others."""
        other = BorrowdUser.objects.create_user(
            username="other2",
            email="other2@example.com",
            password="p",
            first_name="Dave",
        )
        n1 = self._make_pending_digest_notification(recipient=self.recipient)
        n2 = self._make_pending_digest_notification(recipient=other)

        call_count = 0

        def fail_first(*args: object, **kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("SMTP down")

        with patch("borrowd_notifications.services.send_mail", side_effect=fail_first):
            NotificationService.send_pending_digests()

        n1.refresh_from_db()
        n2.refresh_from_db()
        statuses = {
            n1.data["summary_digest"]["status"],
            n2.data["summary_digest"]["status"],
        }
        self.assertIn("ERROR", statuses)
        self.assertIn("SUCCESS", statuses)

    def test_notification_description_used_as_fallback_when_context_unavailable(
        self,
    ) -> None:
        """Falls back to notification.description when the template context can't be built."""
        self._make_pending_digest_notification()
        NotificationService.send_pending_digests()
        # No target set on the notification so context is empty; description is the fallback.
        self.assertIn("Item request accepted", mail.outbox[0].body)

    def test_management_command_outputs_sent_count(self) -> None:
        """The management command prints the number of digests sent."""
        from io import StringIO

        from django.core.management import call_command

        self._make_pending_digest_notification()
        out = StringIO()
        call_command("send_summary_digests", stdout=out)
        self.assertIn("1", out.getvalue())


class PushSubscribeEndpointAllowlistTests(TestCase):
    """Tests that subscribe_push only accepts endpoints from known push services.

    Endpoints are attacker-controlled input; PUSHNotificationStrategy.send() later
    POSTs to whatever URL is stored, so anything outside the vendor allowlist must
    be rejected here rather than persisted (see borrowd_notifications/channels.py).
    """

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def _subscribe(self, endpoint: str) -> HttpResponseBase:
        return self.client.post(
            "/push/subscribe/",
            data=json.dumps(
                {
                    "endpoint": endpoint,
                    "keys": {"p256dh": "test-p256dh", "auth": "test-auth"},
                }
            ),
            content_type="application/json",
        )

    def test_accepts_fcm_endpoint(self) -> None:
        """A real Firebase Cloud Messaging endpoint is accepted and stored."""
        endpoint = "https://fcm.googleapis.com/fcm/send/abc123"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_accepts_mozilla_endpoint(self) -> None:
        """A real Mozilla autopush endpoint is accepted and stored."""
        endpoint = "https://updates.push.services.mozilla.com/wpush/v2/abc123"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_accepts_apple_endpoint(self) -> None:
        """A real Apple web push endpoint is accepted and stored."""
        endpoint = "https://web.push.apple.com/abc123"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_accepts_windows_notify_subdomain(self) -> None:
        """A WNS endpoint on any *.notify.windows.com subdomain is accepted."""
        endpoint = "https://wns2-abc1.notify.windows.com/abc123"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_rejects_arbitrary_host(self) -> None:
        """An endpoint on a host outside the allowlist is rejected and not stored."""
        endpoint = "https://evil.example.com/abc123"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_rejects_internal_network_target(self) -> None:
        """An endpoint targeting an internal/link-local address is rejected (SSRF guard)."""
        endpoint = "https://169.254.169.254/latest/meta-data/"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_rejects_non_https_scheme(self) -> None:
        """A plain-http endpoint is rejected even if the host would otherwise match."""
        endpoint = "http://fcm.googleapis.com/fcm/send/abc123"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_rejects_lookalike_host_with_allowed_domain_as_path(self) -> None:
        """A host that merely contains an allowed domain in its path is rejected."""
        endpoint = "https://evil.example.com/fcm.googleapis.com"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_rejects_lookalike_host_with_allowed_domain_as_subdomain_prefix(
        self,
    ) -> None:
        """A host with an allowed domain as a prefix of a different domain is rejected."""
        endpoint = "https://fcm.googleapis.com.evil.example.com/abc123"
        response = self._subscribe(endpoint)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushSubscription.objects.filter(endpoint=endpoint).exists())

    def test_rejects_non_string_endpoint(self) -> None:
        """A non-string endpoint (e.g. a JSON number) returns 400, not a 500."""
        response = self.client.post(
            "/push/subscribe/",
            data=json.dumps(
                {
                    "endpoint": 12345,
                    "keys": {"p256dh": "test-p256dh", "auth": "test-auth"},
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_second_user_subscribing_same_endpoint_keeps_first_users_row(
        self,
    ) -> None:
        """Two users can share a physical endpoint (e.g. a shared browser)
        without either one's subscription being reassigned to the other."""
        endpoint = "https://fcm.googleapis.com/fcm/send/shared123"
        self._subscribe(endpoint)
        first_subscription = PushSubscription.objects.get(
            user=self.user, endpoint=endpoint
        )

        other_user = BorrowdUser.objects.create_user(
            username="other", email="other@example.com", password="password"
        )
        self.client.force_login(other_user)
        response = self.client.post(
            "/push/subscribe/",
            data=json.dumps(
                {
                    "endpoint": endpoint,
                    "keys": {"p256dh": "other-p256dh", "auth": "other-auth"},
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201)
        first_subscription.refresh_from_db()
        self.assertEqual(first_subscription.user, self.user)
        self.assertEqual(first_subscription.p256dh, "test-p256dh")
        self.assertTrue(
            PushSubscription.objects.filter(
                user=other_user, endpoint=endpoint, p256dh="other-p256dh"
            ).exists()
        )


@override_settings(
    VAPID_PRIVATE_KEY="test-private-key", VAPID_PUBLIC_KEY="test-public-key"
)
class PUSHNotificationStrategyTests(TransactionTestCase):
    """Tests for PUSHNotificationStrategy.send(), the web-push delivery path."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )
        self.item = Item.objects.create(
            name="Test Item",
            description="A test item",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        NotificationPreference.objects.update_or_create(
            user=self.borrower,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            defaults={
                "in_app_enabled": False,
                "email_enabled": False,
                "push_enabled": True,
            },
        )
        PushSubscription.objects.create(
            user=self.borrower,
            endpoint="https://fcm.googleapis.com/fcm/send/test-device",
            p256dh="test-p256dh",
            auth="test-auth",
        )

    def _trigger_accepted(self) -> Notification:
        Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=TransactionStatus.ACCEPTED,
            created_by=self.borrower,
            updated_by=self.owner,
        )
        n = Notification.objects.get(
            recipient=self.borrower,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
        )
        n.refresh_from_db()
        return n

    def test_template_keyerror_falls_back_to_description_not_raw_enum(self) -> None:
        """If the in-app template can't be formatted, the push body falls back to the
        notification's description rather than serializing the NotificationType member."""
        notification = self._trigger_accepted()
        payload = NotificationPayload(
            notification=notification,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED,
            template_name=str(NotificationType.ITEM_REQUEST_ACCEPTED),
            data=NotificationData.create({}, {ChannelType.PUSH}),
        )

        with patch("borrowd_notifications.channels.webpush") as mock_webpush:
            PUSHNotificationStrategy().send(payload)

        sent_data = json.loads(mock_webpush.call_args.kwargs["data"])
        self.assertEqual(sent_data["body"], notification.description)

    def test_webpush_failure_is_recorded_and_reported_to_sentry(self) -> None:
        """A webpush() failure marks the PUSH channel ERROR and reaches Sentry, matching
        the parity every other NotificationStrategy has with NotificationService._dispatch."""
        with (
            patch(
                "borrowd_notifications.channels.webpush",
                side_effect=RuntimeError("push service unreachable"),
            ),
            patch(
                "borrowd_notifications.services.sentry_sdk.capture_exception"
            ) as mock_capture,
        ):
            notification = self._trigger_accepted()

        results = NotificationService._channel_results(notification)
        self.assertEqual(results.get("PUSH", {}).get("status"), "ERROR")
        self.assertTrue(mock_capture.called)

    def test_no_subscription_recorded_as_not_subscribed_not_error(self) -> None:
        """A user with the PUSH preference enabled but no completed browser
        subscription is a normal transitional state, not a delivery failure —
        it must not be recorded as ERROR or reach Sentry."""
        PushSubscription.objects.filter(user=self.borrower).delete()

        with patch(
            "borrowd_notifications.services.sentry_sdk.capture_exception"
        ) as mock_capture:
            notification = self._trigger_accepted()

        results = NotificationService._channel_results(notification)
        self.assertEqual(results.get("PUSH", {}).get("status"), "NOT_SUBSCRIBED")
        self.assertIsNone(results.get("PUSH", {}).get("error"))
        self.assertFalse(mock_capture.called)

    def test_one_of_several_devices_failing_still_succeeds_the_channel(self) -> None:
        """If N of a user's devices succeed and only one fails, the channel as a
        whole is still SUCCESS (the user was notified elsewhere) — the failure
        is captured in partial_errors rather than dragging the channel to ERROR."""
        PushSubscription.objects.create(
            user=self.borrower,
            endpoint="https://fcm.googleapis.com/fcm/send/second-device",
            p256dh="second-p256dh",
            auth="second-auth",
        )

        def _side_effect(*, subscription_info: dict[str, Any], **kwargs: Any) -> None:
            if subscription_info["endpoint"].endswith("second-device"):
                raise WebPushException("stale subscription")

        with (
            patch("borrowd_notifications.channels.webpush", side_effect=_side_effect),
            patch(
                "borrowd_notifications.services.sentry_sdk.capture_exception"
            ) as mock_capture,
        ):
            notification = self._trigger_accepted()

        results = NotificationService._channel_results(notification)
        self.assertEqual(results.get("PUSH", {}).get("status"), "SUCCESS")
        partial_errors = results.get("PUSH", {}).get("partial_errors")
        self.assertEqual(len(partial_errors), 1)
        self.assertIn("stale subscription", partial_errors[0])
        self.assertFalse(mock_capture.called)

    def test_all_devices_failing_still_marks_channel_error(self) -> None:
        """With only one device (as in setUp), that one failure is still 100% of
        subscriptions, so the channel is correctly marked ERROR."""
        with patch(
            "borrowd_notifications.channels.webpush",
            side_effect=WebPushException("push service unreachable"),
        ):
            notification = self._trigger_accepted()

        results = NotificationService._channel_results(notification)
        self.assertEqual(results.get("PUSH", {}).get("status"), "ERROR")

    def test_icon_url_is_resolved_via_static_helper(self) -> None:
        """The icon URL must go through Django's static() resolution rather than a
        hardcoded `/static/` path, so it stays correct if static storage config
        changes (e.g. the S3-backed media setup already used in prod)."""
        notification = self._trigger_accepted()
        payload = NotificationPayload(
            notification=notification,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED,
            template_name=str(NotificationType.ITEM_REQUEST_ACCEPTED),
            data=NotificationData.create({}, {ChannelType.PUSH}),
        )

        with patch("borrowd_notifications.channels.webpush") as mock_webpush:
            PUSHNotificationStrategy().send(payload)

        sent_data = json.loads(mock_webpush.call_args.kwargs["data"])
        expected_icon = settings.BASE_URL.rstrip("/") + static("icon.svg")
        self.assertEqual(sent_data["icon"], expected_icon)

    def test_webpush_call_has_a_bounded_timeout(self) -> None:
        """webpush() must never be called without a timeout — pywebpush defaults to
        blocking forever, which would tie up a gunicorn worker indefinitely on an
        unresponsive push vendor."""
        notification = self._trigger_accepted()
        payload = NotificationPayload(
            notification=notification,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED,
            template_name=str(NotificationType.ITEM_REQUEST_ACCEPTED),
            data=NotificationData.create(
                {"item_owner_name": "Owner", "item_name": "Test Item"},
                {ChannelType.PUSH},
            ),
        )

        with patch("borrowd_notifications.channels.webpush") as mock_webpush:
            PUSHNotificationStrategy().send(payload)

        timeout = mock_webpush.call_args.kwargs["timeout"]
        self.assertIsNotNone(timeout)
        self.assertLessEqual(timeout, 10)

    @override_settings(VAPID_PRIVATE_KEY="", VAPID_PUBLIC_KEY="")
    def test_missing_vapid_keys_skips_delivery_without_calling_webpush(self) -> None:
        """An unconfigured deployment must fail quietly and audibly (one ERROR,
        one log line) rather than calling webpush() and hitting pywebpush/py_vapid
        with an invalid key for every subscription on every send."""
        notification = self._trigger_accepted()
        payload = NotificationPayload(
            notification=notification,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED,
            template_name=str(NotificationType.ITEM_REQUEST_ACCEPTED),
            data=NotificationData.create({}, {ChannelType.PUSH}),
        )

        with patch("borrowd_notifications.channels.webpush") as mock_webpush:
            PUSHNotificationStrategy().send(payload)

        mock_webpush.assert_not_called()
        self.assertEqual(
            payload.data.channels[ChannelType.PUSH].status, NotificationState.ERROR
        )


class NotificationActionUrlTests(TestCase):
    """Destinations for each supported notification action-object model."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.group = BorrowdGroup.objects.create_group(
            name="Test Group", created_by=self.user, updated_by=self.user
        )
        self.item = Item.objects.create(
            name="Drill",
            owner=self.user,
            created_by=self.user,
            updated_by=self.user,
        )

    def _notification_for(self, action_object: Any) -> Notification:
        from notifications.signals import notify

        notify.send(
            self.user,
            recipient=[self.user],
            verb=NotificationType.ITEM_REQUESTED.value,
            action_object=action_object,
            description="test",
        )
        return Notification.objects.filter(recipient=self.user).latest("timestamp")

    def test_item_action_object_resolves_to_item_detail(self) -> None:
        notification = self._notification_for(self.item)
        self.assertEqual(
            _notification_action_url(notification), f"/items/{self.item.pk}/"
        )

    def test_soft_deleted_item_action_object_resolves_to_no_link(self) -> None:
        """ItemDetailView's default manager excludes soft-deleted items, so
        linking there would 404. item_card.html already treats a removed
        item as non-clickable (pointer-events-none) elsewhere in the app;
        match that instead of producing a dead link."""
        self.item.deleted_at = timezone.now()
        self.item.save(update_fields=["deleted_at"])
        notification = self._notification_for(self.item)
        self.assertIsNone(_notification_action_url(notification))

    def test_membership_action_object_resolves_to_group_detail(self) -> None:
        membership = Membership.objects.get(user=self.user, group=self.group)
        notification = self._notification_for(membership)
        self.assertEqual(
            _notification_action_url(notification), f"/groups/{self.group.pk}/"
        )

    def test_group_action_object_resolves_to_group_detail(self) -> None:
        """Regression test: GROUP_NEEDS_MODERATOR (borrowd_groups/signals.py)
        sets action_object=group directly, not a Membership."""
        notification = self._notification_for(self.group)
        self.assertEqual(
            _notification_action_url(notification), f"/groups/{self.group.pk}/"
        )

    def test_soft_deleted_group_action_object_resolves_to_no_link(self) -> None:
        """A soft-deleted group's detail page isn't guaranteed reachable, so
        (matching the soft-deleted item case) the card should render
        non-clickable rather than link to a group that may 404 or 403."""
        self.group.deleted_at = timezone.now()
        self.group.save(update_fields=["deleted_at"])
        notification = self._notification_for(self.group)
        self.assertIsNone(_notification_action_url(notification))

    def test_membership_action_object_with_soft_deleted_group_resolves_to_no_link(
        self,
    ) -> None:
        """Same soft-delete guard, one hop out via the membership's group."""
        self.group.deleted_at = timezone.now()
        self.group.save(update_fields=["deleted_at"])
        membership = Membership.objects.get(user=self.user, group=self.group)
        notification = self._notification_for(membership)
        self.assertIsNone(_notification_action_url(notification))

    def test_unrecognized_action_object_resolves_to_no_link(self) -> None:
        """A recipient user (or any other model) as action_object has no
        known destination -- this is the expected safe fallback, not a bug."""
        notification = self._notification_for(self.user)
        self.assertIsNone(_notification_action_url(notification))


class GroupNeedsModeratorNotificationLinkTests(TestCase):
    """End-to-end regression test for the real GROUP_NEEDS_MODERATOR gap:
    the last moderator leaving a group notifies remaining members with
    action_object=group, which _notification_action_url must resolve."""

    def test_last_moderator_leaving_produces_a_clickable_notification(self) -> None:
        creator = BorrowdUser.objects.create_user(
            username="creator", email="creator@example.com", password="password"
        )
        member = BorrowdUser.objects.create_user(
            username="member", email="member@example.com", password="password"
        )
        group = BorrowdGroup.objects.create_group(
            name="Test Group",
            created_by=creator,
            updated_by=creator,
            membership_requires_approval=False,
        )
        group.add_user(member)

        group.remove_user(creator, bypass_last_moderator_check=True)

        notification = Notification.objects.get(
            recipient=member, verb=NotificationType.GROUP_NEEDS_MODERATOR.value
        )
        self.assertEqual(_notification_action_url(notification), f"/groups/{group.pk}/")


class NewMessagePushPreferenceTests(TestCase):
    """Message notifications follow the standard opt-in push preference."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="push-excluded", email="push-excluded@example.com", password="x"
        )
        self.client.force_login(self.user)

    def test_push_starts_disabled(self) -> None:
        preference = NotificationPreference.objects.get(
            user=self.user,
            notification_type=NotificationType.NEW_MESSAGE.value,
        )

        channels = NotificationService._get_enabled_channels(
            self.user, NotificationType.NEW_MESSAGE
        )

        self.assertFalse(preference.push_enabled)
        self.assertNotIn(ChannelType.PUSH, channels)
        self.assertEqual(channels, {ChannelType.APP, ChannelType.EMAIL})

    def test_bulk_toggle_can_enable_push(self) -> None:
        response = self.client.post(
            reverse("notification-bulk-toggle"),
            {"scope": "messages", "channel": ChannelType.PUSH.value, "enabled": "true"},
        )

        self.assertEqual(response.status_code, 204)
        pref = NotificationPreference.objects.get(
            user=self.user, notification_type=NotificationType.NEW_MESSAGE.value
        )
        self.assertTrue(pref.push_enabled)

    @override_settings(
        MESSAGING_ENABLED=True,
        VAPID_PRIVATE_KEY="test-private-key",
        VAPID_PUBLIC_KEY="test-public-key",
    )
    def test_preferences_page_offers_a_push_toggle(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertContains(
            response,
            "bulkToggle('messages', 'PUSH', 'push', $event.target.checked)",
        )
        self.assertContains(response, 'aria-label="Messages, Push"')

    @override_settings(
        MESSAGING_ENABLED=True, VAPID_PRIVATE_KEY="", VAPID_PUBLIC_KEY=""
    )
    def test_preferences_page_hides_push_without_vapid_keys(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertFalse(response.context["push_available"])
        self.assertNotContains(response, "'PUSH', 'push'")
        self.assertNotContains(response, "Enable browser notifications")


class MessageCategoryVisibilityTests(TestCase):
    """The Messages toggles follow the messaging feature flag."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="prefs-viewer", email="prefs-viewer@example.com", password="x"
        )
        self.client.force_login(self.user)

    @override_settings(MESSAGING_ENABLED=True)
    def test_the_category_shows_while_messaging_is_on(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertContains(response, "New messages in your conversations.")
        self.assertIn(
            NotificationType.NEW_MESSAGE.value, response.context["prefs_json"]
        )

    @override_settings(MESSAGING_ENABLED=False)
    def test_the_category_is_hidden_while_messaging_is_off(self) -> None:
        response = self.client.get(reverse("notification-preferences"))

        self.assertNotContains(response, "New messages in your conversations.")
        self.assertNotIn(
            NotificationType.NEW_MESSAGE.value, response.context["prefs_json"]
        )


class NewMessageFixture(TestCase):
    """A two-person conversation about one Item, and helpers to talk in it.

    Carries no tests of its own; the classes below supply those.
    """

    def setUp(self) -> None:
        self.lender = BorrowdUser.objects.create_user(
            username="nm-lender", email="nm-lender@example.com", password="x"
        )
        self.lender.first_name = "Ada"
        self.lender.save()
        self.borrower = BorrowdUser.objects.create_user(
            username="nm-borrower", email="nm-borrower@example.com", password="x"
        )
        self.borrower.first_name = "Grace"
        self.borrower.save()
        self.item = Item.objects.create(
            name="Drill",
            description="A drill",
            owner=self.lender,
            created_by=self.lender,
            updated_by=self.lender,
        )
        self.thread = ChatThread.objects.create(
            item=self.item,
            lender=self.lender,
            borrower=self.borrower,
            created_by=self.borrower,
            updated_by=self.borrower,
        )

    def new_message_notifications(self) -> Any:
        return Notification.objects.filter(verb=NotificationType.NEW_MESSAGE.value)

    def store(self, sender: BorrowdUser, body: str = "Free Saturday?") -> Message:
        """Store a fixture message without running messaging integrations."""
        return Message.objects.create(thread=self.thread, sender=sender, body=body)

    def send(
        self,
        sender: BorrowdUser,
        body: str = "Free Saturday?",
        *,
        thread: ChatThread | None = None,
    ) -> Message:
        """Send through the public messaging service and run commit callbacks."""
        with self.captureOnCommitCallbacks(execute=True):
            return MessagingService.send_message(thread or self.thread, sender, body)


@override_settings(MESSAGING_ENABLED=False)
class ConversationNudgeModelTests(NewMessageFixture):
    """Database rules for conversation-notification cycles."""

    def test_new_nudge_starts_active(self) -> None:
        message = self.store(self.borrower)

        nudge = ConversationNudge.objects.create(
            recipient=self.lender,
            thread=self.thread,
            latest_message=message,
        )

        self.assertEqual(nudge.status, ConversationNudgeStatus.ACTIVE)
        self.assertIsNone(nudge.cleared_at)

    def test_recipient_has_only_one_active_nudge_per_conversation(self) -> None:
        first_message = self.store(self.borrower, "Free Saturday?")
        second_message = self.store(self.borrower, "Or Sunday?")
        ConversationNudge.objects.create(
            recipient=self.lender,
            thread=self.thread,
            latest_message=first_message,
        )

        with self.assertRaises(IntegrityError), atomic():
            ConversationNudge.objects.create(
                recipient=self.lender,
                thread=self.thread,
                latest_message=second_message,
            )

    def test_cleared_nudge_allows_a_new_active_cycle(self) -> None:
        first_message = self.store(self.borrower, "Free Saturday?")
        first_nudge = ConversationNudge.objects.create(
            recipient=self.lender,
            thread=self.thread,
            latest_message=first_message,
        )
        ConversationNudge.objects.filter(pk=first_nudge.pk).update(
            status=ConversationNudgeStatus.CLEARED,
            cleared_at=timezone.now(),
        )
        second_message = self.store(self.borrower, "Or Sunday?")

        second_nudge = ConversationNudge.objects.create(
            recipient=self.lender,
            thread=self.thread,
            latest_message=second_message,
        )

        self.assertEqual(second_nudge.status, ConversationNudgeStatus.ACTIVE)
        self.assertEqual(ConversationNudge.objects.count(), 2)

    def test_each_participant_can_have_an_active_nudge(self) -> None:
        borrower_message = self.store(self.borrower)
        lender_message = self.store(self.lender)

        ConversationNudge.objects.create(
            recipient=self.lender,
            thread=self.thread,
            latest_message=borrower_message,
        )
        ConversationNudge.objects.create(
            recipient=self.borrower,
            thread=self.thread,
            latest_message=lender_message,
        )

        self.assertEqual(
            ConversationNudge.objects.filter(
                thread=self.thread,
                status=ConversationNudgeStatus.ACTIVE,
            ).count(),
            2,
        )

    def test_cleared_nudge_requires_clear_time(self) -> None:
        message = self.store(self.borrower)

        with self.assertRaises(IntegrityError), atomic():
            ConversationNudge.objects.create(
                recipient=self.lender,
                thread=self.thread,
                latest_message=message,
                status=ConversationNudgeStatus.CLEARED,
            )


@override_settings(MESSAGING_ENABLED=True)
class NewMessageNotificationTests(NewMessageFixture):
    """Nudging the other participant when a message arrives."""

    def test_a_message_from_an_outsider_is_refused(self) -> None:
        outsider = BorrowdUser.objects.create_user(
            username="nm-outsider", email="nm-outsider@example.com", password="x"
        )
        message = self.store(outsider)

        with self.assertRaises(NotThreadParticipant):
            create_or_refresh_message_notification(message)

    def test_storing_a_message_directly_does_not_run_integrations(self) -> None:
        self.store(self.borrower)

        self.assertFalse(self.new_message_notifications().exists())
        self.assertFalse(ConversationNudge.objects.exists())

    def test_the_other_participant_is_notified(self) -> None:
        message = self.send(self.borrower)

        notification = self.new_message_notifications().get()
        nudge = ConversationNudge.objects.get()
        self.assertEqual(notification.recipient, self.lender)
        self.assertEqual(notification.actor, self.borrower)
        self.assertEqual(notification.action_object, self.thread)
        self.assertEqual(notification.target, nudge)
        self.assertEqual(nudge.latest_message, message)

    def test_the_sender_is_never_notified(self) -> None:
        self.send(self.borrower)

        self.assertFalse(
            self.new_message_notifications().filter(recipient=self.borrower).exists()
        )

    def test_a_system_notice_notifies_nobody(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            Message.objects.create(
                thread=self.thread,
                sender=self.lender,
                body="This conversation was closed.",
                is_system=True,
            )

        self.assertFalse(self.new_message_notifications().exists())
        self.assertFalse(ConversationNudge.objects.exists())

    def test_editing_a_message_does_not_notify_again(self) -> None:
        message = self.send(self.borrower)
        with self.captureOnCommitCallbacks(execute=True):
            message.body = "Free Sunday?"
            message.save()

        self.assertEqual(self.new_message_notifications().count(), 1)

    @override_settings(MESSAGING_ENABLED=False)
    def test_nothing_is_sent_while_messaging_is_off(self) -> None:
        message = self.store(self.borrower)
        create_or_refresh_message_notification(message)

        self.assertFalse(self.new_message_notifications().exists())
        self.assertFalse(ConversationNudge.objects.exists())

    def test_the_lender_can_notify_the_borrower_too(self) -> None:
        self.send(self.lender, "Yes, any time after Friday.")

        notification = self.new_message_notifications().get()
        self.assertEqual(notification.recipient, self.borrower)

    def test_the_copy_names_the_sender_and_the_item(self) -> None:
        self.send(self.borrower)

        notification = self.new_message_notifications().get()
        self.assertEqual(
            notification.description, "Grace sent you a message about Drill"
        )

    def sent_email_bodies(self) -> tuple[str, str]:
        """Return the plain-text and HTML bodies of the only email sent."""
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        assert isinstance(email, EmailMultiAlternatives)
        return str(email.body), str(email.alternatives[0][0])

    def test_the_email_includes_the_message_text(self) -> None:
        mail.outbox.clear()
        self.send(self.borrower, "Free Saturday?\nI can't do Sunday.")

        text, html = self.sent_email_bodies()
        self.assertIn("Free Saturday?\nI can't do Sunday.", text)
        self.assertIn("Free Saturday?<br>I can&#x27;t do Sunday.", html)
        self.assertIn('/email/logo.png"', html)
        self.assertIn(reverse("chat-thread-detail", args=[self.thread.pk]), html)

    def test_markup_in_a_message_is_escaped_in_the_html_email(self) -> None:
        mail.outbox.clear()
        self.send(self.borrower, "<b>Free</b> & easy")

        text, html = self.sent_email_bodies()
        self.assertIn("<b>Free</b> & easy", text)
        self.assertIn("&lt;b&gt;Free&lt;/b&gt; &amp; easy", html)
        self.assertNotIn("<b>Free</b>", html)

    def test_the_email_says_who_wrote_the_message(self) -> None:
        mail.outbox.clear()
        self.send(self.borrower)

        text, html = self.sent_email_bodies()
        self.assertIn("This message was written by Grace, not by Borrow'd.", text)
        self.assertIn("This message was written by Grace, not by Borrow’d.", html)

    def test_the_email_links_to_notification_settings(self) -> None:
        mail.outbox.clear()
        self.send(self.borrower)

        settings_url = settings.BASE_URL.rstrip("/") + reverse(
            "notification-preferences"
        )
        text, html = self.sent_email_bodies()
        self.assertIn(settings_url, text)
        self.assertIn(f'href="{settings_url}"', html)

    def test_the_email_templates_omit_the_quote_without_a_message(self) -> None:
        context = {"sender_name": "Grace", "item_name": "Drill"}
        for extension in ("txt", "html"):
            with self.subTest(extension=extension):
                body = render_to_string(
                    f"notifications/messages/new_message.{extension}", context
                )
                self.assertIn("Grace sent you a message about Drill.", body)
                self.assertNotIn("This message was written by", body)
                self.assertNotIn("border-left", body)

    def test_the_message_text_is_not_stored_on_the_notification(self) -> None:
        self.send(self.borrower, "Free Saturday?")

        notification = self.new_message_notifications().get()
        self.assertTrue(notification.emailed)
        self.assertNotIn("Free Saturday?", str(notification.data))

    def test_a_removed_item_still_produces_a_nudge(self) -> None:
        ChatThread.objects.filter(pk=self.thread.pk).update(item=None)
        self.thread.refresh_from_db()

        self.send(self.borrower)

        self.assertEqual(self.new_message_notifications().count(), 1)


@override_settings(MESSAGING_ENABLED=True)
class NewMessageCoalescingTests(NewMessageFixture):
    """One waiting nudge per conversation, refreshed rather than repeated."""

    def test_a_second_message_refreshes_instead_of_duplicating(self) -> None:
        self.send(self.borrower, "Free Saturday?")
        second = self.send(self.borrower, "Or Sunday?")

        notification = self.new_message_notifications().get()
        nudge = ConversationNudge.objects.get()
        self.assertEqual(notification.target, nudge)
        self.assertEqual(nudge.latest_message, second)
        self.assertEqual(notification.timestamp, second.created_at)

    def test_a_burst_stays_one_notification(self) -> None:
        for index in range(5):
            self.send(self.borrower, f"Message {index}")

        self.assertEqual(self.new_message_notifications().count(), 1)

    def test_an_older_callback_does_not_move_the_nudge_backwards(self) -> None:
        with self.settings(MESSAGING_ENABLED=False):
            first = self.store(self.borrower, "Free Saturday?")
            second = self.store(self.borrower, "Or Sunday?")

        with self.captureOnCommitCallbacks(execute=True):
            create_or_refresh_message_notification(second)
            create_or_refresh_message_notification(first)

        notification = self.new_message_notifications().get()
        nudge = ConversationNudge.objects.get()
        self.assertEqual(nudge.latest_message, second)
        self.assertEqual(notification.timestamp, second.created_at)

    def test_only_the_first_message_sends_an_email(self) -> None:
        mail.outbox.clear()
        self.send(self.borrower, "Free Saturday?")
        after_first = len(mail.outbox)
        self.send(self.borrower, "Or Sunday?")

        self.assertEqual(after_first, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_turning_notifications_back_on_delivers_the_next_message(self) -> None:
        preference, _ = NotificationPreference.objects.get_or_create(
            user=self.lender,
            notification_type=NotificationType.NEW_MESSAGE.value,
        )
        preference.in_app_enabled = preference.email_enabled = False
        preference.save()
        self.send(self.borrower, "Free Saturday?")
        mail.outbox.clear()

        preference.in_app_enabled = preference.email_enabled = True
        preference.save()
        self.send(self.borrower, "Or Sunday?")

        notification = self.new_message_notifications().get()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Or Sunday?", mail.outbox[0].body)
        self.assertTrue(notification.borrowd_metadata.visible_in_app)
        self.assertEqual(ConversationNudge.objects.count(), 1)

    def test_a_read_notification_does_not_get_reused(self) -> None:
        self.send(self.borrower, "Free Saturday?")
        first = self.new_message_notifications().get()
        first_nudge = ConversationNudge.objects.get()
        first.mark_as_read()

        self.send(self.borrower, "Or Sunday?")

        first_nudge.refresh_from_db()
        self.assertEqual(first_nudge.status, ConversationNudgeStatus.CLEARED)
        self.assertIsNotNone(first_nudge.cleared_at)
        self.assertEqual(ConversationNudge.objects.count(), 2)
        self.assertEqual(self.new_message_notifications().count(), 2)
        self.assertEqual(
            self.new_message_notifications().filter(unread=True).count(), 1
        )

    def test_a_read_notification_sends_a_fresh_email(self) -> None:
        self.send(self.borrower, "Free Saturday?")
        self.new_message_notifications().get().mark_as_read()
        mail.outbox.clear()

        self.send(self.borrower, "Or Sunday?")

        self.assertEqual(len(mail.outbox), 1)

    def test_each_conversation_keeps_its_own_notification(self) -> None:
        other_item = Item.objects.create(
            name="Ladder",
            description="A ladder",
            owner=self.lender,
            created_by=self.lender,
            updated_by=self.lender,
        )
        other_thread = ChatThread.objects.create(
            item=other_item,
            lender=self.lender,
            borrower=self.borrower,
            created_by=self.borrower,
            updated_by=self.borrower,
        )
        self.send(self.borrower, "About the drill")
        self.send(self.borrower, "About the ladder", thread=other_thread)

        self.assertEqual(self.new_message_notifications().count(), 2)

    def test_each_participant_keeps_their_own_notification(self) -> None:
        self.send(self.borrower, "Free Saturday?")
        self.send(self.lender, "Yes, after Friday.")

        self.assertEqual(
            self.new_message_notifications().filter(recipient=self.lender).count(), 1
        )
        self.assertEqual(
            self.new_message_notifications().filter(recipient=self.borrower).count(), 1
        )


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks.")
@override_settings(MESSAGING_ENABLED=False)
class ConcurrentMessageNotificationTests(TransactionTestCase):
    """Concurrent callbacks keep one active notification at the newest message."""

    def setUp(self) -> None:
        self.lender = BorrowdUser.objects.create_user(username="concurrent-lender")
        self.borrower = BorrowdUser.objects.create_user(username="concurrent-borrower")
        self.thread = ChatThread.objects.create(
            lender=self.lender,
            borrower=self.borrower,
            created_by=self.borrower,
            updated_by=self.borrower,
        )
        self.messages = [
            Message.objects.create(thread=self.thread, sender=self.borrower, body=body)
            for body in ("Free Saturday?", "Or Sunday?")
        ]
        NotificationPreference.objects.filter(
            user=self.lender,
            notification_type=NotificationType.NEW_MESSAGE.value,
        ).update(in_app_enabled=False, email_enabled=False)

    def test_concurrent_callbacks_keep_the_newest_message(self) -> None:
        ready = Barrier(2, timeout=10)

        def notify_for(message_id: int) -> None:
            close_old_connections()
            try:
                message = Message.objects.select_related("sender").get(pk=message_id)
                ready.wait()
                create_or_refresh_message_notification(message)
            finally:
                connections.close_all()

        with self.settings(MESSAGING_ENABLED=True):
            with ThreadPoolExecutor(max_workers=2) as executor:
                list(
                    executor.map(notify_for, [message.pk for message in self.messages])
                )

        nudge = ConversationNudge.objects.get()
        self.assertEqual(nudge.latest_message, self.messages[-1])
        self.assertEqual(
            Notification.objects.filter(
                verb=NotificationType.NEW_MESSAGE.value
            ).count(),
            1,
        )


@override_settings(MESSAGING_ENABLED=True)
class NewMessageReadSyncTests(NewMessageFixture):
    """Reading a conversation clears the notification it raised."""

    def read_through(self, reader: BorrowdUser, message: Message) -> None:
        mark_thread_read(self.thread, reader, through_message_id=message.pk)

    def test_reading_the_conversation_clears_the_notification(self) -> None:
        message = self.send(self.borrower)
        nudge = ConversationNudge.objects.get()

        self.read_through(self.lender, message)

        nudge.refresh_from_db()
        self.assertEqual(nudge.status, ConversationNudgeStatus.CLEARED)
        self.assertIsNotNone(nudge.cleared_at)
        self.assertFalse(self.new_message_notifications().filter(unread=True).exists())

    def test_a_late_acknowledgment_leaves_a_newer_notification_alone(self) -> None:
        first = self.send(self.borrower, "Free Saturday?")
        second = self.send(self.borrower, "Or Sunday?")

        # An acknowledgment for the older message arrives after the newer one.
        self.read_through(self.lender, first)

        notification = self.new_message_notifications().get()
        nudge = ConversationNudge.objects.get()
        self.assertTrue(notification.unread)
        self.assertEqual(notification.target, nudge)
        self.assertEqual(nudge.latest_message, second)
        self.assertEqual(nudge.status, ConversationNudgeStatus.ACTIVE)

    def test_catching_up_afterwards_clears_it(self) -> None:
        first = self.send(self.borrower, "Free Saturday?")
        second = self.send(self.borrower, "Or Sunday?")
        self.read_through(self.lender, first)

        self.read_through(self.lender, second)

        self.assertFalse(self.new_message_notifications().filter(unread=True).exists())

    def test_the_other_participants_notification_is_untouched(self) -> None:
        from_borrower = self.send(self.borrower, "Free Saturday?")
        self.send(self.lender, "Yes, after Friday.")

        self.read_through(self.lender, from_borrower)

        self.assertTrue(
            self.new_message_notifications()
            .filter(recipient=self.borrower, unread=True)
            .exists()
        )

    def test_reading_a_conversation_with_no_notification_is_harmless(self) -> None:
        message = self.send(self.borrower)
        self.new_message_notifications().get().mark_as_read()

        self.read_through(self.lender, message)

        self.assertFalse(self.new_message_notifications().filter(unread=True).exists())

    def test_a_repeated_acknowledgment_does_not_move_the_cursor_or_notification(
        self,
    ) -> None:
        message = self.send(self.borrower)
        self.read_through(self.lender, message)

        # The second call finds nothing to advance, so no signal is sent.
        self.read_through(self.lender, message)

        self.assertEqual(self.new_message_notifications().count(), 1)

    def test_the_read_endpoint_clears_it_too(self) -> None:
        message = self.send(self.borrower)
        self.client.force_login(self.lender)

        response = self.client.post(
            reverse("chat-thread-read", args=[self.thread.pk]),
            {"through": message.pk},
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(self.new_message_notifications().filter(unread=True).exists())

    def test_a_live_conversation_emails_only_the_first_message(self) -> None:
        mail.outbox.clear()
        for body in ("Free Saturday?", "Around ten?", "See you then."):
            message = self.send(self.borrower, body)
            self.read_through(self.lender, message)

        self.assertEqual(len(mail.outbox), 1)

    def test_a_recent_reader_still_gets_the_in_app_notification(self) -> None:
        first = self.send(self.borrower, "Free Saturday?")
        self.read_through(self.lender, first)
        mail.outbox.clear()

        self.send(self.borrower, "Around ten?")

        notification = self.new_message_notifications().get(unread=True)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(notification.borrowd_metadata.visible_in_app)

    def test_emails_again_once_the_last_read_message_is_old(self) -> None:
        first = self.send(self.borrower, "Free Saturday?")
        self.read_through(self.lender, first)
        Message.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - timedelta(minutes=6)
        )
        mail.outbox.clear()

        self.send(self.borrower, "Around ten?")

        self.assertEqual(len(mail.outbox), 1)

    def test_the_bell_refreshes_as_soon_as_a_conversation_is_read(self) -> None:
        """The read endpoint broadcasts messaging:read; the bell listens for it.

        Without this the bell waits for its 30s tick while the Messages count
        in the side nav has already updated.
        """
        self.client.force_login(self.lender)

        response = self.client.get(reverse("item-list"))

        # The pill's own trigger carries a bracket filter, so this exact string
        # can only be the bell's.
        self.assertContains(
            response,
            'hx-trigger="load, every 30s, messaging:read from:document, '
            'notifications:refresh from:document"',
        )


@override_settings(MESSAGING_ENABLED=True)
class NewMessageNotificationLinkTests(NewMessageFixture):
    """Links from new-message notifications to their conversations."""

    def test_new_message_notification_links_to_conversation(self) -> None:
        self.send(self.borrower)

        notification = self.new_message_notifications().get()

        self.assertEqual(
            _notification_action_url(notification),
            reverse("chat-thread-detail", args=[self.thread.pk]),
        )

    def test_archived_conversation_notification_remains_clickable(self) -> None:
        self.send(self.borrower)
        ChatThread.objects.filter(pk=self.thread.pk).update(archived_at=timezone.now())

        notification = self.new_message_notifications().get()

        self.assertEqual(
            _notification_action_url(notification),
            reverse("chat-thread-detail", args=[self.thread.pk]),
        )

    def test_conversation_action_object_is_prefetched(self) -> None:
        self.send(self.borrower)

        notifications = list(app_channel_qs(self.new_message_notifications()))

        with self.assertNumQueries(0):
            self.assertEqual(notifications[0].action_object, self.thread)


class JoinGroupNudgeNotificationTests(TestCase):
    """ITEM_ADDED_NEEDS_GROUP, fired by NotificationService.
    send_join_group_nudge_if_needed() from ItemCreateView.form_valid (see
    borrowd_items/tests/test_item_create_view.py for the view-level wiring
    test): nudges a groupless user to join a group after they add an item,
    at most once."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.category = ItemCategory.objects.create(name="Tools")

    def _create_item(self, name: str = "Drill") -> Item:
        item = Item.objects.create(
            name=name,
            description="A description",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        item.categories.add(self.category)
        NotificationService.send_join_group_nudge_if_needed(item)
        return item

    def _nudges(self) -> Any:
        return Notification.objects.filter(
            recipient=self.owner, verb=NotificationType.ITEM_ADDED_NEEDS_GROUP.value
        )

    def test_sent_when_groupless_user_adds_an_item(self) -> None:
        self._create_item()

        self.assertEqual(self._nudges().count(), 1)

    def test_not_sent_when_user_already_has_an_active_group(self) -> None:
        # create_group's own post_save signal already adds created_by as an
        # active member.
        BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.owner,
            updated_by=self.owner,
            membership_requires_approval=False,
        )

        self._create_item()

        self.assertEqual(self._nudges().count(), 0)

    def test_not_sent_again_for_a_second_groupless_item(self) -> None:
        self._create_item("Drill")
        self._create_item("Saw")

        self.assertEqual(self._nudges().count(), 1)

    def test_sets_the_profile_flag_after_sending(self) -> None:
        self._create_item()

        self.owner.profile.refresh_from_db()
        self.assertTrue(self.owner.profile.join_group_nudge_sent)

    def test_not_sent_once_the_flag_is_already_set(self) -> None:
        """Covers a user who joined and later left every group: the flag,
        not current membership count alone, is what prevents a resend."""
        Profile.objects.filter(user=self.owner).update(join_group_nudge_sent=True)

        self._create_item()

        self.assertEqual(self._nudges().count(), 0)

    def test_action_object_is_the_item(self) -> None:
        item = self._create_item()

        notification = self._nudges().get()

        self.assertEqual(notification.action_object, item)

    def test_action_url_resolves_to_group_create(self) -> None:
        self._create_item()

        notification = self._nudges().get()

        self.assertEqual(
            _notification_action_url(notification),
            reverse("borrowd_groups:group-create"),
        )

    def test_in_app_copy_renders_with_the_item_name(self) -> None:
        self._create_item("Drill")

        notification = self._nudges().get()
        context = NotificationType._get_template_context_for(notification)
        message = NotificationType.ITEM_ADDED_NEEDS_GROUP.message_template.format(
            **context
        )

        self.assertIn("Drill", message)

    def test_no_email_is_sent(self) -> None:
        """Onboarding nudges are in-app only -- see
        NotificationType.email_excluded_types()."""
        with self.captureOnCommitCallbacks(execute=True):
            self._create_item("Drill")

        self.assertEqual(len(mail.outbox), 0)

    def test_no_email_even_if_preference_row_has_email_enabled(self) -> None:
        """The exclusion is enforced at dispatch, not just via the seeded
        preference default -- a stale True row must not slip an email through."""
        NotificationPreference.objects.update_or_create(
            user=self.owner,
            notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

        with self.captureOnCommitCallbacks(execute=True):
            self._create_item("Drill")

        self.assertEqual(len(mail.outbox), 0)


class JoinGroupNudgePreferenceSeedMigrationTests(TestCase):
    """The 0010 migration backfills an enabled preference row for
    ITEM_ADDED_NEEDS_GROUP for every existing user -- without it, a user who
    signed up before this type existed would show the toggle as off even
    though they'd actually receive the notification the first time it fires.
    """

    def test_seeds_the_type_enabled_for_an_existing_user(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        NotificationPreference.objects.filter(
            user=user, notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value
        ).delete()

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0010_seed_item_added_needs_group_preferences"
        )
        migration_module.seed_item_added_needs_group_preferences(live_apps, None)

        pref = NotificationPreference.objects.get(
            user=user, notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value
        )
        self.assertTrue(pref.in_app_enabled)
        self.assertTrue(pref.email_enabled)

    def test_is_idempotent_against_existing_rows(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0010_seed_item_added_needs_group_preferences"
        )
        migration_module.seed_item_added_needs_group_preferences(live_apps, None)

        self.assertEqual(
            NotificationPreference.objects.filter(
                user=user,
                notification_type=NotificationType.ITEM_ADDED_NEEDS_GROUP.value,
            ).count(),
            1,
        )


class AddProfilePhotoNudgeNotificationTests(TestCase):
    """GROUP_CREATED_NEEDS_PHOTO, fired by NotificationService.
    send_add_profile_photo_nudge_if_needed() from GroupCreateView.form_valid
    (see borrowd_groups/tests/test_group_create_view_photo_nudge.py for the
    view-level wiring test): nudges a photoless user to add a profile photo
    after they create a group, at most once."""

    def setUp(self) -> None:
        self.creator = BorrowdUser.objects.create_user(
            username="creator", email="creator@example.com", password="password"
        )

    def _create_group(self, name: str = "A Group") -> BorrowdGroup:
        group = BorrowdGroup.objects.create_group(
            name=name,
            created_by=self.creator,
            updated_by=self.creator,
            membership_requires_approval=False,
        )
        NotificationService.send_add_profile_photo_nudge_if_needed(group)
        return group

    def _nudges(self) -> Any:
        return Notification.objects.filter(
            recipient=self.creator,
            verb=NotificationType.GROUP_CREATED_NEEDS_PHOTO.value,
        )

    def test_sent_when_photoless_user_creates_a_group(self) -> None:
        self._create_group()

        self.assertEqual(self._nudges().count(), 1)

    def test_not_sent_when_user_already_has_a_profile_photo(self) -> None:
        Profile.objects.filter(user=self.creator).update(image="profile_pics/me.jpg")

        self._create_group()

        self.assertEqual(self._nudges().count(), 0)

    def test_not_sent_again_for_a_second_group(self) -> None:
        self._create_group("First Group")
        self._create_group("Second Group")

        self.assertEqual(self._nudges().count(), 1)

    def test_sets_the_profile_flag_after_sending(self) -> None:
        self._create_group()

        profile = Profile.objects.get(user=self.creator)
        self.assertTrue(profile.add_profile_photo_nudge_sent)

    def test_not_sent_once_the_flag_is_already_set(self) -> None:
        Profile.objects.filter(user=self.creator).update(
            add_profile_photo_nudge_sent=True
        )

        self._create_group()

        self.assertEqual(self._nudges().count(), 0)

    def test_action_object_is_the_group(self) -> None:
        group = self._create_group()

        notification = self._nudges().get()

        self.assertEqual(notification.action_object, group)

    def test_action_url_resolves_to_profile(self) -> None:
        self._create_group()

        notification = self._nudges().get()

        self.assertEqual(_notification_action_url(notification), reverse("profile"))

    def test_in_app_copy_renders_with_the_group_name(self) -> None:
        self._create_group("Book Club")

        notification = self._nudges().get()
        context = NotificationType._get_template_context_for(notification)
        message = NotificationType.GROUP_CREATED_NEEDS_PHOTO.message_template.format(
            **context
        )

        self.assertIn("Book Club", message)

    def test_no_email_is_sent(self) -> None:
        """Onboarding nudges are in-app only -- see
        NotificationType.email_excluded_types()."""
        with self.captureOnCommitCallbacks(execute=True):
            self._create_group("Book Club")

        self.assertEqual(len(mail.outbox), 0)

    def test_no_email_even_if_preference_row_has_email_enabled(self) -> None:
        """The exclusion is enforced at dispatch, not just via the seeded
        preference default -- a stale True row must not slip an email through."""
        NotificationPreference.objects.update_or_create(
            user=self.creator,
            notification_type=NotificationType.GROUP_CREATED_NEEDS_PHOTO.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

        with self.captureOnCommitCallbacks(execute=True):
            self._create_group("Book Club")

        self.assertEqual(len(mail.outbox), 0)


class AddProfilePhotoNudgePreferenceSeedMigrationTests(TestCase):
    """The 0012 migration backfills an enabled preference row for
    GROUP_CREATED_NEEDS_PHOTO for every existing user -- without it, a user
    who signed up before this type existed would show the toggle as off even
    though they'd actually receive the notification the first time it fires.
    """

    def test_seeds_the_type_enabled_for_an_existing_user(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        NotificationPreference.objects.filter(
            user=user,
            notification_type=NotificationType.GROUP_CREATED_NEEDS_PHOTO.value,
        ).delete()

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0012_seed_group_created_needs_photo_preferences"
        )
        migration_module.seed_group_created_needs_photo_preferences(live_apps, None)

        pref = NotificationPreference.objects.get(
            user=user,
            notification_type=NotificationType.GROUP_CREATED_NEEDS_PHOTO.value,
        )
        self.assertTrue(pref.in_app_enabled)
        self.assertTrue(pref.email_enabled)

    def test_is_idempotent_against_existing_rows(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0012_seed_group_created_needs_photo_preferences"
        )
        migration_module.seed_group_created_needs_photo_preferences(live_apps, None)

        self.assertEqual(
            NotificationPreference.objects.filter(
                user=user,
                notification_type=NotificationType.GROUP_CREATED_NEEDS_PHOTO.value,
            ).count(),
            1,
        )


class OnboardingNotificationCategoryTests(TestCase):
    """All onboarding nudges must be user-toggleable on the preferences
    page, grouped together under their own category."""

    def test_all_types_are_listed_in_a_dedicated_category(self) -> None:
        onboarding_category = next(
            cat for cat in NOTIFICATION_CATEGORIES if cat["slug"] == "onboarding"
        )
        types = [ntype for ntype, _ in onboarding_category["types"]]
        self.assertIn(NotificationType.ITEM_ADDED_NEEDS_GROUP, types)
        self.assertIn(NotificationType.GROUP_CREATED_NEEDS_PHOTO, types)
        self.assertIn(NotificationType.PHOTO_ADDED_NEEDS_INVITES, types)
        self.assertIn(NotificationType.GROUP_JOINED_NEEDS_ITEM, types)

    def test_preferences_page_includes_the_category(self) -> None:
        user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(user)

        response = self.client.get(reverse("notification-preferences"))

        self.assertContains(response, "Onboarding")


class InviteFriendsNudgeNotificationTests(TestCase):
    """PHOTO_ADDED_NEEDS_INVITES, fired by NotificationService.
    send_invite_friends_nudge_if_needed() from upload_profile_photo_view (see
    borrowd_users/tests/test_profile_photo_upload.py for the view-level
    wiring test): nudges a user to invite friends to their group after they
    add a profile photo, at most once."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="uploader", email="uploader@example.com", password="password"
        )

    def _add_photo(self) -> None:
        NotificationService.send_invite_friends_nudge_if_needed(self.user)

    def _nudges(self) -> Any:
        return Notification.objects.filter(
            recipient=self.user,
            verb=NotificationType.PHOTO_ADDED_NEEDS_INVITES.value,
        )

    def test_not_sent_without_a_group(self) -> None:
        self._add_photo()

        self.assertEqual(self._nudges().count(), 0)

    def test_sent_when_user_has_created_a_group(self) -> None:
        BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        self._add_photo()

        self.assertEqual(self._nudges().count(), 1)

    def test_ignores_a_soft_deleted_group(self) -> None:
        group = BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )
        group.deleted_at = timezone.now()
        group.deleted_by = self.user
        group.save()

        self._add_photo()

        self.assertEqual(self._nudges().count(), 0)

    def test_not_sent_again_on_a_second_photo_change(self) -> None:
        BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        self._add_photo()
        self._add_photo()

        self.assertEqual(self._nudges().count(), 1)

    def test_sets_the_profile_flag_after_sending(self) -> None:
        BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        self._add_photo()

        profile = Profile.objects.get(user=self.user)
        self.assertTrue(profile.invite_friends_nudge_sent)

    def test_not_sent_once_the_flag_is_already_set(self) -> None:
        BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )
        Profile.objects.filter(user=self.user).update(invite_friends_nudge_sent=True)

        self._add_photo()

        self.assertEqual(self._nudges().count(), 0)

    def test_links_to_the_earliest_created_group(self) -> None:
        first_group = BorrowdGroup.objects.create_group(
            name="First Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )
        BorrowdGroup.objects.create_group(
            name="Second Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        self._add_photo()

        notification = self._nudges().get()
        self.assertEqual(notification.action_object, first_group)

    def test_ignores_an_earlier_group_the_user_has_left(self) -> None:
        left_group = BorrowdGroup.objects.create_group(
            name="First Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )
        Membership.objects.filter(user=self.user, group=left_group).update(
            status=MembershipStatus.ENDED
        )
        current_group = BorrowdGroup.objects.create_group(
            name="Second Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        self._add_photo()

        notification = self._nudges().get()
        self.assertEqual(notification.action_object, current_group)

    def test_not_sent_when_the_user_has_left_their_only_created_group(self) -> None:
        group = BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )
        Membership.objects.filter(user=self.user, group=group).update(
            status=MembershipStatus.ENDED
        )

        self._add_photo()

        self.assertEqual(self._nudges().count(), 0)

    def test_action_url_resolves_to_the_group_invite_page(self) -> None:
        group = BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        self._add_photo()

        notification = self._nudges().get()
        self.assertEqual(
            _notification_action_url(notification),
            reverse("borrowd_groups:group-invite", kwargs={"pk": group.pk}),
        )

    def test_in_app_copy_renders_with_the_group_name(self) -> None:
        BorrowdGroup.objects.create_group(
            name="Book Club",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        self._add_photo()

        notification = self._nudges().get()
        context = NotificationType._get_template_context_for(notification)
        message = NotificationType.PHOTO_ADDED_NEEDS_INVITES.message_template.format(
            **context
        )
        self.assertIn("Book Club", message)

    def test_no_email_is_sent(self) -> None:
        """Onboarding nudges are in-app only -- see
        NotificationType.email_excluded_types()."""
        BorrowdGroup.objects.create_group(
            name="Book Club",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )

        with self.captureOnCommitCallbacks(execute=True):
            self._add_photo()

        self.assertEqual(len(mail.outbox), 0)

    def test_no_email_even_if_preference_row_has_email_enabled(self) -> None:
        """The exclusion is enforced at dispatch, not just via the seeded
        preference default -- a stale True row must not slip an email through."""
        BorrowdGroup.objects.create_group(
            name="Book Club",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )
        NotificationPreference.objects.update_or_create(
            user=self.user,
            notification_type=NotificationType.PHOTO_ADDED_NEEDS_INVITES.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

        with self.captureOnCommitCallbacks(execute=True):
            self._add_photo()

        self.assertEqual(len(mail.outbox), 0)


class InviteFriendsNudgePreferenceSeedMigrationTests(TestCase):
    """The 0014 migration backfills an enabled preference row for
    PHOTO_ADDED_NEEDS_INVITES for every existing user -- without it, a user
    who signed up before this type existed would show the toggle as off even
    though they'd actually receive the notification the first time it fires.
    """

    def test_seeds_the_type_enabled_for_an_existing_user(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        NotificationPreference.objects.filter(
            user=user,
            notification_type=NotificationType.PHOTO_ADDED_NEEDS_INVITES.value,
        ).delete()

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0014_seed_photo_added_needs_invites_preferences"
        )
        migration_module.seed_photo_added_needs_invites_preferences(live_apps, None)

        pref = NotificationPreference.objects.get(
            user=user,
            notification_type=NotificationType.PHOTO_ADDED_NEEDS_INVITES.value,
        )
        self.assertTrue(pref.in_app_enabled)
        self.assertTrue(pref.email_enabled)

    def test_is_idempotent_against_existing_rows(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0014_seed_photo_added_needs_invites_preferences"
        )
        migration_module.seed_photo_added_needs_invites_preferences(live_apps, None)

        self.assertEqual(
            NotificationPreference.objects.filter(
                user=user,
                notification_type=NotificationType.PHOTO_ADDED_NEEDS_INVITES.value,
            ).count(),
            1,
        )


class AddItemNudgeNotificationTests(TestCase):
    """GROUP_JOINED_NEEDS_ITEM, fired by NotificationService.
    send_add_item_nudge_if_needed() from GroupJoinView.post (see
    borrowd_groups/tests/test_add_item_nudge_on_invite_join.py for the
    view-level wiring test): nudges a user to add an item after they join a
    group through an invite link, at most once."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="joiner", email="joiner@example.com", password="password"
        )
        self.category = ItemCategory.objects.create(name="Tools")

    def _create_group(self, name: str = "A Group") -> BorrowdGroup:
        creator = BorrowdUser.objects.create_user(
            username=f"creator-{name}", email=f"creator-{name}@example.com"
        )
        return BorrowdGroup.objects.create_group(
            name=name,
            created_by=creator,
            updated_by=creator,
            membership_requires_approval=False,
        )

    def _join(self, group: BorrowdGroup) -> None:
        NotificationService.send_add_item_nudge_if_needed(self.user, group)

    def _nudges(self) -> Any:
        return Notification.objects.filter(
            recipient=self.user,
            verb=NotificationType.GROUP_JOINED_NEEDS_ITEM.value,
        )

    def test_sent_when_itemless_user_joins_a_group(self) -> None:
        group = self._create_group()

        self._join(group)

        self.assertEqual(self._nudges().count(), 1)

    def test_not_sent_when_user_already_owns_an_item(self) -> None:
        item = Item.objects.create(
            name="Drill",
            description="A description",
            owner=self.user,
            created_by=self.user,
            updated_by=self.user,
        )
        item.categories.add(self.category)
        group = self._create_group()

        self._join(group)

        self.assertEqual(self._nudges().count(), 0)

    def test_not_sent_again_for_a_second_group(self) -> None:
        self._join(self._create_group("First Group"))
        self._join(self._create_group("Second Group"))

        self.assertEqual(self._nudges().count(), 1)

    def test_sets_the_profile_flag_after_sending(self) -> None:
        self._join(self._create_group())

        profile = Profile.objects.get(user=self.user)
        self.assertTrue(profile.add_item_nudge_sent)

    def test_not_sent_once_the_flag_is_already_set(self) -> None:
        Profile.objects.filter(user=self.user).update(add_item_nudge_sent=True)

        self._join(self._create_group())

        self.assertEqual(self._nudges().count(), 0)

    def test_action_object_is_the_group(self) -> None:
        group = self._create_group()

        self._join(group)

        notification = self._nudges().get()
        self.assertEqual(notification.action_object, group)

    def test_action_url_resolves_to_item_create(self) -> None:
        self._join(self._create_group())

        notification = self._nudges().get()
        self.assertEqual(_notification_action_url(notification), reverse("item-create"))

    def test_in_app_copy_renders_with_the_group_name(self) -> None:
        self._join(self._create_group("Book Club"))

        notification = self._nudges().get()
        context = NotificationType._get_template_context_for(notification)
        message = NotificationType.GROUP_JOINED_NEEDS_ITEM.message_template.format(
            **context
        )
        self.assertIn("Book Club", message)

    def test_no_email_is_sent(self) -> None:
        """Onboarding nudges are in-app only -- see
        NotificationType.email_excluded_types()."""
        group = self._create_group("Book Club")

        with self.captureOnCommitCallbacks(execute=True):
            self._join(group)

        self.assertEqual(len(mail.outbox), 0)

    def test_no_email_even_if_preference_row_has_email_enabled(self) -> None:
        """The exclusion is enforced at dispatch, not just via the seeded
        preference default -- a stale True row must not slip an email through."""
        group = self._create_group("Book Club")
        NotificationPreference.objects.update_or_create(
            user=self.user,
            notification_type=NotificationType.GROUP_JOINED_NEEDS_ITEM.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

        with self.captureOnCommitCallbacks(execute=True):
            self._join(group)

        self.assertEqual(len(mail.outbox), 0)


class AddItemNudgePreferenceSeedMigrationTests(TestCase):
    """The 0017 migration backfills an in-app-enabled, email-disabled
    preference row for GROUP_JOINED_NEEDS_ITEM for every existing user --
    without it, a user who signed up before this type existed would show
    the toggle as off even though they'd actually receive the notification
    the first time it fires.
    """

    def test_seeds_the_type_in_app_only_for_an_existing_user(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        NotificationPreference.objects.filter(
            user=user,
            notification_type=NotificationType.GROUP_JOINED_NEEDS_ITEM.value,
        ).delete()

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0017_seed_group_joined_needs_item_preferences"
        )
        migration_module.seed_group_joined_needs_item_preferences(live_apps, None)

        pref = NotificationPreference.objects.get(
            user=user,
            notification_type=NotificationType.GROUP_JOINED_NEEDS_ITEM.value,
        )
        self.assertTrue(pref.in_app_enabled)
        self.assertFalse(pref.email_enabled)

    def test_is_idempotent_against_existing_rows(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0017_seed_group_joined_needs_item_preferences"
        )
        migration_module.seed_group_joined_needs_item_preferences(live_apps, None)

        self.assertEqual(
            NotificationPreference.objects.filter(
                user=user,
                notification_type=NotificationType.GROUP_JOINED_NEEDS_ITEM.value,
            ).count(),
            1,
        )


class DisableEmailForOnboardingTypesMigrationTests(TestCase):
    """The 0015 migration backfills email_enabled=False for any onboarding
    preference rows left over with a stale True value from before email
    exclusion was enforced (migrations 0010, 0012 and 0014 originally
    seeded these types with email_enabled=True)."""

    _ONBOARDING_TYPES = (
        NotificationType.ITEM_ADDED_NEEDS_GROUP,
        NotificationType.GROUP_CREATED_NEEDS_PHOTO,
        NotificationType.PHOTO_ADDED_NEEDS_INVITES,
    )

    def test_disables_email_for_existing_true_rows(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        NotificationPreference.objects.filter(
            user=user,
            notification_type__in=[ntype.value for ntype in self._ONBOARDING_TYPES],
        ).update(email_enabled=True)

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0015_disable_email_for_onboarding_types"
        )
        migration_module.disable_email_for_onboarding_types(live_apps, None)

        for ntype in self._ONBOARDING_TYPES:
            pref = NotificationPreference.objects.get(
                user=user, notification_type=ntype.value
            )
            self.assertFalse(pref.email_enabled, f"{ntype} should have email disabled")

    def test_leaves_other_types_unaffected(self) -> None:
        from django.apps import apps as live_apps

        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        NotificationPreference.objects.update_or_create(
            user=user,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            defaults={
                "in_app_enabled": True,
                "email_enabled": True,
                "push_enabled": False,
            },
        )

        migration_module = importlib.import_module(
            "borrowd_notifications.migrations.0015_disable_email_for_onboarding_types"
        )
        migration_module.disable_email_for_onboarding_types(live_apps, None)

        pref = NotificationPreference.objects.get(
            user=user, notification_type=NotificationType.ITEM_REQUEST_ACCEPTED.value
        )
        self.assertTrue(pref.email_enabled)


class MessageEmailTemplatesExtendLayoutTests(TestCase):
    """Every HTML email template in notifications/messages/ must extend a
    shared layout, or it renders as a bare, unstyled fragment with no
    header, logo or footer (see UX audit finding EML-02)."""

    def test_every_html_template_except_layout_extends_a_shared_layout(
        self,
    ) -> None:
        messages_dir = settings.BASE_DIR / "templates" / "notifications" / "messages"
        html_templates = sorted(messages_dir.glob("*.html"))
        self.assertGreater(len(html_templates), 0, "No message templates found.")

        for template_path in html_templates:
            if template_path.name == "layout.html":
                continue
            with self.subTest(template=template_path.name):
                source = template_path.read_text()
                self.assertRegex(
                    source,
                    r'{% extends "(notifications/messages|emails)/layout\.html" %}',
                    f"{template_path.name} does not extend a shared layout, "
                    "so it will render as an unstyled fragment.",
                )


class DeviceRegistrationViewTests(TestCase):
    """The native app registers and unregisters its FCM token through these endpoints."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.client.force_login(self.user)

    def _post(self, url_name: str, data: Any) -> HttpResponseBase:
        return self.client.post(
            reverse(url_name), data=json.dumps(data), content_type="application/json"
        )

    def _register(self, **overrides: Any) -> HttpResponseBase:
        data = {"token": "token-1", "platform": "ios", "app_version": "1.0.0"}
        data.update(overrides)
        return self._post("push-device-register", data)

    def test_register_stores_the_token(self) -> None:
        response = self._register()

        self.assertEqual(response.status_code, 201)
        device = DeviceToken.objects.get(user=self.user)
        self.assertEqual(device.token, "token-1")
        self.assertEqual(device.platform, DevicePlatform.IOS)
        self.assertEqual(device.app_version, "1.0.0")

    def test_registering_again_updates_the_row_instead_of_duplicating_it(self) -> None:
        self._register()
        self._register(app_version="1.1.0")

        device = DeviceToken.objects.get(user=self.user)
        self.assertEqual(device.app_version, "1.1.0")

    def test_app_version_is_optional(self) -> None:
        response = self._post(
            "push-device-register", {"token": "token-1", "platform": "android"}
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(DeviceToken.objects.get(user=self.user).app_version, "")

    def test_rejects_invalid_input(self) -> None:
        cases = {
            "unknown platform": {"token": "token-1", "platform": "windows"},
            "missing token": {"platform": "ios"},
            "empty token": {"token": "", "platform": "ios"},
            "non-string token": {"token": 123, "platform": "ios"},
            "oversized token": {"token": "x" * 1025, "platform": "ios"},
            "oversized app_version": {
                "token": "token-1",
                "platform": "ios",
                "app_version": "1" * 51,
            },
            "not an object": ["token-1"],
        }
        for name, data in cases.items():
            with self.subTest(name):
                response = self._post("push-device-register", data)
                self.assertEqual(response.status_code, 400)
        self.assertFalse(DeviceToken.objects.exists())

    def test_registering_a_token_removes_it_from_the_previous_user(self) -> None:
        """A token is one app install; whoever registers it last owns it, so the
        previous user's notifications stop reaching that device."""
        previous_user = BorrowdUser.objects.create_user(
            username="previous", email="previous@example.com", password="password"
        )
        DeviceToken.objects.create(
            user=previous_user, token="token-1", platform=DevicePlatform.IOS
        )

        self._register()

        self.assertFalse(DeviceToken.objects.filter(user=previous_user).exists())
        self.assertTrue(DeviceToken.objects.filter(user=self.user).exists())

    def test_unregister_removes_only_the_users_own_token(self) -> None:
        other_user = BorrowdUser.objects.create_user(
            username="other", email="other@example.com", password="password"
        )
        DeviceToken.objects.create(
            user=self.user, token="token-1", platform=DevicePlatform.IOS
        )
        DeviceToken.objects.create(
            user=other_user, token="token-2", platform=DevicePlatform.ANDROID
        )

        mine = self._post("push-device-unregister", {"token": "token-1"})
        theirs = self._post("push-device-unregister", {"token": "token-2"})

        self.assertEqual(mine.status_code, 204)
        self.assertEqual(theirs.status_code, 204)
        self.assertFalse(DeviceToken.objects.filter(user=self.user).exists())
        self.assertTrue(DeviceToken.objects.filter(user=other_user).exists())

    def test_endpoints_require_login_and_post(self) -> None:
        for url_name in ("push-device-register", "push-device-unregister"):
            with self.subTest(url_name):
                self.assertEqual(self.client.get(reverse(url_name)).status_code, 405)
        self.client.logout()
        response = self._register()
        self.assertEqual(response.status_code, 302)
        self.assertFalse(DeviceToken.objects.exists())


def _fcm_result(exception: Exception | None = None) -> messaging.SendResponse:
    resp = None if exception else {"name": "projects/test/messages/1"}
    return messaging.SendResponse(resp, exception)


@override_settings(
    VAPID_PRIVATE_KEY="test-private-key",
    VAPID_PUBLIC_KEY="test-public-key",
    FIREBASE_CREDENTIALS_JSON='{"type": "service_account"}',
)
class NativePushDeliveryTests(TestCase):
    """PUSHNotificationStrategy delivers to native app installs through FCM,
    alongside web push, with each mechanism skipped on its own when unconfigured."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="user", email="user@example.com", password="password"
        )
        self.device = DeviceToken.objects.create(
            user=self.user, token="device-token", platform=DevicePlatform.ANDROID
        )
        patcher = patch.object(_FirebaseState, "app", MagicMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _payload(self) -> NotificationPayload:
        notification = Notification(
            recipient=self.user,
            verb=NotificationType.ITEM_REQUEST_ACCEPTED.value,
            description="Your request was accepted",
        )
        return NotificationPayload(
            notification=notification,
            notification_type=NotificationType.ITEM_REQUEST_ACCEPTED,
            template_name=str(NotificationType.ITEM_REQUEST_ACCEPTED),
            data=NotificationData.create(
                {"item_url": "https://example.com/items/1/"}, {ChannelType.PUSH}
            ),
        )

    def _add_web_subscription(self) -> None:
        PushSubscription.objects.create(
            user=self.user,
            endpoint="https://fcm.googleapis.com/fcm/send/browser",
            p256dh="test-p256dh",
            auth="test-auth",
        )

    def _send(
        self, fcm_results: list[messaging.SendResponse] | None = None
    ) -> tuple[NotificationPayload, Any, Any]:
        payload = self._payload()
        results = fcm_results if fcm_results is not None else [_fcm_result()]
        with (
            patch("borrowd_notifications.channels.webpush") as mock_webpush,
            patch(
                "borrowd_notifications.channels.messaging.send_each",
                return_value=messaging.BatchResponse(results),
            ) as mock_send_each,
        ):
            PUSHNotificationStrategy().send(payload)
        return payload, mock_webpush, mock_send_each

    def test_sends_to_the_device_with_the_deep_link(self) -> None:
        payload, _, mock_send_each = self._send()

        [message] = mock_send_each.call_args.args[0]
        self.assertEqual(message.token, "device-token")
        self.assertEqual(message.data["url"], "https://example.com/items/1/")
        self.assertEqual(message.notification.title, "Borrow'd")
        self.assertEqual(
            payload.data.channels[ChannelType.PUSH].status, NotificationState.SUCCESS
        )

    def test_sends_to_both_browsers_and_devices(self) -> None:
        self._add_web_subscription()

        payload, mock_webpush, mock_send_each = self._send()

        mock_webpush.assert_called_once()
        mock_send_each.assert_called_once()
        self.assertEqual(
            payload.data.channels[ChannelType.PUSH].status, NotificationState.SUCCESS
        )

    def test_stale_tokens_are_deleted_without_counting_as_failures(self) -> None:
        """An uninstalled app isn't a delivery failure, so it doesn't raise (and
        doesn't create a Sentry event); the user just has nowhere left to deliver to."""
        mismatched = DeviceToken.objects.create(
            user=self.user, token="other-project-token", platform=DevicePlatform.IOS
        )

        payload, _, _ = self._send(
            [
                _fcm_result(messaging.UnregisteredError("app uninstalled")),
                _fcm_result(messaging.SenderIdMismatchError("wrong project")),
            ]
        )

        self.assertFalse(DeviceToken.objects.filter(pk=self.device.pk).exists())
        self.assertFalse(DeviceToken.objects.filter(pk=mismatched.pk).exists())
        self.assertEqual(
            payload.data.channels[ChannelType.PUSH].status,
            NotificationState.NOT_SUBSCRIBED,
        )

    def test_stale_token_alongside_a_delivered_one_is_a_clean_success(self) -> None:
        DeviceToken.objects.create(
            user=self.user, token="uninstalled-token", platform=DevicePlatform.IOS
        )

        payload, _, _ = self._send(
            [
                _fcm_result(),
                _fcm_result(messaging.UnregisteredError("app uninstalled")),
            ]
        )

        result = payload.data.channels[ChannelType.PUSH]
        self.assertEqual(result.status, NotificationState.SUCCESS)
        self.assertIsNone(result.partial_errors)

    def test_tokens_fcm_rejects_as_invalid_are_kept_and_logged(self) -> None:
        """FCM also returns InvalidArgumentError for a malformed message, so
        deleting on it could wipe every recipient's token."""
        with (
            patch("borrowd_notifications.channels.logger") as mock_logger,
            self.assertRaises(RuntimeError),
        ):
            self._send(
                [_fcm_result(firebase_exceptions.InvalidArgumentError("bad token"))]
            )

        self.assertTrue(DeviceToken.objects.filter(pk=self.device.pk).exists())
        mock_logger.warning.assert_called_once()

    @override_settings(FIREBASE_CREDENTIALS_JSON="not valid json")
    def test_unusable_firebase_key_is_reported_once(self) -> None:
        """A broken key is logged once and then skipped, rather than raising
        (and creating a Sentry event) for every notification."""
        with (
            patch.object(_FirebaseState, "app", None),
            patch.object(_FirebaseState, "setup_failed", False),
            patch("borrowd_notifications.channels.logger") as mock_logger,
        ):
            first, _, mock_send_each = self._send()
            second, _, _ = self._send()

        mock_logger.exception.assert_called_once()
        mock_send_each.assert_not_called()
        for payload in (first, second):
            result = payload.data.channels[ChannelType.PUSH]
            self.assertEqual(result.status, NotificationState.ERROR)
            self.assertEqual(result.error, "Firebase credentials invalid")

    def test_other_fcm_errors_keep_the_token(self) -> None:
        """A transient failure says nothing about the token, so it stays."""
        with self.assertRaises(RuntimeError):
            self._send([_fcm_result(firebase_exceptions.UnavailableError("down"))])

        self.assertTrue(DeviceToken.objects.filter(pk=self.device.pk).exists())

    def test_one_failing_target_still_succeeds_the_channel(self) -> None:
        self._add_web_subscription()

        payload, _, _ = self._send(
            [_fcm_result(firebase_exceptions.UnavailableError("down"))]
        )

        result = payload.data.channels[ChannelType.PUSH]
        self.assertEqual(result.status, NotificationState.SUCCESS)
        self.assertEqual(len(result.partial_errors or []), 1)

    def test_all_targets_failing_marks_the_channel_error(self) -> None:
        """When the whole FCM call fails, the error is recorded once rather than
        repeated per device, and the tokens are kept."""
        DeviceToken.objects.create(
            user=self.user, token="second-device", platform=DevicePlatform.IOS
        )
        payload = self._payload()
        with (
            patch(
                "borrowd_notifications.channels.messaging.send_each",
                side_effect=RuntimeError("FCM unreachable"),
            ),
            self.assertRaises(RuntimeError),
        ):
            PUSHNotificationStrategy().send(payload)

        result = payload.data.channels[ChannelType.PUSH]
        self.assertEqual(result.status, NotificationState.ERROR)
        self.assertEqual(result.error, "FCM unreachable")
        self.assertEqual(DeviceToken.objects.filter(user=self.user).count(), 2)

    def test_gone_browser_subscription_is_deleted_without_counting_as_failure(
        self,
    ) -> None:
        self._add_web_subscription()
        gone = WebPushException("gone", response=MagicMock(status_code=410))

        payload = self._payload()
        with (
            patch("borrowd_notifications.channels.webpush", side_effect=gone),
            patch(
                "borrowd_notifications.channels.messaging.send_each",
                return_value=messaging.BatchResponse([_fcm_result()]),
            ),
        ):
            PUSHNotificationStrategy().send(payload)

        self.assertFalse(PushSubscription.objects.filter(user=self.user).exists())
        result = payload.data.channels[ChannelType.PUSH]
        self.assertEqual(result.status, NotificationState.SUCCESS)
        self.assertIsNone(result.partial_errors)

    @override_settings(FIREBASE_CREDENTIALS_JSON="")
    def test_missing_firebase_credentials_still_sends_web_push(self) -> None:
        self._add_web_subscription()

        payload, mock_webpush, mock_send_each = self._send()

        mock_webpush.assert_called_once()
        mock_send_each.assert_not_called()
        result = payload.data.channels[ChannelType.PUSH]
        self.assertEqual(result.status, NotificationState.SUCCESS)
        self.assertEqual(result.partial_errors, ["Firebase credentials not configured"])

    @override_settings(FIREBASE_CREDENTIALS_JSON="")
    def test_missing_firebase_credentials_with_only_devices_is_an_error(self) -> None:
        """Recorded once per notification without calling FCM or raising, so an
        unconfigured deployment doesn't send a Sentry event per notification."""
        payload, _, mock_send_each = self._send()

        mock_send_each.assert_not_called()
        self.assertEqual(
            payload.data.channels[ChannelType.PUSH].status, NotificationState.ERROR
        )

    @override_settings(VAPID_PRIVATE_KEY="", VAPID_PUBLIC_KEY="")
    def test_missing_vapid_keys_still_sends_native_push(self) -> None:
        self._add_web_subscription()

        payload, mock_webpush, mock_send_each = self._send()

        mock_webpush.assert_not_called()
        mock_send_each.assert_called_once()
        self.assertEqual(
            payload.data.channels[ChannelType.PUSH].status, NotificationState.SUCCESS
        )
