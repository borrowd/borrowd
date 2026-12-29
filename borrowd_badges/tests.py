import importlib
from typing import Any
from unittest import mock

from django.apps import apps as live_apps
from django.conf import settings
from django.core import mail
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone, translation
from notifications.models import Notification

from borrowd_groups.models import BorrowdGroup
from borrowd_items.models import (
    Item,
    ItemAction,
    ItemCategory,
    Transaction,
    TransactionStatus,
)
from borrowd_notifications.models import NotificationPreference, NotificationType
from borrowd_users.models import BorrowdUser

from .models import BADGE_CRITERIA, Badge, UserBadge
from .services import (
    award_confidant_if_needed,
    award_local_activist_if_needed,
    award_sharing_is_caring_if_needed,
    award_social_butterfly_if_needed,
    backfill_badges,
    get_badge_display_list,
)


def _earned(user: BorrowdUser, badge: Badge) -> bool:
    return UserBadge.objects.filter(user=user, badge=badge).exists()


def _create_item(owner: BorrowdUser, name: str = "Drill") -> Item:
    return Item.objects.create(
        name=name,
        description="A description",
        owner=owner,
        created_by=owner,
        updated_by=owner,
    )


class BadgeCriteriaTests(TestCase):
    def test_every_badge_has_unlock_criteria(self) -> None:
        self.assertEqual(set(BADGE_CRITERIA), set(Badge))


class UserBadgeTests(TestCase):
    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="earner", email="earner@example.com", password="password"
        )

    def test_str_describes_the_award(self) -> None:
        user_badge = UserBadge.objects.create(user=self.user, badge=Badge.CONFIDANT)
        self.assertEqual(str(user_badge), f"{self.user} earned Confidant")

    def test_a_badge_can_only_be_earned_once_per_user(self) -> None:
        UserBadge.objects.create(user=self.user, badge=Badge.CONFIDANT)
        with self.assertRaises(IntegrityError):
            UserBadge.objects.create(user=self.user, badge=Badge.CONFIDANT)


class GetBadgeDisplayListTests(TestCase):
    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="viewer", email="viewer@example.com", password="password"
        )

    def test_lists_every_badge_in_display_order(self) -> None:
        displays = get_badge_display_list(self.user)

        self.assertEqual(
            [d.name for d in displays],
            ["Sharing is Caring", "Social Butterfly", "Local Activist", "Confidant"],
        )

    def test_unearned_badge_shows_the_locked_art_and_unlock_hint(self) -> None:
        [display, *_] = get_badge_display_list(self.user)

        self.assertFalse(display.earned)
        self.assertEqual(display.unlock_hint, "Add 5 items to your inventory.")
        self.assertTrue(
            display.icon_url.endswith("badges/sharing-is-caring-locked.png")
        )

    def test_earned_badge_shows_the_color_art(self) -> None:
        UserBadge.objects.create(user=self.user, badge=Badge.SHARING_IS_CARING)

        [display, *_] = get_badge_display_list(self.user)

        self.assertTrue(display.earned)
        self.assertTrue(display.icon_url.endswith("badges/sharing-is-caring.png"))

    def test_another_users_award_does_not_count(self) -> None:
        other_user = BorrowdUser.objects.create_user(
            username="other", email="other@example.com", password="password"
        )
        UserBadge.objects.create(user=other_user, badge=Badge.SHARING_IS_CARING)

        [display, *_] = get_badge_display_list(self.user)

        self.assertFalse(display.earned)


class AwardSharingIsCaringTests(TestCase):
    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="lender", email="lender@example.com", password="password"
        )
        self.category = ItemCategory.objects.create(name="Tools")

    def _add_items(self, count: int) -> None:
        for i in range(count):
            _create_item(self.user, name=f"Item {i}").categories.add(self.category)

    def test_not_awarded_below_the_threshold(self) -> None:
        self._add_items(4)

        award_sharing_is_caring_if_needed(self.user)

        self.assertFalse(_earned(self.user, Badge.SHARING_IS_CARING))

    def test_awarded_once_the_threshold_is_reached(self) -> None:
        self._add_items(5)

        award_sharing_is_caring_if_needed(self.user)

        self.assertTrue(_earned(self.user, Badge.SHARING_IS_CARING))

    def test_a_soft_deleted_item_does_not_count_toward_the_threshold(self) -> None:
        self._add_items(5)
        item = Item.objects.filter(owner=self.user).first()
        assert item is not None
        item.deleted_at = timezone.now()
        item.deleted_by = self.user
        item.save()

        award_sharing_is_caring_if_needed(self.user)

        self.assertFalse(_earned(self.user, Badge.SHARING_IS_CARING))

    def test_calling_it_again_does_not_duplicate_the_award(self) -> None:
        self._add_items(6)

        award_sharing_is_caring_if_needed(self.user)
        award_sharing_is_caring_if_needed(self.user)

        self.assertEqual(
            UserBadge.objects.filter(
                user=self.user, badge=Badge.SHARING_IS_CARING
            ).count(),
            1,
        )


