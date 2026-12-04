from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def backfill_badges(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """
    Award badges to users who already qualify for them.

    Uses the live service and models rather than apps.get_model() so the
    award rules live in one place.

    Because the models are live, this breaks on a fresh database once a later
    migration renames or removes a field the award checks filter on (Item.owner,
    Transaction.party2/status/disputed_at, Membership.group/status,
    BorrowdGroup.created_by/deleted_at) or changes UserBadge: the system user
    from borrowd_users 0010 means the checks still run there. When that
    happens, make this migration a no-op; by then it has run everywhere that
    has users to backfill.
    """
    from borrowd_badges.services import backfill_badges as run_backfill

    run_backfill()


class Migration(migrations.Migration):
    dependencies = [
        ("borrowd_badges", "0001_initial"),
        ("borrowd_groups", "0017_borrowdgroup_invite_link_settings"),
        ("borrowd_items", "0028_transaction_cancellation_reason_and_more"),
        ("borrowd_users", "0018_profile_section_seen_at"),
    ]

    operations = [
        migrations.RunPython(backfill_badges, migrations.RunPython.noop),
    ]
