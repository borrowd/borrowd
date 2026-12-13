from django.test import TestCase
from django.utils.safestring import SafeString

from borrowd_community_requests.card_helper import build_commmunity_request_card
from borrowd_community_requests.models import CommunityRequest
from borrowd_items.models import ItemCategory
from borrowd_users.models import BorrowdUser


class BuildCommunityRequestCardTests(TestCase):
    requester: BorrowdUser
    other_user: BorrowdUser
    community_request: CommunityRequest

    @classmethod
    def setUpTestData(cls) -> None:
        cls.requester = BorrowdUser.objects.create(
            username="requester", email="requester@example.com", first_name="Rae"
        )
        cls.other_user = BorrowdUser.objects.create(
            username="other", email="other@example.com"
        )
        cls.community_request = CommunityRequest.objects.create(
            requester=cls.requester,
            category=ItemCategory.objects.create(
                name="Tools", description="Tools category"
            ),
            item_name="Drill",
        )

    def test_banner_icon_is_markup_not_escaped_text(self) -> None:
        """The icon is marked safe, so templates render the SVG instead of
        showing its source."""
        for viewer in (self.requester, self.other_user):
            with self.subTest(viewer=viewer.username):
                card = build_commmunity_request_card(self.community_request, viewer)

                self.assertIsInstance(card["banner_icon"], SafeString)
                self.assertTrue(card["banner_icon"].startswith("<svg"))
