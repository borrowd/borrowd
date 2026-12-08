import re
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser

# Directories that hold no translatable application text.
IGNORE_PATTERNS = [
    ".venv",
    "node_modules",
    "build",
    "media",
    "mobile",
    "e2e_tests",
    "docs",
    "staticfiles",
]

# Rewritten on every run, so it never counts as a change.
CREATION_DATE = re.compile(r'^"POT-Creation-Date: .*\\n"\n', re.MULTILINE)


def catalogue_paths() -> list[Path]:
    locale_dir = Path(settings.BASE_DIR) / "locale"
    return [
        locale_dir / "django.pot",
        locale_dir / "en" / "LC_MESSAGES" / "django.po",
    ]


def without_creation_date(text: str) -> str:
    return CREATION_DATE.sub("", text)


class Command(BaseCommand):
    help = (
        "Regenerate the English translation catalogue (locale/en) and the "
        "template Weblate starts new languages from (locale/django.pot). "
        "With --check, fail instead if they are out of date."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--check",
            action="store_true",
            help="Leave the catalogues untouched and exit with an error if "
            "regenerating them would change them.",
        )

    def handle(self, *args: Any, check: bool, **options: Any) -> None:
        paths = catalogue_paths()
        before = {path: path.read_text(encoding="utf-8") for path in paths}

        changed: list[Path] = []
        try:
            call_command(
                "makemessages",
                locale=["en"],
                keep_pot=True,
                add_location="file",
                ignore_patterns=IGNORE_PATTERNS,
                verbosity=0,
            )
            changed = [
                path
                for path in paths
                if without_creation_date(path.read_text(encoding="utf-8"))
                != without_creation_date(before[path])
            ]
        finally:
            # Also runs if makemessages fails, so a failed run never leaves
            # the catalogues half rewritten.
            for path in paths:
                if check or path not in changed:
                    path.write_text(before[path], encoding="utf-8")

        names = ", ".join(str(path.relative_to(settings.BASE_DIR)) for path in changed)
        if check and changed:
            raise CommandError(
                f"Translation catalogue out of date: {names}. Run "
                "`uv run manage.py updatemessages` and commit the result."
            )
        if changed:
            self.stdout.write(f"Updated {names}.")
        else:
            self.stdout.write("Translation catalogues are up to date.")
