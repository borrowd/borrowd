import datetime
import tempfile
from io import StringIO
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from borrowd_users.models import BorrowdUser

from . import services
from .models import QuerySnapshot
from .services import LATEST_ONLY_QUERIES, QUERIES_DIR, capture_snapshots

COMMAND = "capture_analytics_snapshots"


class LatestOnlyQueriesTests(SimpleTestCase):
    def test_each_one_is_an_existing_query(self) -> None:
        """A renamed file would silently start keeping a daily history."""
        self.assertLessEqual(
            LATEST_ONLY_QUERIES, {path.stem for path in QUERIES_DIR.glob("*.sql")}
        )


class UnsupportedDatabaseTests(TestCase):
    def test_command_needs_postgres(self) -> None:
        with (
            patch.object(connection, "vendor", "sqlite"),
            self.assertRaisesMessage(CommandError, "need PostgreSQL"),
        ):
            call_command(COMMAND)
        self.assertFalse(QuerySnapshot.objects.exists())


@skipUnless(
    connection.vendor == "postgresql", "The analytics queries are Postgres SQL."
)
class CaptureSnapshotsTests(TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.queries_dir = Path(directory.name)
        self.today = timezone.now().date()
        self.yesterday = self.today - datetime.timedelta(days=1)

    def capture(self, **queries: str) -> dict[str, str]:
        """Capture with `queries` (name to SQL) as the only query files."""
        for path in self.queries_dir.glob("*.sql"):
            path.unlink()
        for name, sql in queries.items():
            (self.queries_dir / f"{name}.sql").write_text(sql)
        with patch.object(services, "QUERIES_DIR", self.queries_dir):
            return capture_snapshots()

    def capture_failure(self, **queries: str) -> dict[str, str]:
        with self.assertLogs("borrowd_analytics.services", level="ERROR"):
            return self.capture(**queries)

    def add_member(self) -> BorrowdUser:
        """Someone who signed up before the test's transaction began, since the
        queries only count what existed at their now()."""
        return BorrowdUser.objects.create_user(
            username="member",
            email="m@example.com",
            date_joined=timezone.now() - datetime.timedelta(hours=1),
        )

    def add_snapshot(self, name: str, date: datetime.date) -> QuerySnapshot:
        return QuerySnapshot.objects.create(
            query_name=name,
            date=date,
            columns=["n"],
            rows=[[0]],
            last_run_at=timezone.now(),
            duration_ms=1,
        )

    def test_command_saves_every_query_in_the_docs(self) -> None:
        self.add_member()
        out = StringIO()

        call_command(COMMAND, stdout=out)

        self.assertIn("Saved today's analytics results", out.getvalue())
        snapshots = QuerySnapshot.objects.filter(date=self.today, rows__isnull=False)
        self.assertEqual(
            {snapshot.query_name for snapshot in snapshots},
            {path.stem for path in QUERIES_DIR.glob("*.sql")},
        )
        self.assertFalse(QuerySnapshot.objects.exclude(error="").exists())
        totals = QuerySnapshot.objects.get(query_name="snapshot_totals")
        self.assertEqual(totals.columns, ["metric", "value"])
        self.assertEqual(
            dict(totals.rows or [])["Users"],
            BorrowdUser.objects.filter(exclude_from_metrics=False).count(),
        )

    def test_signup_cohorts_include_the_current_month(self) -> None:
        """An end date fixed in the SQL would quietly drop later signups."""
        member = self.add_member()

        capture_snapshots()

        cohort = member.date_joined.date().replace(day=1).isoformat()
        for name in ("activation", "cohort_retention"):
            with self.subTest(query=name):
                snapshot = QuerySnapshot.objects.get(query_name=name)
                self.assertIn(cohort, [row[0] for row in snapshot.rows or []])

    def test_values_are_saved_as_json_in_column_order(self) -> None:
        self.capture(
            types="SELECT 2.50 AS z, 3.0 AS y, date '2026-12-01' AS x, "
            "array[1, 2] AS w, NULL AS v"
        )

        snapshot = QuerySnapshot.objects.get()
        self.assertEqual(snapshot.columns, ["z", "y", "x", "w", "v"])
        self.assertEqual(snapshot.rows, [[2.5, 3, "2026-12-01", [1, 2], None]])

    def test_empty_result_is_not_a_failure(self) -> None:
        self.assertEqual(self.capture(empty="SELECT 1 AS n WHERE false"), {})
        self.assertEqual(QuerySnapshot.objects.get().rows, [])

    def test_failing_query_is_recorded_and_does_not_stop_the_others(self) -> None:
        errors = self.capture_failure(
            a="SELECT 1 AS n", b="SELECT * FROM missing_table", c="SELECT 3 AS n"
        )

        self.assertEqual(list(errors), ["b"])
        failed = QuerySnapshot.objects.get(query_name="b")
        self.assertIn("missing_table", failed.error)
        self.assertIsNone(failed.rows)
        self.assertEqual(QuerySnapshot.objects.get(query_name="a").rows, [[1]])
        self.assertEqual(QuerySnapshot.objects.get(query_name="c").rows, [[3]])

    def test_queries_cannot_write(self) -> None:
        user = self.add_member()

        errors = self.capture_failure(
            write="UPDATE borrowd_users_borrowduser SET first_name = 'x' RETURNING id"
        )

        self.assertIn("read-only transaction", errors["write"])
        user.refresh_from_db()
        self.assertEqual(user.first_name, "")

    def test_slow_query_is_stopped(self) -> None:
        with patch.object(services, "STATEMENT_TIMEOUT_MS", 50):
            errors = self.capture_failure(slow="SELECT pg_sleep(10)")

        self.assertIn("statement timeout", errors["slow"])

    def test_second_run_on_a_day_replaces_the_first(self) -> None:
        self.capture(totals="SELECT 1 AS n")
        self.capture(totals="SELECT 2 AS n")

        self.assertEqual(QuerySnapshot.objects.get().rows, [[2]])

    def test_failed_rerun_keeps_the_earlier_result(self) -> None:
        self.capture(totals="SELECT 1 AS n")
        self.capture_failure(totals="SELECT 1 / 0")

        snapshot = QuerySnapshot.objects.get()
        self.assertEqual(snapshot.rows, [[1]])
        self.assertIn("division by zero", snapshot.error)

        self.capture(totals="SELECT 3 AS n")
        snapshot.refresh_from_db()
        self.assertEqual((snapshot.rows, snapshot.error), ([[3]], ""))

    def test_history_is_kept_only_for_aggregate_queries(self) -> None:
        for name in ("growth", *LATEST_ONLY_QUERIES):
            self.add_snapshot(name, self.yesterday)

        self.capture(
            growth="SELECT 1 AS n",
            group_health="SELECT 1 AS n",
            stale_requests="SELECT 1 AS n",
        )

        self.assertEqual(QuerySnapshot.objects.filter(query_name="growth").count(), 2)
        for name in LATEST_ONLY_QUERIES:
            with self.subTest(query=name):
                snapshot = QuerySnapshot.objects.get(query_name=name)
                self.assertEqual(snapshot.date, self.today)

    def test_latest_result_survives_a_failure_the_next_day(self) -> None:
        previous = self.add_snapshot("group_health", self.yesterday)

        self.capture_failure(group_health="SELECT 1 / 0")

        self.assertEqual(QuerySnapshot.objects.get(rows__isnull=False), previous)

    def test_command_fails_naming_the_failed_queries(self) -> None:
        (self.queries_dir / "broken.sql").write_text("SELECT 1 / 0")
        with (
            patch.object(services, "QUERIES_DIR", self.queries_dir),
            self.assertLogs("borrowd_analytics.services", level="ERROR"),
            self.assertRaisesMessage(CommandError, "broken: division by zero"),
        ):
            call_command(COMMAND)
