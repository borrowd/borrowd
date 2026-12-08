import shutil
import tempfile
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from borrowd.management.commands.updatemessages import without_creation_date

HEADER = (
    'msgid ""\n'
    'msgstr ""\n'
    '"Project-Id-Version: borrowd\\n"\n'
    '"POT-Creation-Date: {date}\\n"\n'
    '"Content-Type: text/plain; charset=UTF-8\\n"\n'
    "\n"
)
OLD_DATE = "2026-01-01 00:00+0000"
NEW_DATE = "2026-12-08 12:00+0000"
MESSAGE = 'msgid "Hello"\nmsgstr ""\n'
NEW_MESSAGE = 'msgid "Goodbye"\nmsgstr ""\n'


class WithoutCreationDateTests(SimpleTestCase):
    def test_strips_only_the_creation_date_line(self) -> None:
        text = HEADER.format(date=OLD_DATE) + MESSAGE
        stripped = without_creation_date(text)
        self.assertNotIn("POT-Creation-Date", stripped)
        self.assertEqual(
            stripped, text.replace(f'"POT-Creation-Date: {OLD_DATE}\\n"\n', "")
        )

    def test_texts_differing_only_in_creation_date_compare_equal(self) -> None:
        self.assertEqual(
            without_creation_date(HEADER.format(date=OLD_DATE) + MESSAGE),
            without_creation_date(HEADER.format(date=NEW_DATE) + MESSAGE),
        )

    def test_other_changes_still_count(self) -> None:
        self.assertNotEqual(
            without_creation_date(HEADER.format(date=OLD_DATE) + MESSAGE),
            without_creation_date(HEADER.format(date=NEW_DATE) + NEW_MESSAGE),
        )


class UpdateMessagesCommandTests(SimpleTestCase):
    """Runs the command against a temporary locale tree with makemessages faked."""

    def setUp(self) -> None:
        self.base_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base_dir)
        self.pot = self.base_dir / "locale" / "django.pot"
        self.po = self.base_dir / "locale" / "en" / "LC_MESSAGES" / "django.po"
        self.po.parent.mkdir(parents=True)
        self.original = HEADER.format(date=OLD_DATE) + MESSAGE
        for path in (self.pot, self.po):
            path.write_text(self.original, encoding="utf-8")

        settings_override = override_settings(BASE_DIR=self.base_dir)
        settings_override.enable()
        self.addCleanup(settings_override.disable)

    def fake_makemessages(self, body: str) -> Callable[..., None]:
        def run(*args: Any, **kwargs: Any) -> None:
            for path in (self.pot, self.po):
                path.write_text(HEADER.format(date=NEW_DATE) + body, encoding="utf-8")

        return run

    def run_command(self, makemessages: Callable[..., None], *args: str) -> str:
        out = StringIO()
        with patch(
            "borrowd.management.commands.updatemessages.call_command",
            side_effect=makemessages,
        ):
            call_command("updatemessages", *args, stdout=out)
        return out.getvalue()

    def assert_catalogues_unchanged(self) -> None:
        for path in (self.pot, self.po):
            self.assertEqual(path.read_text(encoding="utf-8"), self.original)

    def test_header_only_change_leaves_files_alone(self) -> None:
        output = self.run_command(self.fake_makemessages(MESSAGE))
        self.assertIn("up to date", output)
        self.assert_catalogues_unchanged()

    def test_check_passes_on_header_only_change(self) -> None:
        output = self.run_command(self.fake_makemessages(MESSAGE), "--check")
        self.assertIn("up to date", output)
        self.assert_catalogues_unchanged()

    def test_real_change_is_written(self) -> None:
        output = self.run_command(self.fake_makemessages(NEW_MESSAGE))
        self.assertIn("Updated", output)
        for path in (self.pot, self.po):
            self.assertIn("Goodbye", path.read_text(encoding="utf-8"))

    def test_check_fails_on_drift_without_writing(self) -> None:
        with self.assertRaisesMessage(CommandError, "out of date"):
            self.run_command(self.fake_makemessages(NEW_MESSAGE), "--check")
        self.assert_catalogues_unchanged()

    def test_failed_makemessages_restores_catalogues(self) -> None:
        def half_write_then_fail(*args: Any, **kwargs: Any) -> None:
            self.pot.write_text("partial", encoding="utf-8")
            raise CommandError("xgettext failed")

        for args in ((), ("--check",)):
            with self.subTest(args=args):
                with self.assertRaisesMessage(CommandError, "xgettext failed"):
                    self.run_command(half_write_then_fail, *args)
                self.assert_catalogues_unchanged()


@skipUnless(shutil.which("xgettext"), "makemessages needs GNU gettext")
class CommittedCatalogueTests(SimpleTestCase):
    def test_committed_catalogue_is_current(self) -> None:
        call_command("updatemessages", "--check", stdout=StringIO())
