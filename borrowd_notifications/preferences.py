"""Notification categories, and the lookups and settings-page context built from them."""

from typing import Any

from django.conf import settings

from borrowd_users.models import BorrowdUser

from .models import (
    ChannelType,
    NotificationPreference,
    NotificationType,
    default_preference_values,
)

# Rows on the notification settings page, in display order. Each row's
# toggles switch every type in it on or off together; "included" is the
# user-facing summary of those types shown under "What's included", which
# is left out for a row whose description already says what it covers.
# "always_sent" lists, in the same disclosure, the row's mandatory types:
# they stay on in the app and by email whatever the row's switches say.
# Each type entry is (NotificationType, title shown on its inbox card), and
# `icon` is the fallback inbox icon for the row's types. Every
# NotificationType belongs to exactly one row.
NOTIFICATION_CATEGORIES: list[dict[str, Any]] = [
    {
        "name": "Your loans and giveaways",
        "slug": "loans",
        "icon": "arrows-right-left",
        "description": "Updates on things you're borrowing, lending or giving away.",
        "always_sent": [
            "Someone asks to borrow your item",
            "A borrower says they've collected or returned your item",
            "An owner asks you to return their item",
            "Someone offers you a giveaway or asks for one of yours",
        ],
        "included": [
            "Your borrow request was accepted or declined",
            "Collection or return was confirmed",
            "A request was cancelled or a loan ended",
            "An item was disputed",
            "Your giveaway offer or request was accepted, declined or completed",
            "Someone responded to your community request",
        ],
        "types": [
            (NotificationType.ITEM_REQUESTED, "Borrow request received"),
            (NotificationType.ITEM_REQUEST_ACCEPTED, "Request accepted"),
            (NotificationType.ITEM_REQUEST_DENIED, "Request declined"),
            (NotificationType.COLLECTION_ASSERTED, "Borrower says they've collected"),
            (NotificationType.COLLECTION_CONFIRMED, "Collection confirmed"),
            (NotificationType.RETURN_ASSERTED, "Borrower says they've returned"),
            (NotificationType.RETURN_CONFIRMED, "Return confirmed"),
            (
                NotificationType.REQUEST_CANCELLED_BORROWER_LEFT,
                "Request cancelled - borrower left",
            ),
            (
                NotificationType.REQUEST_CANCELLED_OWNER_LEFT,
                "Request cancelled - owner left",
            ),
            (NotificationType.LOAN_ENDED_OWNER_LEFT, "Loan ended - owner left"),
            (NotificationType.ITEM_RETURN_REQUESTED, "Item return requested"),
            (NotificationType.ITEM_DISPUTED, "Item disputed"),
            (NotificationType.GIVEAWAY_OFFER_SENT, "Giveaway offer received"),
            (NotificationType.GIVEAWAY_ACCEPTED, "Giveaway accepted"),
            (NotificationType.GIVEAWAY_DECLINED, "Giveaway declined"),
            (
                NotificationType.GIVEAWAY_REQUEST_RECEIVED,
                "Giveaway request received",
            ),
            (
                NotificationType.GIVEAWAY_REQUEST_APPROVED,
                "Giveaway request approved",
            ),
            (
                NotificationType.GIVEAWAY_REQUEST_DECLINED,
                "Giveaway request declined",
            ),
            (NotificationType.GIVEAWAY_COMPLETED, "Giveaway completed"),
            (
                NotificationType.COMMUNITY_REQUEST_FULFILLED,
                "Your community request was fulfilled",
            ),
        ],
    },
    {
        "name": "Item availability",
        "slug": "availability",
        "icon": "bell-alert",
        "description": (
            "When an item you've asked about becomes available to borrow again."
        ),
        "always_sent": [],
        "included": [
            "An item you asked about is available again",
            "Confirmation that you'll be told when an item is available",
        ],
        "types": [
            (NotificationType.ITEM_NOTIFY_WHEN_AVAILABLE, "Item now available"),
            (NotificationType.ITEM_SUBSCRIPTION, "Item subscription"),
        ],
    },
    {
        "name": "Messages",
        "slug": "messages",
        "icon": "chat-bubble-left-right",
        "description": "New messages in your conversations.",
        "always_sent": [],
        "included": [],
        "types": [
            (NotificationType.NEW_MESSAGE, "New message in a conversation"),
        ],
    },
    {
        "name": "Your groups",
        "slug": "groups",
        "icon": "user-group",
        "description": (
            "New members, who can then see the items you share there, "
            "community requests, and changes to your membership or a group's "
            "moderator."
        ),
        "always_sent": [
            "Someone asks to join a group you moderate",
        ],
        "included": [
            "Someone joined a group you're in",
            "A member posted a community request",
            "A group you're in needs a new moderator",
            "Your request to join a group was approved",
        ],
        "types": [
            (
                NotificationType.GROUP_MEMBER_JOINED,
                "A member joined a group you're part of",
            ),
            (NotificationType.COMMUNITY_REQUEST_POSTED, "New community request posted"),
            (NotificationType.GROUP_NEEDS_MODERATOR, "Group needs moderator"),
            (NotificationType.MEMBERSHIP_PENDING, "New member join request"),
            (NotificationType.MEMBERSHIP_APPROVED, "Membership approved"),
        ],
    },
    {
        "name": "Badges",
        "slug": "badges",
        "icon": "trophy",
        "description": "When you earn a new badge for your profile.",
        "always_sent": [],
        "included": [],
        "types": [
            (NotificationType.BADGE_EARNED, "New badge earned"),
        ],
    },
    {
        "name": "Onboarding",
        "slug": "onboarding",
        "icon": "sparkles",
        "description": (
            "Tips for getting set up, like adding an item or joining a group."
        ),
        "always_sent": [],
        "included": [],
        "types": [
            (NotificationType.ITEM_ADDED_NEEDS_GROUP, "Join a group reminder"),
            (
                NotificationType.GROUP_CREATED_NEEDS_PHOTO,
                "Add a profile photo reminder",
            ),
            (
                NotificationType.PHOTO_ADDED_NEEDS_INVITES,
                "Invite friends reminder",
            ),
            (
                NotificationType.GROUP_JOINED_NEEDS_ITEM,
                "Add an item reminder",
            ),
        ],
    },
]