class AwardLocalActivistTests(TestCase):
    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="organizer", email="organizer@example.com", password="password"
        )

    def _create_groups(self, count: int) -> None:
        for i in range(count):
            BorrowdGroup.objects.create_group(
                name=f"Group {i}",
                created_by=self.user,
                updated_by=self.user,
                membership_requires_approval=False,
            )

    def test_not_awarded_below_the_threshold(self) -> None:
        self._create_groups(1)

        award_local_activist_if_needed(self.user)

        self.assertFalse(_earned(self.user, Badge.LOCAL_ACTIVIST))

    def test_awarded_once_the_threshold_is_reached(self) -> None:
        self._create_groups(2)

        award_local_activist_if_needed(self.user)

        self.assertTrue(_earned(self.user, Badge.LOCAL_ACTIVIST))

    def test_a_soft_deleted_group_does_not_count_toward_the_threshold(self) -> None:
        self._create_groups(2)
        group = BorrowdGroup.objects.filter(created_by=self.user).first()
        assert group is not None
        group.deleted_at = timezone.now()
        group.deleted_by = self.user
        group.save()

        award_local_activist_if_needed(self.user)

        self.assertFalse(_earned(self.user, Badge.LOCAL_ACTIVIST))


class AwardSocialButterflyTests(TestCase):
    def setUp(self) -> None:
        self.creator = BorrowdUser.objects.create_user(
            username="host", email="host@example.com", password="password"
        )
        self.group = BorrowdGroup.objects.create_group(
            name="A Group",
            created_by=self.creator,
            updated_by=self.creator,
            membership_requires_approval=False,
        )

    def _add_members(self, count: int) -> None:
        for i in range(count):
            member = BorrowdUser.objects.create_user(
                username=f"member{i}", email=f"member{i}@example.com"
            )
            self.group.add_user(member)

    def test_not_awarded_below_the_threshold(self) -> None:
        # The creator is already an active member (1); 3 more makes 4.
        self._add_members(3)

        award_social_butterfly_if_needed(self.group)

        self.assertFalse(_earned(self.creator, Badge.SOCIAL_BUTTERFLY))

    def test_awarded_to_the_creator_once_the_threshold_is_reached(self) -> None:
        # The creator is already an active member (1); 4 more makes 5.
        self._add_members(4)

        award_social_butterfly_if_needed(self.group)

        self.assertTrue(_earned(self.creator, Badge.SOCIAL_BUTTERFLY))

    def test_a_soft_deleted_group_does_not_award_the_badge(self) -> None:
        self.group.deleted_at = timezone.now()
        self.group.deleted_by = self.creator
        self.group.save()
        self._add_members(4)

        award_social_butterfly_if_needed(self.group)

        self.assertFalse(_earned(self.creator, Badge.SOCIAL_BUTTERFLY))

    def test_does_not_fetch_the_creators_user_row(self) -> None:
        # The backfill migration loads groups this way; fetching the live
        # user row there would fail once a later migration adds a column.
        group = BorrowdGroup.objects.only("pk", "deleted_at", "created_by").get(
            pk=self.group.pk
        )

        with self.assertNumQueries(1):  # the member count, nothing else
            award_social_butterfly_if_needed(group)

    def test_joining_members_do_not_themselves_earn_the_badge(self) -> None:
        self._add_members(4)

        award_social_butterfly_if_needed(self.group)

        self.assertEqual(UserBadge.objects.count(), 1)


class MembershipSignalAwardsSocialButterflyTests(TestCase):
    """Joining a group via Membership (not a direct call into the service)
    awards the creator once the group hits 5 active members -- covers the
    Membership post_save wiring in borrowd_groups/signals.py.
    """

    def test_fifth_member_joining_awards_the_creator(self) -> None:
        creator = BorrowdUser.objects.create_user(
            username="host2", email="host2@example.com", password="password"
        )
        group = BorrowdGroup.objects.create_group(
            name="Another Group",
            created_by=creator,
            updated_by=creator,
            membership_requires_approval=False,
        )

        for i in range(4):
            member = BorrowdUser.objects.create_user(
                username=f"joiner{i}", email=f"joiner{i}@example.com"
            )
            group.add_user(member)

        self.assertTrue(_earned(creator, Badge.SOCIAL_BUTTERFLY))


