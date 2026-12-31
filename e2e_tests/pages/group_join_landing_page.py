import re

from playwright.sync_api import Page, expect


class GroupJoinLandingPage:
    """What a logged-out visitor sees on opening a group invite link."""

    def __init__(self, page: Page):
        self.page = page
        self.heading = page.get_by_role("heading", name="You're invited!")
        self.invited_group = page.locator("#invited-group")
        self.signup_button = page.get_by_role("link", name="Sign up to join")
        self.login_button = page.get_by_role("link", name="Log in", exact=True)

    def expect_opened(self):
        expect(self.page).to_have_url(re.compile(r"/groups/join/[^/]+/?$"))
        expect(self.heading).to_be_visible()
        expect(self.signup_button).to_be_visible()
        expect(self.login_button).to_be_visible()

    def expect_group_name(self, name: str):
        expect(self.invited_group.get_by_role("heading", name=name)).to_be_visible()

    def click_login(self):
        self.login_button.click()

    def click_sign_up(self):
        self.signup_button.click()
