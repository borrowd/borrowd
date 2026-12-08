from urllib.parse import quote

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import DO_NOTHING, SET_NULL, DateTimeField, ForeignKey
from guardian.mixins import GuardianUserMixin
from imagekit.models import ProcessedImageField
from imagekit.processors import ResizeToFit


class BorrowdUser(AbstractUser, GuardianUserMixin):
    """
    Borrow'd's custom user model, extending Django's AbstractUser.

    This class is currently _empty_. We originally created it in
    order to specify a custom model for Group permissions, but we
    have since moved away from that approach.

    Still, keeping this custom user model in case we want to extend
    it later.
    """

    # Override the inherited fields to make them required
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    created_by = ForeignKey(
        "self",
        related_name="+",  # No reverse relation needed
        null=True,
        blank=False,
        help_text="The user who created the user.",
        on_delete=DO_NOTHING,
    )
    created_at = DateTimeField(
        auto_now_add=True,
        help_text="The date and time at which the user was created.",
    )
    updated_by = ForeignKey(
        "self",
        related_name="+",  # No reverse relation needed
        null=True,
        blank=False,
        help_text="The last user who updated the user.",
        on_delete=DO_NOTHING,
    )
    updated_at = DateTimeField(
        auto_now=True,
        help_text="The date and time at which the user was last updated.",
    )
    deleted_at = DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text="Set when the record is soft-deleted. NULL means active.",
    )
    deleted_by = ForeignKey(
        "self",
        null=True,
        blank=True,
        default=None,
        on_delete=SET_NULL,
        related_name="+",
        help_text="Who performed the soft-delete. NULL means active or unknown.",
    )
    exclude_from_metrics = models.BooleanField(
        default=False,
        help_text=(
            "Excluded from activity metrics and reporting, e.g. test "
            "accounts. Activity is still recorded; reports filter it out."
        ),
    )

    @classmethod
    def lock_account(cls, pk: int) -> "BorrowdUser":
        """Fetch and lock this user until the transaction ends."""
        # Allow notifications and transactions to reference this user while locked.
        # https://docs.djangoproject.com/en/5.2/ref/models/querysets/#select-for-update
        # https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-ROWS
        return cls.objects.select_for_update(no_key=True, of=("self",)).get(pk=pk)


class Profile(models.Model):
    user = models.OneToOneField(BorrowdUser, on_delete=models.CASCADE)
    image = ProcessedImageField(
        upload_to="profile_pics/",
        processors=[ResizeToFit(1600, 1600)],
        format="JPEG",
        options={"quality": 75},
        null=True,
        blank=True,
    )
    bio = models.CharField(max_length=200, blank=True, default="")
    allow_pre_request_chat = models.BooleanField(
        default=True,
        help_text=(
            "Whether other users can message this user about their items"
            " before making a request."
        ),
    )
    join_group_nudge_sent = models.BooleanField(
        default=False,
        help_text=(
            "Whether this user has already been shown the one-time nudge to"
            " join a group after adding an item while in no active group."
        ),
    )
    add_item_nudge_sent = models.BooleanField(
        default=False,
        help_text=(
            "Whether this user has already been shown the one-time nudge to"
            " add an item after joining a group through an invite link while"
            " owning none."
        ),
    )
    add_profile_photo_nudge_sent = models.BooleanField(
        default=False,
        help_text=(
            "Whether this user has already been shown the one-time nudge to"
            " add a profile photo after creating a group while having none."
        ),
    )
    invite_friends_nudge_sent = models.BooleanField(
        default=False,
        help_text=(
            "Whether this user has already been shown the one-time nudge to"
            " invite friends to their group after adding a profile photo."
        ),
    )
    welcome_email_sent_at = DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "When the one-time welcome email was sent to this user."
            " NULL means not sent yet."
        ),
    )
    no_group_email_sent_at = DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "When the one-time email nudging this user to start a group was"
            " sent. NULL means not sent yet."
        ),
    )
    messages_seen_at = DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "When this user last opened Messages. Only conversations with"
            " messages sent after this count toward the menu badge."
            " NULL means never opened."
        ),
    )
    community_requests_seen_at = DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "When this user last opened Community requests. Only requests"
            " created after this count toward the menu badge."
            " NULL means never opened."
        ),
    )
    created_by = ForeignKey(
        BorrowdUser,
        related_name="+",  # No reverse relation needed
        null=False,
        blank=False,
        help_text="The user who created the profile.",
        on_delete=DO_NOTHING,
    )
    created_at = DateTimeField(
        auto_now_add=True,
        help_text="The date and time at which the profile was created.",
    )
    updated_by = ForeignKey(
        BorrowdUser,
        related_name="+",  # No reverse relation needed
        null=False,
        blank=False,
        help_text="The last user who updated the profile.",
        on_delete=DO_NOTHING,
    )
    updated_at = DateTimeField(
        auto_now=True,
        help_text="The date and time at which the profile was last updated.",
    )
    deleted_at = DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text="Set when the record is soft-deleted. NULL means active.",
    )
    deleted_by = ForeignKey(
        BorrowdUser,
        null=True,
        blank=True,
        default=None,
        on_delete=SET_NULL,
        related_name="+",
        help_text="Who performed the soft-delete. NULL means active or unknown.",
    )

    def full_name(self) -> str:
        return f"{self.user.first_name} {self.user.last_name}"

    def __str__(self) -> str:
        return f"Profile '{self.full_name()}' for User '{self.user}'"

    @property
    def profile_pic(self) -> str:
        try:
            return str(self.image.url)
        except Exception:
            name = quote(self.full_name() or "User")
            return f"https://ui-avatars.com/api/?name={name}&background=random"