class AwardConfidantTests(TestCase):
    def setUp(self) -> None:
        self.lender = BorrowdUser.objects.create_user(
            username="lender", email="lender@example.com", password="password"
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )

    def _returned_borrows(self, count: int, *, disputed: bool = False) -> None:
        for i in range(count):
            Transaction.objects.create(
                item=_create_item(self.lender, name=f"Item {i}"),
                party1=self.lender,
                party2=self.borrower,
                status=TransactionStatus.RETURNED,
                disputed_at=timezone.now() if disputed else None,
                created_by=self.borrower,
                updated_by=self.borrower,
            )

    def test_not_awarded_below_the_threshold(self) -> None:
        self._returned_borrows(2)

        award_confidant_if_needed(self.borrower)

        self.assertFalse(_earned(self.borrower, Badge.CONFIDANT))

    def test_awarded_once_the_threshold_is_reached(self) -> None:
        self._returned_borrows(3)

        award_confidant_if_needed(self.borrower)

        self.assertTrue(_earned(self.borrower, Badge.CONFIDANT))

    def test_a_disputed_return_does_not_count_toward_the_threshold(self) -> None:
        self._returned_borrows(2)
        self._returned_borrows(1, disputed=True)

        award_confidant_if_needed(self.borrower)

        self.assertFalse(_earned(self.borrower, Badge.CONFIDANT))

    def test_lending_does_not_count_toward_the_threshold(self) -> None:
        self._returned_borrows(3)

        award_confidant_if_needed(self.lender)

        self.assertFalse(_earned(self.lender, Badge.CONFIDANT))


class ReturnSignalAwardsConfidantTests(TestCase):
    """Completing borrows through Item.process_action (not a direct call into
    the service) awards the borrower on their third return -- covers the
    TransactionStatusChange post_save wiring in borrowd_badges/signals.py.
    """

    BORROW_FLOW = (
        ItemAction.ACCEPT_REQUEST,
        ItemAction.MARK_COLLECTED,
        ItemAction.CONFIRM_COLLECTED,
        ItemAction.MARK_RETURNED,
        ItemAction.CONFIRM_RETURNED,
    )

    def setUp(self) -> None:
        self.lender = BorrowdUser.objects.create_user(
            username="lender", email="lender@example.com", password="password"
        )
        self.borrower = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )
        group = BorrowdGroup.objects.create_group(
            name="Neighbors",
            created_by=self.lender,
            updated_by=self.lender,
            membership_requires_approval=False,
        )
        group.add_user(self.borrower)

    def _borrow_and_return(self, item: Item) -> None:
        item.process_action(user=self.borrower, action=ItemAction.REQUEST_ITEM)
        for action in self.BORROW_FLOW:
            item.refresh_from_db()
            actor = (
                self.lender
                if action in item.get_actions_for(self.lender)
                else self.borrower
            )
            item.process_action(user=actor, action=action)

    def test_third_return_awards_the_borrower(self) -> None:
        items = [_create_item(self.lender, name=f"Item {i}") for i in range(3)]
        for item in items[:2]:
            self._borrow_and_return(item)

        self.assertFalse(_earned(self.borrower, Badge.CONFIDANT))

        self._borrow_and_return(items[2])

        self.assertTrue(_earned(self.borrower, Badge.CONFIDANT))


class BackfillBadgesTests(TestCase):
    """Users who qualified before badges existed get them from the backfill,
    with no qualifying action needed afterwards.
    """

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )

    def test_awards_badges_already_qualified_for(self) -> None:
        for i in range(5):
            _create_item(self.user, name=f"Item {i}")
        UserBadge.objects.all().delete()

        backfill_badges()

        self.assertTrue(_earned(self.user, Badge.SHARING_IS_CARING))
        self.assertFalse(_earned(self.user, Badge.LOCAL_ACTIVIST))

    def test_awards_social_butterfly_to_existing_group_creators(self) -> None:
        group = BorrowdGroup.objects.create_group(
            name="Old Group",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
        )
        for i in range(4):
            group.add_user(
                BorrowdUser.objects.create_user(
                    username=f"old{i}", email=f"old{i}@example.com"
                )
            )
        UserBadge.objects.all().delete()

        backfill_badges()

        self.assertTrue(_earned(self.user, Badge.SOCIAL_BUTTERFLY))

    def test_rerunning_does_not_duplicate_awards(self) -> None:
        for i in range(5):
            _create_item(self.user, name=f"Item {i}")

        backfill_badges()
        backfill_badges()

        self.assertEqual(UserBadge.objects.filter(user=self.user).count(), 1)


