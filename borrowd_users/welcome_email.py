"""The one-time welcome email sent to each user a day after they join."""

import logging
from datetime import timedelta

import sentry_sdk
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone, translation

from borrowd_groups.models import BorrowdGroup, MembershipStatus
from borrowd_users.models import BorrowdUser, Profile
from borrowd_users.system import SYSTEM_USER_USERNAME

logger = logging.getLogger(__name__)

# A user becomes due once they've been around this long...
WELCOME_EMAIL_DELAY = timedelta(hours=24)
# ...and stops being due after this long, so a user who joined well before
# the email existed (or while sending was down) never gets a stale "welcome".
WELCOME_EMAIL_CUTOFF = timedelta(days=7)


def get_users_due_welcome_email() -> list[BorrowdUser]:
    """Active users who joined between `WELCOME_EMAIL_CUTOFF` and
    `WELCOME_EMAIL_DELAY` ago, have logged in, and haven't been welcomed.

    `date_joined` stands in for first login: signing up logs the user in.
    """
    now = timezone.now()
    return list(
        BorrowdUser.objects.filter(
            is_active=True,
            last_login__isnull=False,
            date_joined__lte=now - WELCOME_EMAIL_DELAY,
            date_joined__gt=now - WELCOME_EMAIL_CUTOFF,
            profile__welcome_email_sent_at__isnull=True,
        )
        .exclude(username=SYSTEM_USER_USERNAME)
        .exclude(email="")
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

    context = {
        "first_name": user.first_name.strip(),
        "group": group,
        "cta_label": cta_label,
        "cta_url": cta_url,
        "logo_url": settings.BASE_URL + static("email/logo.png"),
    }
    subject = (
        f"Welcome to Borrow’d, {context['first_name']}"
        if context["first_name"]
        else "Welcome to Borrow’d"
    )
    email = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string("users/emails/welcome.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
        reply_to=[settings.WELCOME_EMAIL_REPLY_TO],
    )
    email.attach_alternative(
        render_to_string("users/emails/welcome.html", context), "text/html"
    )
    return email


def send_due_welcome_emails() -> int:
    """Send the welcome email to every user who is due one. Returns count sent.

    Each user is claimed (their `welcome_email_sent_at` set) before sending, so
    overlapping runs can't double-send. A failed send stays claimed and isn't
    retried; transient SMTP errors are already retried by the email backend.
    """
    sent = 0
    for user in get_users_due_welcome_email():
        claimed = Profile.objects.filter(
            user=user, welcome_email_sent_at__isnull=True
        ).update(welcome_email_sent_at=timezone.now())
        if not claimed:
            continue
        try:
            with translation.override(settings.LANGUAGE_CODE):
                build_welcome_email(user).send(fail_silently=False)
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            logger.error("Failed to send welcome email to user %s: %s", user.pk, exc)
            continue
        sent += 1
        logger.info("Sent welcome email to user %s", user.pk)
    return sent
