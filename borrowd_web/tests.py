from django.test import TestCase, override_settings
from django.urls import reverse

from borrowd_beta.models import BetaCode, BetaSignup
from borrowd_users.models import BorrowdUser
from borrowd_users.system import get_system_user


class IndexViewTests(TestCase):
    def test_anonymous_user_is_redirected_to_login(self) -> None:
        response = self.client.get(reverse("index"))
        self.assertRedirects(response, reverse("account_login"))

    def test_authenticated_user_is_redirected_to_item_list(self) -> None:
        user = BorrowdUser.objects.create_user(
            username="borrower", email="borrower@example.com", password="password"
        )
        self.client.force_login(user)

        response = self.client.get(reverse("index"))

        self.assertRedirects(response, reverse("item-list"))


@override_settings(BORROWD_BETA_ENABLED=True)
class BetaGateRedirectLoopTests(TestCase):
    """The login page is where anonymous users land when ungated, so it must
    itself be exempt from the beta gate -- otherwise the gate's own redirect
    target redirects right back into the gate. See BETA_SIGNUP_REDIRECT_PATH
    in borrowd/config/base.py."""

    def test_root_with_no_beta_cookie_resolves_to_login_without_looping(self) -> None:
        response = self.client.get("/", follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][0], reverse("account_login"))

    def test_login_page_with_no_beta_cookie_shows_beta_modal(self) -> None:
        response = self.client.get(reverse("account_login"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["has_beta_access"])
        self.assertContains(response, "This is a beta version of Borrow'd.")

    def test_root_with_valid_beta_cookie_redirects_to_login_without_modal(
        self,
    ) -> None:
        beta_code = BetaCode.objects.create(
            name="Test code", code="TESTCOD", created_by=get_system_user()
        )
        beta_signup = BetaSignup.objects.create(beta_code=beta_code)
        self.client.cookies["beta_key"] = str(beta_signup.token)

        response = self.client.get("/")
        self.assertRedirects(response, reverse("account_login"))

        login_response = self.client.get(reverse("account_login"))
        self.assertEqual(login_response.status_code, 200)
        self.assertTrue(login_response.context["has_beta_access"])
        self.assertNotContains(login_response, "This is a beta version of Borrow'd.")

    def test_non_exempt_page_with_no_beta_cookie_redirects_to_login(self) -> None:
        response = self.client.get(reverse("item-list"))
        self.assertRedirects(response, reverse("account_login"))

    def test_authenticated_user_without_beta_cookie_does_not_loop(self) -> None:
        user = BorrowdUser.objects.create_user(
            username="u", email="u@example.com", password="pw"
        )
        self.client.force_login(user)

        response = self.client.get("/", follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][0], reverse("item-list"))


class OnboardingStepLinksTests(TestCase):
    """Each step's Back/Continue links use {% url %}, not a hardcoded path --
    see CON-03 from the UX audit."""

    def setUp(self) -> None:
        user = BorrowdUser.objects.create_user(
            username="onboarder", email="onboarder@example.com", password="password"
        )
        self.client.force_login(user)

    def test_step2_continue_link_uses_the_named_url(self) -> None:
        response = self.client.get(reverse("onboarding_step2"))

        self.assertContains(response, f'href="{reverse("onboarding_step3")}"')
        self.assertNotContains(response, 'href="/onboarding/3"')


