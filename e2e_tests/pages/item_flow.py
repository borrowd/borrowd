import re

from faker import Faker
from pages.inventory_page import InventoryPage
from pages.item_add_new_page import AddNewItem
from playwright.sync_api import Page, expect

fake = Faker()


def create_item(page: Page, base_url: str, item_name: str) -> str:
    """Create an item shared with all of the user's groups; return its id."""
    page.goto(f"{base_url}/profile/inventory/", wait_until="domcontentloaded")
    inventory = InventoryPage(page)
    inventory.expect_opened()
    inventory.click_add_item_button()

    add = AddNewItem(page)
    add.expect_opened()
    add.fill_item_name(item_name)
    add.fill_item_description(fake.text(max_nb_chars=100))
    add.click_categories_button()
    add.select_random_categories(available=["Other"], min_count=1, max_count=1)
    add.click_add_item_button()

    inventory.expect_opened()
    inventory.click_item_by_name(item_name)
    expect(page).to_have_url(re.compile(r"/items/\d+/?(\?.*)?$"))
    match = re.search(r"/items/(\d+)", page.url)
    assert match is not None
    return match.group(1)
