from dataclasses import dataclass

from django.db.models import (
    CASCADE,
    CharField,
    DateTimeField,
    ForeignKey,
    Model,
    TextChoices,
    UniqueConstraint,
)
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from borrowd_users.models import BorrowdUser


class Badge(TextChoices):
    """
    Every badge a user can earn, in profile display order. The value doubles
    as the static asset name: a badge's art lives at `static/badges/<value>.png`
    (earned) and `static/badges/<value>-locked.png` (not yet earned).
    """

    SHARING_IS_CARING = "sharing-is-caring", _("Sharing is Caring")
    SOCIAL_BUTTERFLY = "social-butterfly", _("Social Butterfly")
    LOCAL_ACTIVIST = "local-activist", _("Local Activist")
    CONFIDANT = "confidant", _("Confidant")


@dataclass(frozen=True)
class BadgeCriteria:
    threshold: int
    # What a user has to do to earn the badge, shown in its tooltip.
    unlock_hint: Promise


BADGE_CRITERIA: dict[Badge, BadgeCriteria] = {
    Badge.SHARING_IS_CARING: BadgeCriteria(
        threshold=5, unlock_hint=_("Add 5 items to share with your groups.")
    ),
    Badge.SOCIAL_BUTTERFLY: BadgeCriteria(
        threshold=5, unlock_hint=_("Start a group that grows to 5 members.")
    ),
    Badge.LOCAL_ACTIVIST: BadgeCriteria(threshold=2, unlock_hint=_("Start 2 groups.")),
    Badge.CONFIDANT: BadgeCriteria(
        threshold=3, unlock_hint=_("Return 3 borrowed items with no disputes.")
    ),
}


class UserBadge(Model):
    """Records that a user has earned a badge."""

    user = ForeignKey(BorrowdUser, on_delete=CASCADE, related_name="earned_badges")
    badge = CharField(max_length=50, choices=Badge.choices)
    earned_at = DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"{self.user} earned {self.get_badge_display()}"

    class Meta:
        constraints = [
            UniqueConstraint(fields=["user", "badge"], name="unique_user_badge"),
        ]
