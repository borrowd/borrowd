from django.test import TestCase
from django.urls import reverse

from borrowd_users.models import BorrowdUser


class SignupRedirectTests(TestCase):
    """The `next` link on a signup is kept for after onboarding only if it
    leads to this site."""

    def sign_up(self, next_url: str, *, in_query: bool = False) -> None:
        data = {
            "email": f"newcomer{BorrowdUser.objects.count()}@example.com",
            "first_name": "Nia",
            "last_name": "Newcomer",
            "password1": "Correct-Horse-9",
            "password2": "Correct-Horse-9",
        }
        url = reverse("custom_signup")
        if in_query:
            url = reverse("custom_signup", query={"next": next_url})
        else:
            data["next"] = next_url
        response = self.client.post(url, data)
        self.assertRedirects(response, reverse("onboarding_step1"))

    def test_links_to_other_sites_are_not_kept(self) -> None:
        for next_url in (
            "https://evil.example/",
            "//evil.example/",
            "///evil.example/",
            "/\\evil.example/",
            "javascript:alert(1)",
        ):
            for in_query in (False, True):
                with self.subTest(next_url=next_url, in_query=in_query):
                    self.client.logout()
                    self.sign_up(next_url, in_query=in_query)
                    self.assertNotIn("post_onboarding_redirect", self.client.session)

    def test_a_link_to_this_site_is_followed_after_onboarding(self) -> None:
        self.sign_up(reverse("faq"))

        response = self.client.get(reverse("onboarding_complete"))

        self.assertRedirects(response, reverse("faq"))