class OnboardingFinalStepTests(TestCase):
    """Onboarding ends by prompting direct signups to add an item or create a
    group, while invited users still land on their group's join page."""

    def setUp(self) -> None:
        user = BorrowdUser.objects.create_user(
            username="onboarder", email="onboarder@example.com", password="password"
        )
        self.client.force_login(user)

    def _set_post_onboarding_redirect(self, url: str) -> None:
        session = self.client.session
        session["post_onboarding_redirect"] = url
        session.save()

    def test_step3_continues_to_the_final_step(self) -> None:
        response = self.client.get(reverse("onboarding_step3"))

        self.assertContains(response, f'href="{reverse("onboarding_step4")}"')

    def test_direct_signup_gets_add_item_create_group_and_skip_choices(self) -> None:
        response = self.client.get(reverse("onboarding_step4"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{reverse("item-create")}"')
        self.assertContains(
            response, f'href="{reverse("borrowd_groups:group-create")}"'
        )
        self.assertContains(response, f'href="{reverse("onboarding_complete")}"')

    def test_skip_goes_to_item_search(self) -> None:
        response = self.client.get(reverse("onboarding_complete"))

        self.assertRedirects(response, reverse("item-list"))

    def test_invited_user_still_lands_on_the_group_join_page(self) -> None:
        join_path = reverse("borrowd_groups:group-join", args=["abc123"])
        self._set_post_onboarding_redirect(join_path)

        response = self.client.get(reverse("onboarding_step4"))
        self.assertRedirects(
            response, reverse("onboarding_complete"), fetch_redirect_response=False
        )

        response = self.client.get(reverse("onboarding_complete"))
        self.assertRedirects(response, join_path, fetch_redirect_response=False)

    def test_other_next_url_still_sees_the_choices_and_keeps_it_for_skip(self) -> None:
        next_url = reverse("faq")
        self._set_post_onboarding_redirect(next_url)

        response = self.client.get(reverse("onboarding_step4"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{reverse("item-create")}"')

        response = self.client.get(reverse("onboarding_complete"))
        self.assertRedirects(response, next_url, fetch_redirect_response=False)

    def test_complete_ignores_a_stored_link_to_another_site(self) -> None:
        self._set_post_onboarding_redirect("https://evil.example/")

        response = self.client.get(reverse("onboarding_complete"))

        self.assertRedirects(response, reverse("item-list"))

    def test_final_step_requires_login(self) -> None:
        self.client.logout()

        response = self.client.get(reverse("onboarding_step4"))

        self.assertEqual(response.status_code, 302)


# Written out rather than imported from the view, so dropping a path fails.
EXCLUDED_PATH_RULES = [
    {"/": "/admin/*", "exclude": True},
    {"/": "/static/*", "exclude": True},
    {"/": "/media/*", "exclude": True},
    {"/": "/.well-known/*", "exclude": True},
]


@override_settings(APPLE_TEAM_ID="ABCDE12345")
class AppleAppSiteAssociationTests(TestCase):
    url = "/.well-known/apple-app-site-association"

    def test_lists_the_native_app_for_universal_links(self) -> None:
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        details = response.json()["applinks"]["details"]
        self.assertEqual(details[0]["appIDs"], ["ABCDE12345.org.borrowd.app"])

    def test_only_non_page_paths_stay_in_the_browser(self) -> None:
        components = self.client.get(self.url).json()["applinks"]["details"][0][
            "components"
        ]

        # Exclusions only apply when listed before the catch-all, which sends
        # every other path to the app.
        self.assertEqual(components, [*EXCLUDED_PATH_RULES, {"/": "/*"}])

    @override_settings(APPLE_TEAM_ID="")
    def test_404s_when_team_id_is_not_configured(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 404)

    @override_settings(BORROWD_BETA_ENABLED=True)
    def test_is_served_past_the_beta_wall(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 200)


@override_settings(ANDROID_CERT_SHA256_FINGERPRINTS=["AA:BB", "CC:DD"])
class AssetLinksTests(TestCase):
    url = "/.well-known/assetlinks.json"

    def test_lists_the_native_app_for_app_links(self) -> None:
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        [statement] = response.json()
        self.assertEqual(
            statement["relation"], ["delegate_permission/common.handle_all_urls"]
        )
        self.assertEqual(
            statement["target"],
            {
                "namespace": "android_app",
                "package_name": "org.borrowd.app",
                "sha256_cert_fingerprints": ["AA:BB", "CC:DD"],
            },
        )

    def test_only_non_page_paths_stay_in_the_browser(self) -> None:
        [statement] = self.client.get(self.url).json()
        components = statement["relation_extensions"][
            "delegate_permission/common.handle_all_urls"
        ]["dynamic_app_link_components"]

        # Exclusions only apply when listed before the catch-all, which sends
        # every other path to the app.
        self.assertEqual(components, [*EXCLUDED_PATH_RULES, {"/": "*"}])

    @override_settings(ANDROID_CERT_SHA256_FINGERPRINTS=[])
    def test_404s_when_fingerprints_are_not_configured(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 404)

    @override_settings(BORROWD_BETA_ENABLED=True)
    def test_is_served_past_the_beta_wall(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 200)