# Inbox icons for types that keep their own icon instead of their row's.
_NOTIFICATION_TYPE_ICONS: dict[NotificationType, str] = {
    NotificationType.GIVEAWAY_OFFER_SENT: "gift",
    NotificationType.GIVEAWAY_ACCEPTED: "gift",
    NotificationType.GIVEAWAY_DECLINED: "gift",
    NotificationType.GIVEAWAY_REQUEST_RECEIVED: "gift",
    NotificationType.GIVEAWAY_REQUEST_APPROVED: "gift",
    NotificationType.GIVEAWAY_REQUEST_DECLINED: "gift",
    NotificationType.GIVEAWAY_COMPLETED: "gift",
    NotificationType.COMMUNITY_REQUEST_POSTED: "megaphone",
    NotificationType.COMMUNITY_REQUEST_FULFILLED: "megaphone",
}


def _optional_types_for_scope(
    scope: str, channel: ChannelType | None = None
) -> list[NotificationType]:
    """Returns the notification types in a category (by slug) that a user
    can actually toggle for the given channel — excluding mandatory types
    always, and additionally excluding email-excluded types when `channel`
    is EMAIL.
    """
    mandatory = NotificationType.mandatory_types()
    excluded = mandatory | (
        NotificationType.email_excluded_types()
        if channel == ChannelType.EMAIL
        else frozenset()
    )
    for cat in NOTIFICATION_CATEGORIES:
        if cat["slug"] == scope:
            return [ntype for ntype, _ in cat["types"] if ntype not in excluded]
    return []


def _all_types_for_scope(scope: str) -> list[NotificationType]:
    """Returns every notification type in a category (by slug), including
    mandatory ones.

    Used for the push channel: unlike app/email, push has no mandatory-type
    carve-out, so bulk push toggles must cover the full category rather
    than just the optional types.
    """
    for cat in NOTIFICATION_CATEGORIES:
        if cat["slug"] == scope:
            return [ntype for ntype, _ in cat["types"]]
    return []


