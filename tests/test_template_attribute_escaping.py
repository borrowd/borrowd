import re
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import translation
from django.utils.safestring import SafeData, mark_safe
from notifications.signals import notify

from borrowd_groups.models import BorrowdGroup
from borrowd_items.models import Item
from borrowd_notifications.models import NotificationType
from borrowd_users.models import BorrowdUser
from borrowd_users.system import get_system_user

# Template code inside a tag or attribute can contain quotes of its own, so it
# is matched as a unit.
_CODE = r"\{%.*?%\}|\{\{.*?\}\}"
_HTML_TAG = re.compile(
    rf"<[a-zA-Z][\w.\-]*((?:\"(?:{_CODE}|[^\"])*\"|'(?:{_CODE}|[^'])*'|{_CODE}|[^<>\"'])*)>",
    re.DOTALL,
)
_ATTRIBUTE_VALUE = re.compile(rf"=\"((?:{_CODE}|[^\"])*)\"", re.DOTALL)
_ESCAPED_BLOCK = re.compile(
    r"\{% filter escape_quotes %\}.*?\{% endfilter %\}", re.DOTALL
)
_TRANSLATE_TAG = re.compile(r"\{%-?\s*(?:blocktrans(?:late)?|trans(?:late)?)\b(.*?)%\}")
_STORED_TRANSLATION = re.compile(r"\b(?:as|asvar)\s+(\w+)")
_OUTPUT = re.compile(r"\{\{(.*?)\}\}")
_ESCAPING_FILTERS = ("|force_escape", "|escape_quotes", "|escapejs")


def unescaped_translations(source: str) -> Iterator[str]:
    """Yields the template code in `source` that puts translated text into an
    attribute without escaping it."""
    stored = {
        match[1]
        for tag in _TRANSLATE_TAG.finditer(source)
        for match in _STORED_TRANSLATION.finditer(tag[1])
    }
    for html_tag in _HTML_TAG.finditer(source):
        for attribute in _ATTRIBUTE_VALUE.finditer(html_tag[1]):
            value = _ESCAPED_BLOCK.sub("", attribute[1])
            for tag in _TRANSLATE_TAG.finditer(value):
                if not _STORED_TRANSLATION.search(tag[1]):
                    yield tag[0]
            for output in _OUTPUT.finditer(value):
                expression = output[1]
                is_translation = "_(" in expression or stored.intersection(
                    re.findall(r"\w+", expression)
                )
                if is_translation and not any(
                    name in expression for name in _ESCAPING_FILTERS
                ):
                    yield output[0]


class TranslatedAttributeSourceTests(SimpleTestCase):
    """Every translated attribute in templates/ uses an escaped form (see
    "Translating HTML and Cotton component attributes" in AGENTS.md)."""

    def test_no_template_puts_an_unescaped_translation_in_an_attribute(self) -> None:
        templates_dir = Path(settings.BASE_DIR) / "templates"
        found = [
            f"{path.relative_to(templates_dir)}: {code}"
            for path in sorted(templates_dir.rglob("*.html"))
            for code in unescaped_translations(path.read_text(encoding="utf-8"))
        ]

        self.assertEqual(found, [])

    def test_unescaped_forms_are_detected(self) -> None:
        for source in (
            """<img alt="{% translate 'Logo' %}">""",
            """<img alt="{% translate "Logo" %}">""",
            """<c-modal modal_title="{% trans 'Leave' %}" />""",
            """<img alt="{{ _('Logo') }}">""",
            """{% translate "Logo" as logo %}<img alt="{{ name|default:logo }}">""",
            """<img alt="{% blocktranslate %}{{ name }} logo{% endblocktranslate %}">""",
            """{% blocktranslate asvar logo %}Logo{% endblocktranslate %}<img alt="{{ logo }}">""",
        ):
            with self.subTest(source=source):
                self.assertTrue(list(unescaped_translations(source)))

    def test_escaped_forms_are_accepted(self) -> None:
        for source in (
            """<img alt="{{ _('Logo')|force_escape }}">""",
            """{% translate "Logo" as logo %}<img alt="{{ logo|force_escape }}">""",
            """<img alt="{% filter escape_quotes %}{% blocktranslate %}{{ name }} logo{% endblocktranslate %}{% endfilter %}">""",
            """<p>{% translate "Logo" %}</p>""",
        ):
            with self.subTest(source=source):
                self.assertEqual(list(unescaped_translations(source)), [])


