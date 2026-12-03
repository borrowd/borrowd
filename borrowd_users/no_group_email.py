"""The one-time email nudging a user to start a group, sent a week after
they join if they're still not in one."""

from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import timezone

from borrowd_groups.models import Membership, MembershipStatus
from borrowd_users.emails import (
    build_onboarding_email,
    get_onboarding_email_recipients,
    send_once,
)
from borrowd_users.models import BorrowdUser

NO_GROUP_EMAIL_DELAY = timedelta(days=7)
# Keeps this email from landing right after the welcome email. Matches the
# usual spacing (welcome on day 1, this on day 7), so it only delays users
# whose welcome email went out late, such as those who joined just before
# both emails shipped.
MIN_GAP_AFTER_WELCOME_EMAIL = timedelta(days=6)
# There's no upper age cutoff, so the first run after this ships reaches every
# existing user without a group; capping each run spreads that out.
NO_GROUP_EMAIL_BATCH_SIZE = 200


def get_users_due_no_group_email() -> list[BorrowdUser]:
    """Recipients who joined at least `NO_GROUP_EMAIL_DELAY` ago, haven't had
    this email or the welcome email in the last `MIN_GAP_AFTER_WELCOME_EMAIL`,
    and are neither an active member of a group nor waiting for approval to
    join one."""
    now = timezone.now()
    in_or_joining_a_group = Membership.objects.filter(
        user=OuterRef("pk"),
        group__deleted_at__isnull=True,
        status__in=[MembershipStatus.ACTIVE, MembershipStatus.PENDING],
    )
    return list(
        get_onboarding_email_recipients()
        .filter(
            date_joined__lte=now - NO_GROUP_EMAIL_DELAY,
            profile__no_group_email_sent_at__isnull=True,
        )
        .exclude(profile__welcome_email_sent_at__gt=now - MIN_GAP_AFTER_WELCOME_EMAIL)
        .exclude(Exists(in_or_joining_a_group))
        .order_by("date_joined")[:NO_GROUP_EMAIL_BATCH_SIZE]
    )


def build_no_group_email(user: BorrowdUser) -> EmailMultiAlternatives:
    return build_onboarding_email(
        user,
        subject="Who would you lend a ladder to?",
        template_name="users/emails/no_group",
        context={
            "cta_url": settings.BASE_URL + reverse("borrowd_groups:group-create"),
        },
    )


def send_due_no_group_emails() -> int:
    """Send the no-group email to every user who is due one. Returns count sent."""
    return send_once(
        get_users_due_no_group_email(),
        sent_at_field="no_group_email_sent_at",
        build_email=build_no_group_email,
    )
