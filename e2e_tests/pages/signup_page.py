import re

from playwright.sync_api import Page, expect


class SignupPage:
    def __init__(self, page: Page):
        self.page = page
        self.heading = page.get_by_role("heading", name="Create your account")
        self.first_name_input = page.get_by_label("First name", exact=True)
        self.last_name_input = page.get_by_label("Last name", exact=True)
        self.email_input = page.get_by_label("Email", exact=True)
        self.password_input = page.get_by_label("Password", exact=True)
        self.confirm_password_input = page.get_by_label("Confirm password", exact=True)
        self.continue_button = page.get_by_role("button", name="Continue", exact=True)

    def expect_opened(self):
        expect(self.page).to_have_url(re.compile(r"/signup/?(\?.*)?$"))
        expect(self.heading).to_be_visible()

    def sign_up(self, first_name: str, last_name: str, email: str, password: str):
        self.first_name_input.fill(first_name)
        self.last_name_input.fill(last_name)
        self.email_input.fill(email)
        self.password_input.fill(password)
        self.confirm_password_input.fill(password)
        self.continue_button.click()
