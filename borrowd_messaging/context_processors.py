from functools import cache
from typing import Any

from django.conf import settings
from django.http import HttpRequest
from django.utils.functional import SimpleLazyObject
from django.utils.translation import ngettext

from borrowd_users.request import get_authenticated_user

from .read_state import menu_badge_threads_for


def unread_conversation_label(count: int) -> str:
    """The screen-reader text announcing the menu's unread conversation count."""
    return ngettext(
        "%(count)d unread conversation",
        "%(count)d unread conversations",
        count,
    ) % {"count": count}


def messaging_enabled(request: HttpRequest) -> dict[str, Any]:
    """Expose the feature flag and count badge threads only if a template needs it."""
    context: dict[str, Any] = {"messaging_enabled": settings.MESSAGING_ENABLED}
    if settings.MESSAGING_ENABLED and request.user.is_authenticated:
        viewer = get_authenticated_user(request)

        # The count and its label share one query, run only if a template
        # reads either of them.
        @cache
        def unread_count() -> int:
            return menu_badge_threads_for(
                viewer, seen_at=viewer.profile.messages_seen_at
            ).count()

        context["unread_conversation_count"] = SimpleLazyObject(unread_count)
        context["unread_conversation_label"] = SimpleLazyObject(
            lambda: unread_conversation_label(unread_count())
        )
    return context
