from uuid import uuid4

import allure
import pytest
from pages.conversation_page import ConversationPage
from pages.item_details_page import ItemDetails
from pages.item_flow import create_item
from pages.messages_page import MessagesPage
from playwright.sync_api import Page


def _open_conversation_on_both_sides(
    borrower_page: Page, lender_page: Page, base_url: str
) -> tuple[ConversationPage, ConversationPage]:
    """Start a conversation about a new item; return each side's open page.

    From here on neither page is reloaded by the test, so anything one side
    sees of the other's actions arrived through polling.
    """
    item_name = f"E2E chat {uuid4().hex[:8]}"
    item_id = create_item(lender_page, base_url, item_name)

    borrower_page.goto(f"{base_url}/items/{item_id}/", wait_until="domcontentloaded")
    ItemDetails(borrower_page).message_lender()
    borrower = ConversationPage(borrower_page)
    borrower.expect_opened()

    lender_messages = MessagesPage(lender_page)
    lender_messages.open(base_url)
    lender_messages.open_conversation(item_name)
    lender = ConversationPage(lender_page)
    lender.expect_opened()
    lender.expect_pre_request()
    return borrower, lender


@pytest.mark.regression
@allure.feature("Messaging")
@allure.title("Borrower and lender chat, and see each other's changes without a reload")
@allure.severity(allure.severity_level.CRITICAL)
def test_conversation_updates_live(borrower_page: Page, lender_page: Page, base_url):
    with allure.step("Borrower starts a conversation and the lender opens it"):
        borrower, lender = _open_conversation_on_both_sides(
            borrower_page, lender_page, base_url
        )

    with allure.step("Messages reach the other participant's open page"):
        borrower.send_message("Is this free on Saturday?")
        lender.expect_message("Is this free on Saturday?")
        lender.send_message("Yes, come by any time.")
        borrower.expect_message("Yes, come by any time.")

    with allure.step("Requesting the item makes the lender's open page active"):
        borrower.request_item()
        lender.expect_active()

    with allure.step("Closing another conversation archives the lender's open page"):
        borrower, lender = _open_conversation_on_both_sides(
            borrower_page, lender_page, base_url
        )
        borrower.close_conversation()
        lender.expect_archived("Closed")
