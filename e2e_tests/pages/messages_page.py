from playwright.sync_api import Page, expect


class MessagesPage:
    """The list of the user's conversations."""

    def __init__(self, page: Page):
        self.page = page
        self.heading = page.get_by_role("heading", name="Messages")
        self.archived_toggle = page.get_by_role("link", name="Archived", exact=True)

    def conversation(self, item_name: str):
        return self.page.get_by_role("link").filter(has_text=item_name)

    def open(self, base_url: str):
        self.page.goto(f"{base_url}/messages/", wait_until="domcontentloaded")
        expect(self.heading).to_be_visible()

    def show_archived(self):
        self.archived_toggle.click()

    def open_conversation(self, item_name: str):
        self.conversation(item_name).click()