class EscapeQuotesFilterTests(SimpleTestCase):
    def _render(self, value: str) -> str:
        return Template("{% load attribute_filters %}{{ value|escape_quotes }}").render(
            Context({"value": value})
        )

    def test_replaces_quotes_left_in_escaped_text(self) -> None:
        self.assertEqual(
            self._render(mark_safe('Tom &amp; Jo "banner"')),
            "Tom &amp; Jo &quot;banner&quot;",
        )

    def test_escapes_text_that_is_not_escaped_yet(self) -> None:
        self.assertEqual(self._render('<b> & "x"'), "&lt;b&gt; &amp; &quot;x&quot;")


_INJECTED = "data-injected"


def _translate_with_quotes(message: str) -> str:
    """A translation that adds an attribute wherever its quotes aren't escaped."""
    translated = f'{message}" {_INJECTED}="'
    return mark_safe(translated) if isinstance(message, SafeData) else translated


class _InjectedAttributeFinder(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if any(name == _INJECTED for name, _ in attrs):
            self.found.append(self.get_starttag_text() or tag)


@override_settings(MESSAGING_ENABLED=True)
class QuotesInTranslationsTests(TestCase):
    """Pages keep their markup when every translation contains a quote."""

    def setUp(self) -> None:
        self.user = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        other = BorrowdUser.objects.create_user(
            username="other", email="other@example.com", password="password"
        )
        self.group = BorrowdGroup.objects.create_group(
            name="Tom & Jo",
            created_by=self.user,
            updated_by=self.user,
            membership_requires_approval=False,
            logo="groups/logo.png",
            banner="groups/banner.png",
        )
        self.group.add_user(other)
        self.item, self.others_item = (
            Item.objects.create(
                name=name, owner=owner, created_by=owner, updated_by=owner
            )
            for name, owner in (("Ladder", self.user), ("Drill", other))
        )
        with self.captureOnCommitCallbacks(execute=True):
            notify.send(
                get_system_user(),
                recipient=[self.user],
                verb=NotificationType.GROUP_CREATED_NEEDS_PHOTO.value,
                action_object=self.group,
                target=self.group,
            )

    def _assert_markup_survives(self, url: str) -> str:
        translation.gettext("")  # Loads the function being replaced.
        with mock.patch(
            "django.utils.translation._trans.gettext", _translate_with_quotes
        ):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(_INJECTED, content)
        finder = _InjectedAttributeFinder()
        finder.feed(content)
        self.assertEqual(finder.found, [])
        return content

    def test_signed_out_pages(self) -> None:
        for name in (
            "account_login",
            "account_reset_password",
            "account_request_login_code",
        ):
            with self.subTest(name=name):
                self._assert_markup_survives(reverse(name))

    def test_signed_in_pages(self) -> None:
        self.client.force_login(self.user)
        for url in (
            reverse("item-list"),
            reverse("item-create"),
            reverse("item-detail", args=[self.item.pk]),
            reverse("item-detail", args=[self.others_item.pk]),
            reverse("item-edit", args=[self.item.pk]),
            reverse("profile-inventory"),
            reverse("profile"),
            reverse("borrowd_groups:group-list"),
            reverse("borrowd_groups:group-create"),
            reverse("borrowd_groups:group-detail", args=[self.group.pk]),
            reverse("borrowd_groups:group-invite", args=[self.group.pk]),
            reverse("community-request-list"),
            reverse("community-request-create"),
            reverse("chat-thread-list"),
            reverse("notification-inbox"),
            reverse("notification-preferences"),
        ):
            with self.subTest(url=url):
                self._assert_markup_survives(url)

    def test_names_inside_translated_attributes_are_escaped_once(self) -> None:
        self.client.force_login(self.user)

        content = self._assert_markup_survives(reverse("borrowd_groups:group-list"))

        self.assertIn('alt="Tom &amp; Jo banner', content)
