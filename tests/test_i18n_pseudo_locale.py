import math
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless

import polib
from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import translation

from borrowd_items.models import Item
from borrowd_users.models import BorrowdUser

PSEUDO_LOCALE = "xx"


def pseudo_translate(text: str) -> str:
    return f"[{text}{'~' * math.ceil(len(text) * 0.3)}]"


def build_pseudo_catalog(locale_dir: Path) -> None:
    # makemessages deletes locale/django.pot, which is committed for Weblate.
    pot_path = settings.BASE_DIR / "locale" / "django.pot"
    pot_content = pot_path.read_bytes()
    try:
        call_command(
            "makemessages",
            locale=[PSEUDO_LOCALE],
            ignore_patterns=[".venv", "node_modules"],
            verbosity=0,
        )
    finally:
        pot_path.write_bytes(pot_content)
    # makemessages always writes to the project's own locale/, ignoring LOCALE_PATHS.
    catalog_dir = locale_dir / PSEUDO_LOCALE
    shutil.move(settings.BASE_DIR / "locale" / PSEUDO_LOCALE, catalog_dir)
    po_path = catalog_dir / "LC_MESSAGES" / "django.po"
    catalog = polib.pofile(str(po_path))
    # A new catalog's placeholder Plural-Forms header can't be parsed when loaded.
    catalog.metadata["Plural-Forms"] = "nplurals=2; plural=(n != 1);"
    for entry in catalog:
        if entry.msgid_plural:
            entry.msgstr_plural = {
                0: pseudo_translate(entry.msgid),
                1: pseudo_translate(entry.msgid_plural),
            }
        else:
            entry.msgstr = pseudo_translate(entry.msgid)
    catalog.save_as_mofile(str(po_path.with_suffix(".mo")))


@skipUnless(shutil.which("xgettext"), "makemessages needs GNU gettext")
class PseudoLocaleRenderingTests(TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        locale_dir = TemporaryDirectory()
        cls.addClassCleanup(locale_dir.cleanup)
        overrides = override_settings(
            LOCALE_PATHS=[locale_dir.name],
            LANGUAGES=[("en", "English"), (PSEUDO_LOCALE, "Pseudo")],
        )
        overrides.enable()
        cls.addClassCleanup(overrides.disable)
        build_pseudo_catalog(Path(locale_dir.name))

    def test_page_renders_pseudo_translated_text(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="pseudo"))
        response = self.client.get(
            reverse("notification-inbox"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(response, pseudo_translate("No notifications yet."))

    def test_base_layout_is_translated_and_labelled(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="layout"))
        response = self.client.get(
            reverse("notification-inbox"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(response, f'<html lang="{PSEUDO_LOCALE}">')
        self.assertContains(response, pseudo_translate("Add to Home Screen"))

    def test_item_status_and_messages_are_translated(self) -> None:
        owner = BorrowdUser.objects.create(username="owner")
        item = Item.objects.create(
            name="Ladder", owner=owner, created_by=owner, updated_by=owner
        )
        with translation.override(PSEUDO_LOCALE):
            status_text = item.get_action_context_for(owner).status_text
        self.assertEqual(
            status_text,
            pseudo_translate("This is your item and it is available for borrowing."),
        )

        self.client.force_login(owner)
        response = self.client.post(
            reverse("item-delete", args=[item.pk]),
            HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE,
            follow=True,
        )
        self.assertContains(response, pseudo_translate("Item deleted."))

    def test_inventory_is_translated(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="lender"))
        response = self.client.get(
            reverse("profile-inventory"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(response, pseudo_translate("You have no items yet."))
        self.assertContains(response, pseudo_translate("Lending"))

    def test_profile_stats_and_json_messages_are_translated(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="profile"))
        response = self.client.get(
            reverse("profile"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(response, pseudo_translate("Successful borrows"))

        response = self.client.post(
            reverse("profile-delete-photo"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertEqual(
            response.json()["message"],
            pseudo_translate("No profile picture to delete."),
        )

    def test_signup_page_and_errors_are_translated(self) -> None:
        response = self.client.post(
            reverse("custom_signup"),
            {"password1": "lowercase"},
            HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE,
        )
        self.assertContains(response, pseudo_translate("Create your account"))
        self.assertContains(
            response,
            pseudo_translate(
                "Password must contain both uppercase and lowercase characters."
            ),
        )

    def test_group_list_scope_labels_are_translated(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="member"))
        response = self.client.get(
            reverse("borrowd_groups:group-list"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(response, pseudo_translate("You manage"))

    @override_settings(MESSAGING_ENABLED=True)
    def test_conversation_list_is_translated(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="chatter"))
        response = self.client.get(
            reverse("chat-thread-list"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(
            response, pseudo_translate("You have no conversations yet.")
        )
        self.assertContains(
            response,
            pseudo_translate("%(count)d unread conversations") % {"count": 0},
        )

    def test_community_request_list_is_translated(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="requester"))
        response = self.client.get(
            reverse("community-request-list"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(
            response, pseudo_translate("There are no community requests right now.")
        )
        self.assertContains(response, pseudo_translate("Yours"))

    def test_faq_is_translated(self) -> None:
        self.client.force_login(BorrowdUser.objects.create(username="reader"))
        response = self.client.get(reverse("faq"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE)
        self.assertContains(response, pseudo_translate("Who can see my items?"))
        self.assertContains(
            response,
            pseudo_translate(
                "Only people in the groups you've joined can see or request to "
                "borrow your items."
            ),
        )


class ProductionLanguageTests(TestCase):
    def test_pseudo_locale_request_gets_clean_english(self) -> None:
        self.assertNotIn(PSEUDO_LOCALE, dict(settings.LANGUAGES))
        self.client.force_login(BorrowdUser.objects.create(username="english"))
        response = self.client.get(
            reverse("notification-inbox"), HTTP_ACCEPT_LANGUAGE=PSEUDO_LOCALE
        )
        self.assertContains(response, "No notifications yet.")
        self.assertNotContains(response, "[No notifications")
