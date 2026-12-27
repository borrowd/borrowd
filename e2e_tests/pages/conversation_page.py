import re

from playwright.sync_api import Page, expect


class ConversationPage:
    """One open conversation: its messages, status, composer and actions.

    The page polls for changes, so the expectations here also hold for changes
    the other participant makes, without a reload.
    """

    def __init__(self, page: Page):
        self.page = page
        self.messages = page.locator("#chat-messages")
        self.status = page.locator("#chat-conversation-status")

        self.message_input = page.get_by_placeholder("Write a message")
        self.send_button = page.get_by_role("button", name="Send", exact=True)
        self.archived_notice = page.get_by_text("This conversation is archived")

        self.request_item_button = page.get_by_role("button", name="Request item")
        self.request_modal = page.locator("#request-item-from-chat-modal")

        self.close_button = page.locator("#chat-close-conversation-action").get_by_role(
            "button", name="Close conversation"
        )
        self.close_modal = page.locator("#close-conversation-modal")

    def expect_opened(self):
        expect(self.page).to_have_url(re.compile(r"/messages/\d+/$"))
        expect(self.messages).to_be_attached()

    def send_message(self, text: str):
        self.message_input.fill(text)
        self.send_button.click()
        self.expect_message(text)
        expect(self.message_input).to_have_value("")

    def expect_message(self, text: str):
        expect(self.messages.get_by_text(text, exact=True)).to_be_visible()

    def request_item(self):
        self.request_item_button.click()
        self.request_modal.get_by_role("button", name="Agree").click()

    def close_conversation(self):
        self.close_button.click()
        self.close_modal.get_by_role("button", name="Close conversation").click()

    def expect_pre_request(self):
        expect(self.message_input).to_be_visible()
        expect(self.close_button).to_be_visible()

    def expect_active(self):
        expect(self.status).to_have_text("Active")
        expect(self.close_button).to_have_count(0)
        expect(self.message_input).to_be_visible()

    def expect_archived(self, reason: str):
        expect(self.status).to_have_text(reason)
        expect(self.archived_notice).to_be_visible()
        expect(self.message_input).to_have_count(0)
