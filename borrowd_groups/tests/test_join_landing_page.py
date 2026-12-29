from urllib.parse import urlencode

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from borrowd_groups.models import BorrowdGroup, Membership
from borrowd_groups.views import InviteSigner
from borrowd_users.models import BorrowdUser


class GroupJoinLandingPageTests(TestCase):
    """
    Logged-out visitors opening an invite link see a landing page about
    Borrow'd and the group, instead of being sent straight to log in.
    """

    def setUp(self) -> None:
        self.moderator = BorrowdUser.objects.create_user(
            username="moderator",
            email="moderator@example.com",
            password="password",
            first_name="Morgan",
            last_name="Moderator",
        )
        self.group = BorrowdGroup.objects.create_group(
            name="Maple Street Neighbours",
            description="Tools and toys on Maple Street.",
            created_by=self.moderator,
            updated_by=self.moderator,
            membership_requires_approval=False,
        )
        encoded = InviteSigner.sign_invite(self.group.pk, self.group.invite_code)
        self.join_path = reverse(
            "borrowd_groups:group-join", kwargs={"encoded": encoded}
        )
        self.next_query = urlencode({"next": self.join_path})

    def test_logged_out_valid_link_shows_landing_page(self) -> None:
        response = self.client.get(self.join_path)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "groups/group_join_landing.html")
        self.assertContains(response, self.group.name)
        self.assertContains(response, "Tools and toys on Maple Street.")
        self.assertContains(response, "Borrow'd helps you borrow and lend things")
        self.assertContains(response, 'href="https://borrowd.org"')

    def test_landing_page_links_to_signup_and_login_with_next(self) -> None:
        response = self.client.get(self.join_path)

        self.assertContains(
            response, f'href="{reverse("account_signup")}?{self.next_query}"'
        )
        self.assertContains(
            response, f'href="{reverse("account_login")}?{self.next_query}"'
        )

    def test_landing_page_hides_members(self) -> None:
        response = self.client.get(self.join_path)

        self.assertNotIn("members_data", response.context)
        self.assertNotContains(response, "Morgan")
        self.assertNotContains(response, "Moderator")

    def test_logged_out_invalid_link_shows_error_page(self) -> None:
        path = reverse("borrowd_groups:group-join", kwargs={"encoded": "garbage"})

        response = self.client.get(path)

        self.assertTemplateUsed(response, "groups/group_join_error.html")
        self.assertTemplateNotUsed(response, "groups/group_join_landing.html")
        self.assertContains(response, "Invite link invalid", status_code=400)

    def test_logged_out_link_after_reset_shows_error_page(self) -> None:
        self.group.reset_invite_code(by=self.moderator)

        response = self.client.get(self.join_path)

        self.assertTemplateUsed(response, "groups/group_join_error.html")
        self.assertNotContains(response, self.group.name, status_code=400)

    def test_link_to_a_deleted_group_shows_error_page(self) -> None:
        self.group.deleted_at = timezone.now()
        self.group.save()

        response = self.client.get(self.join_path)

        self.assertTemplateUsed(response, "groups/group_join_error.html")
        self.assertNotContains(response, self.group.name, status_code=400)

    def test_logged_in_user_cannot_join_a_deleted_group(self) -> None:
        self.group.deleted_at = timezone.now()
        self.group.save()
        outsider = BorrowdUser.objects.create_user(
            username="outsider", email="outsider@example.com", password="password"
        )
        self.client.force_login(outsider)

        response = self.client.post(self.join_path)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            Membership.objects.filter(user=outsider, group=self.group).exists()
        )

    def test_only_a_valid_link_is_remembered_for_after_onboarding(self) -> None:
        invalid_path = reverse(
            "borrowd_groups:group-join", kwargs={"encoded": "garbage"}
        )

        self.client.get(invalid_path)
        self.assertNotIn("post_onboarding_redirect", self.client.session)

        self.client.get(self.join_path)
        self.assertEqual(
            self.client.session["post_onboarding_redirect"], self.join_path
        )

    def test_landing_page_is_kept_out_of_search_results(self) -> None:
        response = self.client.get(self.join_path)

        self.assertEqual(response.headers["X-Robots-Tag"], "noindex")

    def test_logged_out_head_request_is_not_sent_to_login(self) -> None:
        response = self.client.head(self.join_path)

        self.assertEqual(response.status_code, 200)

    def test_logged_out_post_redirects_to_login(self) -> None:
        response = self.client.post(self.join_path)

        self.assertRedirects(
            response,
            f"{reverse('account_login')}?{self.next_query}",
            fetch_redirect_response=False,
        )

    def test_logged_in_valid_link_shows_join_confirmation(self) -> None:
        outsider = BorrowdUser.objects.create_user(
            username="outsider", email="outsider@example.com", password="password"
        )
        self.client.force_login(outsider)

        response = self.client.get(self.join_path)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "groups/group_join.html")
        self.assertTemplateNotUsed(response, "groups/group_join_landing.html")
        self.assertIn("members_data", response.context)

    def test_signup_from_landing_page_returns_to_join_page(self) -> None:
        signup_response = self.client.post(
            f"{reverse('custom_signup')}?{self.next_query}",
            {
                "email": "newcomer@example.com",
                "first_name": "Nia",
                "last_name": "Newcomer",
                "password1": "Correct-Horse-9",
                "password2": "Correct-Horse-9",
                "next": self.join_path,
            },
        )
        self.assertRedirects(
            signup_response,
            reverse("onboarding_step1"),
            fetch_redirect_response=False,
        )

        response = self.client.get(reverse("onboarding_complete"))

        self.assertRedirects(response, self.join_path)