def _build_preferences_context(user: BorrowdUser) -> dict[str, Any]:
    """Builds the template context for the notification preferences page:
    per-category, per-channel toggle state for every notification type,
    plus a flat `prefs_json` blob the page's JS reads to drive each row's
    switches. A type with no stored preference row shows the values
    NotificationService would create for it on its first send.
    """
    mandatory = NotificationType.mandatory_types()
    email_excluded = NotificationType.email_excluded_types()
    prefs: dict[str, NotificationPreference] = {
        p.notification_type: p for p in NotificationPreference.objects.filter(user=user)
    }

    categories = []

    for cat in NOTIFICATION_CATEGORIES:
        # No toggles for a feature the flag keeps switched off.
        if cat["slug"] == "messages" and not settings.MESSAGING_ENABLED:
            continue

        cat_has_togglable_email = False

        types_ctx = []

        for ntype, label in cat["types"]:
            is_mandatory = ntype in mandatory
            is_email_excluded = ntype in email_excluded
            pref = prefs.get(ntype.value)
            stored = (
                {
                    "in_app_enabled": pref.in_app_enabled,
                    "email_enabled": pref.email_enabled,
                    "push_enabled": pref.push_enabled,
                }
                if pref is not None
                else default_preference_values(ntype)
            )
            app_on = is_mandatory or stored["in_app_enabled"]
            email_on = not is_email_excluded and (
                is_mandatory or stored["email_enabled"]
            )
            push_on = stored["push_enabled"]

            if not is_mandatory and not is_email_excluded:
                cat_has_togglable_email = True

            types_ctx.append(
                {
                    "type_value": ntype.value,
                    "label": label,
                    "is_mandatory": is_mandatory,
                    "is_email_excluded": is_email_excluded,
                    "app_enabled": app_on,
                    "email_enabled": email_on,
                    "push_enabled": push_on,
                }
            )

        categories.append(
            {
                "name": cat["name"],
                "slug": cat["slug"],
                "description": cat["description"],
                "always_sent": cat["always_sent"],
                "included": cat["included"],
                "types": types_ctx,
                "has_togglable_email": cat_has_togglable_email,
            }
        )

    prefs_json: dict[str, Any] = {}
    for cat_ctx in categories:
        for type_ctx in cat_ctx["types"]:
            prefs_json[type_ctx["type_value"]] = {
                "in_app": type_ctx["app_enabled"],
                "email": type_ctx["email_enabled"],
                "push": type_ctx["push_enabled"],
                "is_mandatory": type_ctx["is_mandatory"],
                "is_email_excluded": type_ctx["is_email_excluded"],
                "category": cat_ctx["slug"],
            }

    return {
        "categories": categories,
        "prefs_json": prefs_json,
    }


def _get_notification_category(
    notification_type: NotificationType,
) -> tuple[str | None, str | None]:
    """Finds the NOTIFICATION_CATEGORIES entry a notification type belongs
    to, returning its display title and category dict, or None if the
    type isn't registered in any category.
    """
    for cat in NOTIFICATION_CATEGORIES:
        for ntype, title in cat["types"]:
            if ntype == notification_type:
                try:
                    return (str(title), str(cat["slug"]))
                except ValueError:
                    return (None, None)
    return (None, None)


def _get_category_icon(slug: str | None) -> str | None:
    """Returns the heroicon name (see `templates/notifications/preferences.html`
    and `{% heroicon_outline %}`) for a NOTIFICATION_CATEGORIES slug, or
    None if no category has that slug.
    """

    if not slug:
        return None

    for cat in NOTIFICATION_CATEGORIES:
        if cat["slug"] == slug:
            return str(cat["icon"])
    return None


def _get_notification_icon(
    notification_type: NotificationType | None, slug: str | None
) -> str | None:
    """Returns the inbox icon for a notification: the type's own icon if it
    has one, otherwise its category's.
    """
    if notification_type is not None and notification_type in _NOTIFICATION_TYPE_ICONS:
        return _NOTIFICATION_TYPE_ICONS[notification_type]
    return _get_category_icon(slug)
