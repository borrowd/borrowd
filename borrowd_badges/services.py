from dataclasses import dataclass

from django.templatetags.static import static

from borrowd_groups.models import BorrowdGroup, Membership, MembershipStatus
from borrowd_items.models import Item, Transaction, TransactionStatus
from borrowd_notifications.services import NotificationService
from borrowd_users.models import BorrowdUser

from .models import BADGE_CRITERIA, Badge, UserBadge


@dataclass(frozen=True)
class BadgeDisplay:
    slug: str
    name: str
    unlock_hint: str
    earned: bool
    icon_url: str


def get_badge_display_list(user: BorrowdUser) -> list[BadgeDisplay]:
    """Every badge for display on a profile, each annotated with whether
    `user` has earned it and which art (color or locked) to show.
    """
    earned = set(UserBadge.objects.filter(user=user).values_list("badge", flat=True))
    return [
        BadgeDisplay(
            slug=badge.value,
            name=str(badge.label),
            unlock_hint=str(BADGE_CRITERIA[badge].unlock_hint),
            earned=badge.value in earned,
            icon_url=static(
                f"badges/{badge.value}.png"
                if badge.value in earned
                else f"badges/{badge.value}-locked.png"
            ),
        )
        for badge in Badge
    ]


def _award_if_reached(
    user_id: int, badge: Badge, count: int, *, notify_user: bool
) -> None:
    # Takes an id rather than a user so callers holding only a foreign key
    # (a group's creator) don't fetch the user row.
    if count < BADGE_CRITERIA[badge].threshold:
        return
    user_badge, created = UserBadge.objects.get_or_create(user_id=user_id, badge=badge)
    if created and notify_user:
        NotificationService.send_badge_earned(user_badge)


def award_sharing_is_caring_if_needed(
    user: BorrowdUser, *, notify_user: bool = True
) -> None:
    """Awards "Sharing is Caring" once a user has 5 items in their inventory.
    Called from `ItemCreateView.form_valid` -- the one place a user adds an
    item through the app -- rather than an Item post_save signal, so it
    fires only on a user's own deliberate action and not on every incidental
    `Item.objects.create()` elsewhere (fixtures, other flows).
    """
    count = Item.objects.filter(owner=user).count()
    _award_if_reached(user.pk, Badge.SHARING_IS_CARING, count, notify_user=notify_user)


def award_local_activist_if_needed(
    user: BorrowdUser, *, notify_user: bool = True
) -> None:
    """Awards "Local Activist" once a user has created 2 groups. Called
    from `GroupCreateView.form_valid` for the same reason as above.
    """
    count = BorrowdGroup.objects.filter(
        created_by=user, deleted_at__isnull=True
    ).count()
    _award_if_reached(user.pk, Badge.LOCAL_ACTIVIST, count, notify_user=notify_user)


def award_social_butterfly_if_needed(
    group: BorrowdGroup, *, notify_user: bool = True
) -> None:
    """Awards "Social Butterfly" to a group's creator once that group has 5
    active members. A membership can become active through several distinct
    flows (a direct add, an invite link, or a moderator approving a pending
    request), so this is called from a Membership post_save signal (see
    borrowd_groups/signals.py) rather than from any one view. A soft-deleted
    group never awards it.
    """
    if group.deleted_at is not None:
        return
    count = Membership.objects.filter(
        group=group, status=MembershipStatus.ACTIVE
    ).count()
    _award_if_reached(
        group.created_by_id, Badge.SOCIAL_BUTTERFLY, count, notify_user=notify_user
    )


def award_confidant_if_needed(
    borrower: BorrowdUser, *, notify_user: bool = True
) -> None:
    """Awards "Confidant" once a user has returned 3 borrowed items without
    a dispute ever being raised on those transactions. Called whenever a
    transaction reaches RETURNED (see borrowd_badges/signals.py).
    """
    count = Transaction.objects.filter(
        party2=borrower,
        status=TransactionStatus.RETURNED,
        disputed_at__isnull=True,
    ).count()
    _award_if_reached(borrower.pk, Badge.CONFIDANT, count, notify_user=notify_user)


def backfill_badges() -> None:
    """Awards every badge its current holders qualify for. Awards normally
    happen when the qualifying action does, so this catches up users who
    qualified before badges existed. Safe to rerun: awards are idempotent. Sends
    no notifications, since the badges were earned some time ago.

    Runs from a data migration, so it loads only the columns the checks need:
    selecting a live model's full row on a fresh database would fail once a
    later migration adds a column the schema doesn't have yet.
    """
    for user in BorrowdUser.objects.filter(deleted_at__isnull=True).only("pk"):
        award_sharing_is_caring_if_needed(user, notify_user=False)
        award_local_activist_if_needed(user, notify_user=False)
        award_confidant_if_needed(user, notify_user=False)
    for group in BorrowdGroup.objects.filter(deleted_at__isnull=True).only(
        "pk", "deleted_at", "created_by"
    ):
        award_social_butterfly_if_needed(group, notify_user=False)
