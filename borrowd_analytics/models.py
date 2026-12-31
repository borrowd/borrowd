from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import (
    CharField,
    DateField,
    DateTimeField,
    JSONField,
    Model,
    PositiveIntegerField,
    TextField,
    UniqueConstraint,
)


class QuerySnapshot(Model):
    """
    One analytics query's result for one day.

    When a query fails, `error` is set and any result saved earlier that day
    is kept, so `rows` can be present alongside an error.
    """

    query_name = CharField(
        max_length=100,
        help_text="File name in docs/analytics/queries/, without .sql",
    )
    date = DateField(help_text="Day the query ran, in UTC")
    # Kept beside `rows` because JSON objects don't preserve column order.
    columns = JSONField(
        null=True, blank=True, help_text="Column names, in the query's order"
    )
    rows = JSONField(
        null=True,
        blank=True,
        encoder=DjangoJSONEncoder,
        help_text=(
            "The day's latest successful result: a list of rows, each a list of "
            "values in the order of `columns`. Null if no run succeeded that day."
        ),
    )
    last_run_at = DateTimeField(help_text="When the latest attempt started")
    duration_ms = PositiveIntegerField(help_text="How long the latest attempt took")
    error = TextField(
        blank=True,
        help_text="Why the latest attempt failed. Blank if it succeeded.",
    )

    def __str__(self) -> str:
        return f"{self.query_name} on {self.date}"

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["query_name", "date"], name="unique_query_snapshot_per_day"
            ),
        ]
