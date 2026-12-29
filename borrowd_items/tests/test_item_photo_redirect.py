from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.urls import reverse

from borrowd_items.models import Item
from borrowd_items.tests.test_photo_size_validation import create_test_image
from borrowd_users.models import BorrowdUser


@override_settings(
    STORAGES={
        **settings.STORAGES,
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    }
)
class ItemPhotoRedirectTests(TestCase):
    """Adding a photo returns the owner to `next` only if it's on this site."""

    def setUp(self) -> None:
        self.owner = BorrowdUser.objects.create_user(
            username="owner", email="owner@example.com", password="password"
        )
        self.item = Item.objects.create(
            name="Drill",
            description="A drill",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        self.client.force_login(self.owner)

    def add_photo(self, next_url: str) -> HttpResponse:
        photo = SimpleUploadedFile(
            "drill.jpg", create_test_image().read(), content_type="image/jpeg"
        )
        response = self.client.post(
            reverse(
                "itemphoto-create",
                kwargs={"item_pk": self.item.pk},
                query={"next": next_url},
            ),
            {"image": photo},
        )
        assert isinstance(response, HttpResponse)
        return response

    def test_a_link_to_this_site_is_followed(self) -> None:
        item_url = reverse("item-detail", args=[self.item.pk])

        response = self.add_photo(item_url)

        self.assertRedirects(response, item_url)

    def test_a_link_to_another_site_goes_to_the_edit_page(self) -> None:
        response = self.add_photo("https://evil.example/")

        self.assertRedirects(response, reverse("item-edit", args=[self.item.pk]))
