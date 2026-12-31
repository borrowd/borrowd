from uuid import uuid4

import allure
import pytest
from faker import Faker
from pages.auth_flow import AuthFlow
from pages.group_create_page import GroupCreatePage
from pages.group_flow import create_group_and_get_invite_link
from pages.group_join_landing_page import GroupJoinLandingPage
from pages.group_join_page import GroupJoinPage
from pages.item_add_new_page import AddNewItem
from pages.items_page import ItemsPage
from pages.onboarding_page import OnboardingPage
from pages.signup_page import SignupPage
from playwright.sync_api import Page

fake = Faker()


def _sign_up_as_new_user(page: Page) -> None:
    signup = SignupPage(page)
    signup.expect_opened()
    signup.sign_up(
        first_name=fake.first_name(),
        last_name=fake.last_name(),
        email=f"e2e-{uuid4().hex}@example.com",
        # Its own random value: a password resembling the email is rejected.
        password=f"Pw-{uuid4().hex}",
    )


@pytest.mark.regression
@allure.feature("Onboarding")
@allure.title("New user signs up, walks through onboarding and can take each way out")
@allure.severity(allure.severity_level.CRITICAL)
def test_direct_signup_walks_through_onboarding(anonymous_page, base_url):
    onboarding = OnboardingPage(anonymous_page)

    with allure.step("Sign up from the login page"):
        auth = AuthFlow(anonymous_page)
        auth.open_base(base_url)
        auth.click_sign_up()
        _sign_up_as_new_user(anonymous_page)

    with allure.step("Walk through steps 1 to 4"):
        onboarding.finish_introduction()
        onboarding.expect_step(4)

    with allure.step("'Add an item' opens the item form"):
        onboarding.click_add_item()
        AddNewItem(anonymous_page).expect_opened()

    with allure.step("'Create a group' opens the group form"):
        anonymous_page.go_back()
        onboarding.expect_step(4)
        onboarding.click_create_group()
        GroupCreatePage(anonymous_page).expect_opened()

    with allure.step("'Skip for now' opens the item list"):
        anonymous_page.go_back()
        onboarding.expect_step(4)
        onboarding.click_skip()
        ItemsPage(anonymous_page).expect_opened()


@pytest.mark.regression
@allure.feature("Onboarding")
@allure.title("User who signs up from an invite link ends onboarding on the join page")
@allure.severity(allure.severity_level.CRITICAL)
def test_invited_signup_ends_on_group_join_page(user_page, anonymous_page, base_url):
    group_name = f"E2E {fake.company()[:25]} {uuid4().hex[:8]}"

    with allure.step("Moderator creates a group and copies its invite link"):
        join_url = create_group_and_get_invite_link(user_page, base_url, group_name)

    with allure.step("Visitor opens the link and signs up"):
        anonymous_page.goto(join_url)
        landing = GroupJoinLandingPage(anonymous_page)
        landing.expect_opened()
        landing.click_sign_up()
        _sign_up_as_new_user(anonymous_page)

    with allure.step("Onboarding skips step 4 and ends on the group's join page"):
        OnboardingPage(anonymous_page).finish_introduction()
        join = GroupJoinPage(anonymous_page)
        join.expect_opened()
        join.expect_group_name(group_name)
