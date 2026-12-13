"""Makes sure `Notification.data` is a `jsonb` column on PostgreSQL.

The notifications package declares `data` as a native JSON field. A database
created while the package still used the `jsonfield` library has a `text`
column, and the package's own migration leaves that column as it is when
`jsonfield` isn't installed. JSON key and containment lookups on a `text`
column fail on PostgreSQL, so databases created either way must end up with
the same column type.

The migration does nothing on other databases, or when the column is already
`jsonb`. Blank strings become NULL; any other value that isn't valid JSON
makes the migration fail instead of being dropped.
"""

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def convert_notification_data_to_jsonb(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return

    table = apps.get_model("notifications", "Notification")._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = %s AND column_name = 'data'",
            [table],
        )
        row = cursor.fetchone()
        if row is None or row[0] != "text":
            return

        quoted_table = connection.ops.quote_name(table)
        cursor.execute(
            f'ALTER TABLE {quoted_table} ALTER COLUMN "data" '
            "TYPE jsonb USING NULLIF(btrim(\"data\"), '')::jsonb"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("borrowd_notifications", "0018_normalize_mixed_category_preferences"),
        ("notifications", "0011_replace_jsonfield_with_native"),
    ]

    operations = [
        migrations.RunPython(
            convert_notification_data_to_jsonb, migrations.RunPython.noop
        ),
    ]
