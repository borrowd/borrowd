import allure
import pytest
from faker import Faker
from pages.profile_page import ProfilePage
from playwright.sync_api import expect

fake = Faker()


@pytest.mark.regression
@allure.feature("Profile")
@allure.title("Profile page loads and displays personal information")
@allure.severity(allure.severity_level.NORMAL)
def test_profile_loads(user_page, base_url):
    with allure.step("Navigate to profile page"):
        user_page.goto(f"{base_url}/profile/")

    with allure.step("Verify all profile form fields are visible"):
        profile = ProfilePage(user_page)
        profile.expect_opened()
        profile.open_personal_info()


@pytest.mark.regression
@allure.feature("Profile")
@allure.title("User can update their bio on the profile page")
@allure.severity(allure.severity_level.NORMAL)
def test_update_profile_bio(user_page, base_url):
    new_bio = fake.text(max_nb_chars=100)

    with allure.step("Navigate to profile page"):
        user_page.goto(f"{base_url}/profile/")
        profile = ProfilePage(user_page)
        profile.expect_opened()
        profile.open_personal_info()

    with allure.step("Update bio and submit"):
        profile.fill_bio(new_bio)
        profile.click_update()

    with allure.step("Verify bio was saved"):
        profile.expect_opened()
        profile.open_personal_info()
        profile.expect_bio_value(new_bio)


@pytest.mark.regression
@allure.feature("Profile")
@allure.title("Tapping a badge shows how to unlock it")
@allure.severity(allure.severity_level.NORMAL)
def test_badge_tooltip_shows_unlock_hint(user_page, base_url):
    with allure.step("Navigate to profile page"):
        user_page.goto(f"{base_url}/profile/")
        profile = ProfilePage(user_page)
        profile.expect_opened()

    with allure.step("Tooltip is hidden until the badge is tapped"):
        expect(profile.badges_heading).to_be_visible()
        expect(profile.badge_tooltip("confidant")).to_be_hidden()

    with allure.step("Tap the Confidant badge and read its tooltip"):
        profile.tap_badge("Confidant")
        profile.expect_badge_tooltip(
            "confidant", "Return 3 borrowed items with no disputes."
        )

    with allure.step("Pressing Escape closes the tooltip"):
        user_page.keyboard.press("Escape")
        expect(profile.badge_tooltip("confidant")).to_be_hidden()
