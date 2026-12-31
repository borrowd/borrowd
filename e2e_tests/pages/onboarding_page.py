import re

from playwright.sync_api import Page, expect


class OnboardingPage:
    """The four steps a new user walks through after signing up."""

    STEP_HEADINGS = {
        1: "Groups",
        2: "Items",
        3: "Community requests",
        4: "Ready to start sharing?",
    }

    def __init__(self, page: Page):
        self.page = page
        self.continue_link = page.get_by_role("link", name="Continue", exact=True)
        self.get_started_link = page.get_by_role("link", name="Get started", exact=True)
        self.add_item_link = page.get_by_role("link", name="Add an item", exact=True)
        self.create_group_link = page.get_by_role(
            "link", name="Create a group", exact=True
        )
        self.skip_link = page.get_by_role("link", name="Skip for now", exact=True)

    def expect_step(self, number: int):
        expect(self.page).to_have_url(re.compile(rf"/onboarding/{number}/?$"))
        expect(
            self.page.get_by_role(
                "heading", name=self.STEP_HEADINGS[number], exact=True
            )
        ).to_be_visible()

    def finish_introduction(self):
        """Go through steps 1 to 3, leaving by the button that ends step 3."""
        self.expect_step(1)
        self.continue_link.click()
        self.expect_step(2)
        self.continue_link.click()
        self.expect_step(3)
        self.get_started_link.click()

    def click_add_item(self):
        self.add_item_link.click()

    def click_create_group(self):
        self.create_group_link.click()

    def click_skip(self):
        self.skip_link.click()