class BadgeEarnedNotificationTests(TestCase):
    """Earning a badge sends its owner one BADGE_EARNED notification."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="earner", email="earner@example.com", password="password"
        )

    def _notifications(self) -> Any:
        return Notification.objects.filter(verb=NotificationType.BADGE_EARNED.value)

    def _earn_sharing_is_caring(self) -> None:
        for i in range(5):
            _create_item(self.user, name=f"Item {i}")
        with self.captureOnCommitCallbacks(execute=True):
            award_sharing_is_caring_if_needed(self.user)

    def test_sent_to_the_user_who_earned_the_badge(self) -> None:
        self._earn_sharing_is_caring()

        notification = self._notifications().get()

        self.assertEqual(notification.recipient, self.user)
        self.assertEqual(notification.action_object.badge, Badge.SHARING_IS_CARING)

    def test_not_sent_below_the_threshold(self) -> None:
        award_sharing_is_caring_if_needed(self.user)

        self.assertFalse(self._notifications().exists())

    def test_not_sent_again_for_a_badge_already_earned(self) -> None:
        self._earn_sharing_is_caring()
        award_sharing_is_caring_if_needed(self.user)

        self.assertEqual(self._notifications().count(), 1)

    def test_backfill_sends_nothing(self) -> None:
        for i in range(5):
            _create_item(self.user, name=f"Item {i}")

        backfill_badges()

        self.assertTrue(_earned(self.user, Badge.SHARING_IS_CARING))
        self.assertFalse(self._notifications().exists())

    def test_two_badges_earned_together_both_reach_the_inbox(self) -> None:
        for i in range(2):
            BorrowdGroup.objects.create_group(
                name=f"Group {i}",
                created_by=self.user,
                updated_by=self.user,
                membership_requires_approval=False,
            )
        with self.captureOnCommitCallbacks(execute=True):
            award_local_activist_if_needed(self.user)
        self._earn_sharing_is_caring()
        self.client.force_login(self.user)

        response = self.client.get(reverse("notification-inbox"))

        self.assertContains(response, "Local Activist")
        self.assertContains(response, "Sharing is Caring")

    def test_inbox_card_shows_the_badge_and_opens_the_profile(self) -> None:
        self._earn_sharing_is_caring()
        self.client.force_login(self.user)

        inbox = self.client.get(reverse("notification-inbox"))
        opened = self.client.post(
            reverse("notification-open", args=[self._notifications().get().pk])
        )

        self.assertContains(inbox, "New badge earned")
        self.assertContains(inbox, "badges/sharing-is-caring.png")
        self.assertRedirects(opened, reverse("profile"))

    def test_badge_name_is_not_saved_in_the_acting_users_language(self) -> None:
        # Someone else's action can earn a user a badge, so the language
        # active at that moment may not be the recipient's.
        with (
            mock.patch.object(
                UserBadge,
                "get_badge_display",
                lambda _badge: f"Sharing is Caring ({translation.get_language()})",
            ),
            translation.override("sv"),
        ):
            self._earn_sharing_is_caring()

        self.assertEqual(
            self._notifications().get().data["context"]["badge_name"],
            f"Sharing is Caring ({settings.LANGUAGE_CODE})",
        )

    def test_no_email_is_sent(self) -> None:
        self._earn_sharing_is_caring()

        self.assertEqual(mail.outbox, [])


class BadgeEarnedPreferenceSeedMigrationTests(TestCase):
    """Existing users get a preference row for BADGE_EARNED, in-app only."""

    def test_seeds_existing_users_once(self) -> None:
        user = BorrowdUser.objects.create_user(
            username="veteran", email="veteran@example.com", password="password"
        )
        prefs = NotificationPreference.objects.filter(
            user=user, notification_type=NotificationType.BADGE_EARNED.value
        )
        prefs.delete()
        migration = importlib.import_module(
            "borrowd_notifications.migrations.0021_seed_badge_earned_preferences"
        )

        migration.seed_badge_earned_preferences(live_apps, None)
        migration.seed_badge_earned_preferences(live_apps, None)

        pref = prefs.get()
        self.assertTrue(pref.in_app_enabled)
        self.assertFalse(pref.email_enabled)
        self.assertFalse(pref.push_enabled)
