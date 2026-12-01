from typing import Any, cast

from django import forms
from django.core.files.uploadedfile import UploadedFile
from django.core.validators import FileExtensionValidator
from django.utils.translation import gettext_lazy as _

from borrowd.validators import (
    ALLOWED_IMAGE_ACCEPT,
    ALLOWED_IMAGE_EXTENSIONS,
    validate_image_dimensions,
    validate_image_size,
)
from borrowd_groups.models import BorrowdGroup
from borrowd_users.models import BorrowdUser

DUPLICATE_GROUP_NAME_ERROR = _("You already have a group with this name.")


class BorrowdGroupForm(forms.ModelForm[BorrowdGroup]):
    user: BorrowdUser | None

    banner = forms.ImageField(
        required=False,
        label=_("Picture (optional)"),
        validators=[
            FileExtensionValidator(allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)
        ],
        widget=forms.ClearableFileInput(
            attrs={
                "class": (
                    "block w-full text-sm text-gray-600 file:font-semibold "
                    "file:mr-3 file:py-2 file:px-4 "
                    "file:rounded-md file:border-0 "
                    "file:bg-gray-100 file:text-gray-900 "
                    "hover:file:bg-gray-200 "
                ),
                "accept": ALLOWED_IMAGE_ACCEPT,
            }
        ),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.user = cast(BorrowdUser | None, kwargs.pop("user", None))
        super().__init__(*args, **kwargs)

    class Meta:
        model = BorrowdGroup

        fields = [
            "name",
            "description",
            "banner",
            "membership_requires_approval",
            # Only applies when the group requires approval to join; the form
            # shows it only while that box is ticked.
            "members_can_share_invite_link",
        ]

        labels = {
            "name": _("Group name"),
            "description": _("Group description"),
            "membership_requires_approval": "",
            "members_can_share_invite_link": "",
        }

        widgets = {
            "name": forms.TextInput(
                attrs={
                    "class": "flex justify-center items-center gap-[10px] w-full py-[10.5px] px-3",
                    "placeholder": "100 Broadway Ave Neighbors",
                }
            ),
            "description": forms.Textarea(
                attrs={
                    "class": "block w-full h-20 px-3 py-2 box-border",
                    "placeholder": _("Enter a helpful description for your group"),
                }
            ),
            "membership_requires_approval": forms.CheckboxInput(
                attrs={
                    "class": "h-5 w-5 shrink-0 rounded-md border-gray-300 text-black focus:ring-0",
                    "x-model": "requiresApproval",
                }
            ),
            "members_can_share_invite_link": forms.CheckboxInput(
                attrs={
                    "class": "h-5 w-5 shrink-0 rounded-md border-gray-300 text-black focus:ring-0",
                }
            ),
        }

    def clean_banner(self) -> UploadedFile | None:
        banner: UploadedFile | None = self.cleaned_data.get("banner")
        if banner:
            validate_image_size(banner)
            validate_image_dimensions(banner)
        return banner

    def clean_name(self) -> str:
        name: str | None = self.cleaned_data.get("name")

        if not name:
            raise forms.ValidationError(_("Group name is required."))

        # Check for duplicate group names owned by the same user
        queryset = BorrowdGroup.objects.filter(
            name=name,
            created_by=self.user,
        )

        if self.instance.pk:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise forms.ValidationError(DUPLICATE_GROUP_NAME_ERROR)

        return name


class GroupCreateForm(BorrowdGroupForm):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # New groups start open to join; the model default still applies to
        # groups created in code.
        self.fields["membership_requires_approval"].initial = False


class GroupUpdateForm(BorrowdGroupForm):
    pass
