from faker import Faker
from pages.group_create_page import GroupCreatePage
from pages.group_details_page import GroupDetails
from pages.group_invite_page import GroupInvitePage
from pages.groups_page import GroupsPage
from playwright.sync_api import Page

fake = Faker()


def create_group_and_get_invite_link(page: Page, base_url: str, group_name: str) -> str:
    """Create a group through the UI and return its invite link."""
    groups = GroupsPage(page)
    page.goto(f"{base_url}/groups/")
    groups.expect_opened()
    groups.click_create_group_button()

    create = GroupCreatePage(page)
    create.expect_opened()
    create.fill_group_name(group_name)
    create.fill_group_description(fake.text(max_nb_chars=200))
    create.click_create_group_button()

    page.goto(f"{base_url}/groups/")
    groups.click_group_by_name(group_name)
    details = GroupDetails(page)
    details.expect_opened()
    details.click_get_invite_link()

    invite = GroupInvitePage(page)
    invite.expect_opened()
    return invite.get_join_url()
