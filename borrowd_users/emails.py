"""Shared pieces of the one-time onboarding emails signed by the founder."""

import logging
from collections.abc import Callable, Iterable
from typing import Any

import sentry_sdk
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db.models import QuerySet
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.utils import timezone, translation

from borrowd_users.models import BorrowdUser, Profile
from borrowd_users.system import SYSTEM_USER_USERNAME

logger = logging.getLogger(__name__)


def get_onboarding_email_recipients() -> QuerySet[BorrowdUser]:
    """Real, active users with an email address who have logged in."""
    return (
        BorrowdUser.objects.filter(is_active=True, last_login__isnull=False)
        .exclude(username=SYSTEM_USER_USERNAME)
        .exclude(email="")
    )


def build_onboarding_email(
    user: BorrowdUser, *, subject: str, template_name: str, context: dict[str, Any]
) -> EmailMultiAlternatives:
    """Render `<template_name>.txt` and `.html` into an email to `user`.

    Templates get `first_name` (blank if unset) and `logo_url` on top of
    `context`. Replies go to the onboarding Reply-To address.
    """
    full_context = {
        "first_name": user.first_name.strip(),
        "logo_url": settings.BASE_URL + static("email/logo.png"),
        **context,
    }
    email = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string(f"{template_name}.txt", full_context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
        reply_to=[settings.ONBOARDING_EMAIL_REPLY_TO],
    )
    email.attach_alternative(
        render_to_string(f"{template_name}.html", full_context), "text/html"
    )
    return email


def send_once(
    users: Iterable[BorrowdUser],
    *,
    sent_at_field: str,
    build_email: Callable[[BorrowdUser], EmailMultiAlternatives],
) -> int:
    """Send `build_email(user)` to each user whose `Profile.<sent_at_field>` is
    still NULL, and return how many were sent.

    Each user is claimed (the field set) before sending, so overlapping runs
    can't double-send. A failed send stays claimed and isn't retried;
    transient SMTP errors are already retried by the email backend.
    """
    sent = 0
    for user in users:
        claimed = Profile.objects.filter(
            user=user, **{f"{sent_at_field}__isnull": True}
        ).update(**{sent_at_field: timezone.now()})
        if not claimed:
            continue
        try:
            with translation.override(settings.LANGUAGE_CODE):
                build_email(user).send(fail_silently=False)
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            logger.error(
                "Failed to send email (%s) to user %s: %s", sent_at_field, user.pk, exc
            )
            continue
        sent += 1
        logger.info("Sent email (%s) to user %s", sent_at_field, user.pk)
    return sent
