from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from borrowd_groups.models import BorrowdGroup
from borrowd_items.models import Item
from borrowd_items.search import SYNONYM_GROUPS, related_words
from borrowd_users.models import BorrowdUser


class RelatedWordsTests(SimpleTestCase):
    def test_includes_singular_and_plural_forms(self) -> None:
        for singular, plural in (
            ("pump", "pumps"),
            ("battery", "batteries"),
            ("wrench", "wrenches"),
            ("box", "boxes"),
            ("glass", "glasses"),
            ("knife", "knives"),
            ("vase", "vases"),
        ):
            with self.subTest(singular=singular):
                self.assertIn(plural, related_words(singular))
                self.assertIn(singular, related_words(plural))

    def test_includes_synonyms_of_either_form(self) -> None:
        self.assertIn("bicycle", related_words("bike"))
        self.assertIn("bicycles", related_words("bike"))
        self.assertIn("bicycle", related_words("bikes"))

    def test_a_word_belongs_to_one_synonym_group(self) -> None:
        words = [word for group in SYNONYM_GROUPS for word in group]

        self.assertCountEqual(words, set(words))


class ItemSearchTests(TestCase):
    """What the item list's `search` parameter finds."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.viewer = BorrowdUser.objects.create_user(
            username="viewer", email="viewer@example.com", password="password"
        )
        group = BorrowdGroup.objects.create_group(
            name="Neighbours",
            created_by=self.owner,
            updated_by=self.owner,
            membership_requires_approval=False,
        )
        group.add_user(self.viewer)
        self.client.force_login(self.viewer)

    def _create_item(
        self, name: str, description: str = "", owner: BorrowdUser | None = None
    ) -> Item:
        owner = owner or self.owner
        return Item.objects.create(
            name=name,
            description=description,
            owner=owner,
            created_by=owner,
            updated_by=owner,
            share_with_all_groups=True,
        )

    def _search(self, term: str) -> list[str]:
        response = self.client.get(reverse("item-list"), {"search": term})
        return sorted(item.name for item in response.context["object_list"])

    def test_synonyms_match_in_both_directions(self) -> None:
        self._create_item("Bicycle pump")
        self._create_item("Bike lock")

        self.assertEqual(self._search("bike pump"), ["Bicycle pump"])
        self.assertEqual(self._search("bicycle lock"), ["Bike lock"])

    def test_synonyms_match_in_the_description(self) -> None:
        self._create_item("Pump", description="Fits any BICYCLE.")

        self.assertEqual(self._search("bike"), ["Pump"])

    def test_plurals_match_in_both_directions(self) -> None:
        self._create_item("Bicycle pump")
        self._create_item("Folding chairs")

        self.assertEqual(self._search("pumps"), ["Bicycle pump"])
        self.assertEqual(self._search("chair"), ["Folding chairs"])

    def test_typos_are_corrected(self) -> None:
        self._create_item("Bicycle pump")
        self._create_item("Cordless drill")

        self.assertEqual(self._search("bicyle pump"), ["Bicycle pump"])
        self.assertEqual(self._search("drlil"), ["Cordless drill"])

    def test_a_typo_in_a_synonym_is_corrected(self) -> None:
        self._create_item("Bike pump")

        self.assertEqual(self._search("bicyle pump"), ["Bike pump"])

    def test_typos_are_not_corrected_when_the_term_matches(self) -> None:
        self._create_item("Hamper")
        self._create_item("Hammer")

        self.assertEqual(self._search("hammer"), ["Hammer"])

    def test_similar_words_for_different_things_do_not_match(self) -> None:
        self._create_item("Table")

        self.assertEqual(self._search("cable"), [])

    def test_every_word_must_match(self) -> None:
        self._create_item("Bicycle pump")
        self._create_item("Bicycle helmet")

        self.assertEqual(self._search("bike pump"), ["Bicycle pump"])
        self.assertEqual(self._search("bike trailer"), [])

    def test_words_match_in_any_order(self) -> None:
        self._create_item("Pump for bicycles")

        self.assertEqual(self._search("bike pump"), ["Pump for bicycles"])

    def test_part_of_a_word_still_matches(self) -> None:
        self._create_item("Screwdriver")

        self.assertEqual(self._search("screw"), ["Screwdriver"])

    def test_a_synonym_does_not_match_part_of_a_word(self) -> None:
        self._create_item("Cottage cheese press")

        self.assertEqual(self._search("crib"), [])

    def test_punctuation_is_searched_literally(self) -> None:
        self._create_item("Drill (18V)")

        self.assertEqual(self._search("(18V)"), ["Drill (18V)"])
        self.assertEqual(self._search("("), ["Drill (18V)"])
        self.assertEqual(self._search("["), [])

    def test_an_item_the_user_cannot_see_is_not_found(self) -> None:
        stranger = BorrowdUser.objects.create_user(
            username="stranger", email="stranger@example.com", password="password"
        )
        self._create_item("Bicycle pump", owner=stranger)

        for term in ("bicycle pump", "bike pump", "bicyle pump"):
            with self.subTest(term=term):
                self.assertEqual(self._search(term), [])
