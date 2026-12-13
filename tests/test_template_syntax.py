import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

TOKEN = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}")
OPENERS = ("{%", "{{", "{#")
TEMPLATE_SUFFIXES = {".html", ".txt", ".svg"}


class TemplateSyntaxTests(SimpleTestCase):
    """Django reads a tag, variable or `{# #}` comment only when it opens and
    closes on one line. One that spans lines isn't recognised and renders as
    literal text in the page, so multi-line comments use `{% comment %}`."""

    def test_every_tag_variable_and_comment_fits_on_one_line(self) -> None:
        templates = Path(settings.BASE_DIR) / "templates"
        found = [
            path
            for path in sorted(templates.rglob("*"))
            if path.suffix in TEMPLATE_SUFFIXES
        ]
        self.assertTrue(found, "no templates found to check")

        problems = [
            f"{path.relative_to(templates)}:{number}: {line.strip()[:80]}"
            for path in found
            for number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            )
            if any(opener in TOKEN.sub("", line) for opener in OPENERS)
        ]

        self.assertEqual(
            problems,
            [],
            "Template syntax that opens on one line and closes on another:\n"
            + "\n".join(problems),
        )
