"""Turns on the off preferences in any row and channel of the notification
settings page where some of the row's events are on and some are off.

The page shows one switch per row and channel, on if any event it controls
is on. Preferences set per event can leave a row mixed, so the switch would
show on while some of its events are off. Filling in the off events makes
the stored data match the switch. Rows whose events are all off stay off.

The row layout and type lists are copied here so later changes to the page
don't change what this migration does.
"""

from collections import defaultdict
from typing import Any

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

_ROWS: list[list[str]] = [
    [
        "ITEM_REQUESTED",
        "ITEM_REQUEST_ACCEPTED",
        "ITEM_REQUEST_DENIED",
        "COLLECTION_ASSERTED",
        "COLLECTION_CONFIRMED",
        "RETURN_ASSERTED",
        "RETURN_CONFIRMED",
        "REQUEST_CANCELLED_BORROWER_LEFT",
        "REQUEST_CANCELLED_OWNER_LEFT",
        "LOAN_ENDED_OWNER_LEFT",
        "ITEM_RETURN_REQUESTED",
        "ITEM_DISPUTED",
        "GIVEAWAY_OFFER_SENT",
        "GIVEAWAY_ACCEPTED",
        "GIVEAWAY_DECLINED",
        "GIVEAWAY_REQUEST_RECEIVED",
        "GIVEAWAY_REQUEST_APPROVED",
        "GIVEAWAY_REQUEST_DECLINED",
        "GIVEAWAY_COMPLETED",
        "COMMUNITY_REQUEST_FULFILLED",
    ],
    ["ITEM_NOTIFY_WHEN_AVAILABLE", "ITEM_SUBSCRIPTION"],
    ["NEW_MESSAGE"],
    [
        "GROUP_MEMBER_JOINED",
        "COMMUNITY_REQUEST_POSTED",
        "GROUP_NEEDS_MODERATOR",
        "MEMBERSHIP_PENDING",
        "MEMBERSHIP_APPROVED",
    ],
    [
        "ITEM_ADDED_NEEDS_GROUP",
        "GROUP_CREATED_NEEDS_PHOTO",
        "PHOTO_ADDED_NEEDS_INVITES",
        "GROUP_JOINED_NEEDS_ITEM",
    ],
]

_MANDATORY_TYPES = frozenset(
    {
        "ITEM_REQUESTED",
        "COLLECTION_ASSERTED",
        "RETURN_ASSERTED",
        "MEMBERSHIP_PENDING",
        "ITEM_RETURN_REQUESTED",
        "GIVEAWAY_OFFER_SENT",
        "GIVEAWAY_REQUEST_RECEIVED",
    }
)

_EMAIL_EXCLUDED_TYPES = frozenset(
    {
        "ITEM_ADDED_NEEDS_GROUP",
        "GROUP_CREATED_NEEDS_PHOTO",
        "PHOTO_ADDED_NEEDS_INVITES",
        "GROUP_JOINED_NEEDS_ITEM",
    }
)

_FIELDS = ("in_app_enabled", "email_enabled", "push_enabled")


def _defaults(notification_type: str) -> dict[str, bool]:
    return {
        "in_app_enabled": True,
        "email_enabled": notification_type not in _EMAIL_EXCLUDED_TYPES,
        "push_enabled": False,
    }


def _switch_types(row: list[str], field: str) -> list[str]:
    """The types a row's switch for `field` controls: every type for push,
    and the non-mandatory ones for in-app and email, minus the
    email-excluded ones for email."""
    if field == "push_enabled":
        return row
    return [
        ntype
        for ntype in row
        if ntype not in _MANDATORY_TYPES
        and not (field == "email_enabled" and ntype in _EMAIL_EXCLUDED_TYPES)
    ]


def normalize_mixed_category_preferences(
    apps: StateApps, _schema_editor: BaseDatabaseSchemaEditor
) -> None:
    NotificationPreference = apps.get_model(
        "borrowd_notifications", "NotificationPreference"
    )

    stored_by_user: dict[int, dict[str, Any]] = defaultdict(dict)
    for pref in NotificationPreference.objects.all():
        stored_by_user[pref.user_id][pref.notification_type] = pref

    to_update: dict[int, Any] = {}
    to_create: dict[tuple[int, str], dict[str, bool]] = {}

    for user_id, stored in stored_by_user.items():
        for row in _ROWS:
            for field in _FIELDS:
                types = _switch_types(row, field)
                values = {
                    ntype: (
                        getattr(stored[ntype], field)
                        if ntype in stored
                        else _defaults(ntype)[field]
                    )
                    for ntype in types
                }
                if not any(values.values()) or all(values.values()):
                    continue
                for ntype, enabled in values.items():
                    if enabled:
                        continue
                    if ntype in stored:
                        pref = stored[ntype]
                        setattr(pref, field, True)
                        to_update[pref.pk] = pref
                    else:
                        key = (user_id, ntype)
                        to_create.setdefault(key, _defaults(ntype))[field] = True

    NotificationPreference.objects.bulk_update(
        list(to_update.values()), _FIELDS, batch_size=500
    )
    NotificationPreference.objects.bulk_create(
        [
            NotificationPreference(user_id=user_id, notification_type=ntype, **values)
            for (user_id, ntype), values in to_create.items()
        ],
        batch_size=500,
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [
        (
            "borrowd_notifications",
            "0017_seed_group_joined_needs_item_preferences",
        ),
    ]

    operations = [
        migrations.RunPython(
            normalize_mixed_category_preferences, migrations.RunPython.noop
        ),
    ]
