import re

from playwright.sync_api import Page, expect


class GroupJoinPage:
    """The join confirmation a logged-in user sees on opening an invite link."""

    def __init__(self, page: Page):
        self.page = page
        self.heading = page.get_by_role(
            "heading", name="Do you want to join this group?"
        )
        self.accept_button = page.locator("#accept-btn")

    def expect_opened(self):
        expect(self.page).to_have_url(re.compile(r"/groups/join/[^/]+/?$"))
        expect(self.heading).to_be_visible()
        expect(self.accept_button).to_be_visible()

    def expect_group_name(self, name: str):
        expect(self.page.get_by_text(name, exact=True)).to_be_visible()
