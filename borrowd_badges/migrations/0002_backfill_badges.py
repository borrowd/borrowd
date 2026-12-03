from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def backfill_badges(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """
    Award badges to users who already qualify for them.

    Uses the live service and models rather than apps.get_model() so the
    award rules live in one place. On a fresh database there are no users
    or groups, so this is a no-op there.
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
