from datetime import datetime

import allure
import pytest
from pages.conversation_page import ConversationPage
from pages.item_flow import create_item
from pages.messages_page import MessagesPage
from pages.search_page import SearchPage
from playwright.sync_api import Page


@pytest.mark.regression
@allure.feature("Borrowing")
@allure.title("Full borrow and return flow — from request to confirmed return")
@allure.severity(allure.severity_level.BLOCKER)
def test_borrow_and_return_item(borrower_page: Page, lender_page: Page, base_url):
    item_name = f"E2E borrow {datetime.now().strftime('%H%M%S')}"

    with allure.step("Lender creates an item shared with the group"):
        item_id = create_item(lender_page, base_url, item_name)

    borrower_search_page = SearchPage(borrower_page, item_id)
    # The lender acts on their own item from the inventory, where each card
    # sits in a section named for the item's current state.
    lender_incoming_request = SearchPage(
        lender_page, item_id, "incoming-borrow-requests"
    )
    lender_lent_item = SearchPage(lender_page, item_id, "owned-items-lent")

    with allure.step("Borrower requests the item"):
        borrower_search_page.open_and_search(base_url, item_name)
        borrower_search_page.click_request_item()
        borrower_search_page.confirm_request_modal_opens()
        borrower_search_page.confirm_request_modal_click_agree()
        borrower_search_page.expect_item_is_reqested_by_borrower()

    with allure.step("Lender accepts the request"):
        lender_incoming_request.open_inventory(base_url)
        lender_incoming_request.expect_item_is_reqested_by_lender()
        lender_incoming_request.click_accept_borrowing_request()
        lender_incoming_request.accept_request_modal_opens()
        lender_incoming_request.accept_request_modal_click_agree()

    with allure.step("Borrower confirms pickup"):
        borrower_search_page.open_and_search(base_url, item_name)
        borrower_search_page.expect_request_is_accepted()
        borrower_search_page.click_confirm_pick_up()
        borrower_search_page.confirm_collection_modal_opens()
        borrower_search_page.confirm_collection_modal_click_confirm()

    with allure.step("Lender confirms pickup"):
        lender_lent_item.open_inventory(base_url)
        lender_lent_item.click_confirm_pick_up()
        lender_lent_item.confirm_collection_modal_lender_opens()
        lender_lent_item.confirm_collection_modal_lender_click_confirm()
        lender_lent_item.expect_item_is_collected()

    with allure.step("Lender's lent item offers Give away from the overflow menu"):
        lender_lent_item.expect_give_away_only_in_overflow_menu()
        lender_lent_item.open_overflow_menu()
        lender_lent_item.expect_overflow_menu_inside_card()
        lender_lent_item.close_overflow_menu_with_escape()
        lender_lent_item.open_overflow_menu()
        lender_lent_item.open_give_away_modal_and_cancel()

    with allure.step("Lender confirms return"):
        lender_lent_item.open_inventory(base_url)
        # The lender's "Confirm returned" button is the CONFIRM_RETURNED action,
        # whose modal is the "confirm-returned" one.
        lender_lent_item.click_confirm_returned_button()
        lender_lent_item.confirm_returned_modal_borrower_opens()
        lender_lent_item.confirm_returned_modal_borrower_click_confirm_returned()

    with allure.step(
        "Item is available again immediately, without borrower confirmation"
    ):
        borrower_search_page.open_and_search(base_url, item_name)
        borrower_search_page.expect_item_is_available()

    with allure.step("The transaction's conversation is archived as returned"):
        borrower_messages = MessagesPage(borrower_page)
        borrower_messages.open(base_url)
        borrower_messages.show_archived()
        borrower_messages.open_conversation(item_name)
        ConversationPage(borrower_page).expect_archived("Returned")
