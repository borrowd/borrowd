import re

from django.conf import settings
from django.test import SimpleTestCase

PLAIN_ATTRIBUTES = r"(?:alt|aria-label|placeholder|value)"
RAW_TRANSLATE_IN_ATTRIBUTE = re.compile(
    rf"""\b{PLAIN_ATTRIBUTES}\s*=\s*["'][^"']*\{{%\s*(?:translate|trans)\b"""
)


class TranslatedAttributeEscapingTests(SimpleTestCase):
    def test_no_template_puts_raw_translate_tag_in_a_plain_attribute(self) -> None:
        offenders = []
        for path in (settings.BASE_DIR / "templates").rglob("*.html"):
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                if "<c-" in line:
                    continue
                if RAW_TRANSLATE_IN_ATTRIBUTE.search(line):
                    offenders.append(f"{path.relative_to(settings.BASE_DIR)}:{number}")
        self.assertEqual(offenders, [])
