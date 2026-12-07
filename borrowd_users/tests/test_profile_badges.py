"""
Tests for the badges row on both the editable profile page (labeled
"My badges", beneath "Personal information") and the public profile page
(labeled "Badges", under the bio).
"""

from django.test import TestCase
from django.urls import reverse

from borrowd_badges.models import Badge, UserBadge
from borrowd_groups.models import BorrowdGroup
from borrowd_users.models import BorrowdUser


class ProfilePageBadgesTests(TestCase):
    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="rowan", email="rowan@example.com", password="hunter22!"
        )
        self.client.force_login(self.user)

    def test_shows_every_badge_locked_by_default(self) -> None:
        response = self.client.get(reverse("profile"))

        self.assertContains(response, "My badges")
        for badge in Badge:
            self.assertContains(response, f"badges/{badge.value}-locked.png")

    def test_shows_the_color_art_for_an_earned_badge(self) -> None:
        UserBadge.objects.create(user=self.user, badge=Badge.CONFIDANT)

        response = self.client.get(reverse("profile"))

        self.assertContains(response, "badges/confidant.png")
        self.assertNotContains(response, "badges/confidant-locked.png")

    def test_tooltip_says_how_to_unlock_a_locked_badge(self) -> None:
        response = self.client.get(reverse("profile"))

        self.assertContains(response, 'aria-describedby="badge-tip-confidant"')
        self.assertContains(response, 'id="badge-tip-confidant"')
        self.assertContains(response, "Confidant: locked")
        self.assertContains(response, "Return 3 borrowed items with no disputes.")

    def test_tooltip_marks_an_earned_badge_as_unlocked(self) -> None:
        UserBadge.objects.create(user=self.user, badge=Badge.CONFIDANT)

        response = self.client.get(reverse("profile"))

        self.assertContains(response, "Confidant: unlocked")

    def test_my_badges_appears_after_personal_information(self) -> None:
        response = self.client.get(reverse("profile"))

        content = response.content.decode()
        self.assertLess(
            content.index("Personal information"), content.index("My badges")
        )


class PublicProfilePageBadgesTests(TestCase):
    def setUp(self) -> None:
        self.viewer = BorrowdUser.objects.create_user(
            username="viewer", email="viewer@example.com", password="password"
        )
        self.subject = BorrowdUser.objects.create_user(
            username="subject", email="subject@example.com", password="password"
        )
        group = BorrowdGroup.objects.create_group(
            name="Shared",
            created_by=self.viewer,
            updated_by=self.viewer,
            membership_requires_approval=False,
        )
        group.add_user(self.subject)
        self.client.force_login(self.viewer)

    def test_shows_the_badges_row_with_unlock_hints(self) -> None:
        response = self.client.get(reverse("public-profile", args=[self.subject.pk]))

        self.assertContains(response, "Badges")
        self.assertContains(response, "badges/confidant-locked.png")
        self.assertContains(response, "Return 3 borrowed items with no disputes.")

    def test_shows_the_color_art_for_a_badge_the_subject_has_earned(self) -> None:
        UserBadge.objects.create(user=self.subject, badge=Badge.CONFIDANT)

        response = self.client.get(reverse("public-profile", args=[self.subject.pk]))

        self.assertContains(response, "badges/confidant.png")

    def test_viewers_own_badges_do_not_show_on_someone_elses_profile(self) -> None:
        UserBadge.objects.create(user=self.viewer, badge=Badge.CONFIDANT)

        response = self.client.get(reverse("public-profile", args=[self.subject.pk]))

        self.assertNotContains(response, "badges/confidant.png")
