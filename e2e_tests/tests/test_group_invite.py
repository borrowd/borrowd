from uuid import uuid4

import allure
import pytest
from faker import Faker
from pages.group_create_page import GroupCreatePage
from pages.auth_flow import AuthFlow
from pages.group_details_page import GroupDetails
from pages.group_invite_page import GroupInvitePage
from pages.group_join_landing_page import GroupJoinLandingPage
from pages.group_join_page import GroupJoinPage
from pages.groups_page import GroupsPage

fake = Faker()


@pytest.mark.regression
@allure.feature("Groups")
@allure.title("Moderator can generate an invite link for their group")
@allure.severity(allure.severity_level.CRITICAL)
def test_group_invite_link(user_page, base_url):
    group_name = f"E2E {fake.company()[:25]} {uuid4().hex[:8]}"

    with allure.step("Create a group"):
        user_page.goto(f"{base_url}/groups/")
        groups = GroupsPage(user_page)
        groups.expect_opened()
        groups.click_create_group_button()

        create = GroupCreatePage(user_page)
        create.expect_opened()
        create.fill_group_name(group_name)
        create.fill_group_description(fake.text(max_nb_chars=200))
        create.click_create_group_button()

    with allure.step("Open group detail page"):
        user_page.goto(f"{base_url}/groups/")
        groups.expect_opened()
        groups.click_group_by_name(group_name)

        details = GroupDetails(user_page)
        details.expect_opened()

    with allure.step("Navigate to invite link page"):
        details.click_get_invite_link()

        invite = GroupInvitePage(user_page)
        invite.expect_opened()

    with allure.step("Verify group name, QR code, and invite URL are shown"):
        invite.expect_group_name(group_name)
        invite.expect_join_link_not_empty()


@pytest.mark.regression
@allure.feature("Groups")
@allure.title("Logged-out visitor opening an invite link sees the landing page")
@allure.severity(allure.severity_level.CRITICAL)
def test_invite_link_landing_page_for_logged_out_visitor(
    user_page, anonymous_page, base_url, borrower_email, borrower_password
):
    group_name = f"E2E {fake.company()[:25]} {uuid4().hex[:8]}"

    with allure.step("Moderator creates a group and copies its invite link"):
        user_page.goto(f"{base_url}/groups/")
        groups = GroupsPage(user_page)
        groups.expect_opened()
        groups.click_create_group_button()

        create = GroupCreatePage(user_page)
        create.expect_opened()
        create.fill_group_name(group_name)
        create.fill_group_description(fake.text(max_nb_chars=200))
        create.click_create_group_button()

        user_page.goto(f"{base_url}/groups/")
        groups.click_group_by_name(group_name)
        details = GroupDetails(user_page)
        details.expect_opened()
        details.click_get_invite_link()

        invite = GroupInvitePage(user_page)
        invite.expect_opened()
        join_url = invite.get_join_url()

    with allure.step("Logged-out visitor opens the link and sees the landing page"):
        anonymous_page.goto(join_url)
        landing = GroupJoinLandingPage(anonymous_page)
        landing.expect_opened()
        landing.expect_group_name(group_name)

    with allure.step("Visitor logs in and lands on the join confirmation"):
        landing.click_login()
        AuthFlow(anonymous_page).login_with_email_password(
            borrower_email, borrower_password
        )

        join = GroupJoinPage(anonymous_page)
        join.expect_opened()
        join.expect_group_name(group_name)