class SearchTarget(models.TextChoices):
    ITEMS = "items", "Items"
    GROUPS = "groups", "Groups"


class SearchTerm(models.Model):
    """
    Store search terms entered by users so we can power UX features like
    "recent searches" and analyze search effectiveness.

    Append-only behavior:
    - Each search creates a row so we preserve full search history.
    """

    user = models.ForeignKey(
        "borrowd_users.BorrowdUser",
        on_delete=models.CASCADE,
        related_name="search_terms",
    )
    target = models.CharField(
        max_length=10,
        choices=SearchTarget.choices,
    )
    # Stored for UX (case/spacing as normalized by `record_search`).
    term_raw = models.CharField(max_length=200)
    # Lowercased + whitespace collapsed for analytics queries.
    term_normalized = models.CharField(max_length=200)

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    class Meta:
        indexes = [
            # Fast "latest searches per user per target" queries.
            models.Index(fields=["user", "target", "-created_at"]),
            # Fast "latest searches by target" analytics queries.
            models.Index(fields=["target", "-created_at"]),
        ]
        ordering = ["-created_at"]

    @staticmethod
    def _normalize(term: str) -> tuple[str, str]:
        # Collapse whitespace so term analytics stay consistent.
        cleaned = " ".join(term.strip().split())
        normalized = cleaned.lower()
        return cleaned, normalized

    @classmethod
    def record_search(cls, user: BorrowdUser, target: SearchTarget, term: str) -> None:
        if not user.is_authenticated:
            return

        cleaned, normalized = cls._normalize(term)
        if not cleaned or not normalized:
            return

        # Enforce max length for DB fields.
        cleaned = cleaned[:200]
        normalized = normalized[:200]

        cls.objects.create(
            user=user,
            target=target,
            term_raw=cleaned,
            term_normalized=normalized,
        )


class UserActivityDay(models.Model):
    """
    One row per user per UTC calendar day they made an authenticated
    request, written by RecordUserActivityMiddleware. Lets reports compute
    monthly active users and cohort retention for any past month from real
    activity, rather than last_login (which session persistence makes
    unreliable).
    """

    user = models.ForeignKey(
        "borrowd_users.BorrowdUser",
        on_delete=models.CASCADE,
        related_name="activity_days",
    )
    date = models.DateField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "date"], name="unique_activity_day_per_user"
            )
        ]
