import logging
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import sentry_sdk
from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from .models import QuerySnapshot

logger = logging.getLogger(__name__)

QUERIES_DIR = Path(settings.BASE_DIR) / "docs" / "analytics" / "queries"
STATEMENT_TIMEOUT_MS = 60_000

# Queries whose rows describe individual groups or transactions rather than
# totals. Only their latest successful result is kept, not a daily history.
LATEST_ONLY_QUERIES = frozenset({"group_health", "stale_requests"})


def capture_snapshots() -> dict[str, str]:
    """Run every analytics query and save today's results.

    A failing query is recorded and doesn't stop the others. Returns the
    error of each query that failed, keyed by query name.
    """
    errors: dict[str, str] = {}
    for path in sorted(QUERIES_DIR.glob("*.sql")):
        snapshot = _capture_snapshot(path)
        if snapshot.error:
            errors[snapshot.query_name] = snapshot.error
    return errors


def _capture_snapshot(path: Path) -> QuerySnapshot:
    query_name = path.stem
    started_at = timezone.now()
    started = time.monotonic()
    result: dict[str, Any]
    try:
        columns, rows = _run_read_only(path.read_text())
        result = {"columns": columns, "rows": rows, "error": ""}
    except Exception as exc:
        sentry_sdk.capture_exception(exc)
        logger.error("Analytics query %s failed: %s", query_name, exc)
        # Leaves out columns and rows, so a result from earlier today survives.
        result = {"error": str(exc) or type(exc).__name__}

    with transaction.atomic():
        snapshot, _ = QuerySnapshot.objects.update_or_create(
            query_name=query_name,
            date=started_at.date(),
            defaults={
                "last_run_at": started_at,
                "duration_ms": round((time.monotonic() - started) * 1000),
                **result,
            },
        )
        if query_name in LATEST_ONLY_QUERIES and not snapshot.error:
            QuerySnapshot.objects.filter(
                query_name=query_name, date__lt=snapshot.date, rows__isnull=False
            ).delete()
    return snapshot


def _run_read_only(sql: str) -> tuple[list[str], list[list[Any]]]:
    """Run one query that can't write and is stopped at the timeout."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
        cursor.execute(sql)
        columns = [column[0] for column in cursor.description or ()]
        rows = [[_to_json_value(value) for value in row] for row in cursor.fetchall()]
        # There is nothing to commit. Rolling back also undoes both settings
        # when this runs inside another transaction.
        transaction.set_rollback(True)
    return columns, rows


def _to_json_value(value: Any) -> Any:
    """Numbers stay numbers; DjangoJSONEncoder would save a Decimal as text."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value
