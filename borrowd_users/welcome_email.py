"""The one-time welcome email sent to each user a day after they join."""

from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.urls import reverse
from django.utils import timezone

from borrowd_groups.models import BorrowdGroup, MembershipStatus
from borrowd_users.emails import (
    build_onboarding_email,
    get_onboarding_email_recipients,
    send_once,
)
from borrowd_users.models import BorrowdUser

# A user becomes due once they've been around this long...
WELCOME_EMAIL_DELAY = timedelta(hours=24)
# ...and stops being due after this long, so a user who joined well before
# the email existed (or while sending was down) never gets a stale "welcome".
WELCOME_EMAIL_CUTOFF = timedelta(days=7)


def get_users_due_welcome_email() -> list[BorrowdUser]:
    """Recipients who joined between `WELCOME_EMAIL_CUTOFF` and
    `WELCOME_EMAIL_DELAY` ago and haven't been welcomed.

    `date_joined` stands in for first login: signing up logs the user in.
    """
    now = timezone.now()
    return list(
        get_onboarding_email_recipients()
        .filter(
            date_joined__lte=now - WELCOME_EMAIL_DELAY,
            date_joined__gt=now - WELCOME_EMAIL_CUTOFF,
            profile__welcome_email_sent_at__isnull=True,
        )
        .order_by("date_joined")
    )


def get_first_active_group(user: BorrowdUser) -> BorrowdGroup | None:
    """The group the user has been an active member of the longest, if any."""
    return (
        BorrowdGroup.objects.filter(
            deleted_at__isnull=True,
            membership__user=user,
            membership__status=MembershipStatus.ACTIVE,
        )
        .order_by("membership__joined_at")
        .first()
    )


def build_welcome_email(user: BorrowdUser) -> EmailMultiAlternatives:
    group = get_first_active_group(user)
    if group is not None:
        cta_label = "Add your first three items"
        cta_url = settings.BASE_URL + reverse("item-create")
    else:
        cta_label = "Start a group"
        cta_url = settings.BASE_URL + reverse("borrowd_groups:group-create")

    first_name = user.first_name.strip()
    return build_onboarding_email(
        user,
        subject=(
            f"Welcome to Borrow’d, {first_name}"
            if first_name
            else "Welcome to Borrow’d"
        ),
        template_name="users/emails/welcome",
        context={"group": group, "cta_label": cta_label, "cta_url": cta_url},
    )


def send_due_welcome_emails() -> int:
    """Send the welcome email to every user who is due one. Returns count sent."""
    return send_once(
        get_users_due_welcome_email(),
        sent_at_field="welcome_email_sent_at",
        build_email=build_welcome_email,
    )
