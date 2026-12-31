from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from borrowd_analytics.services import capture_snapshots


class Command(BaseCommand):
    help = (
        "Run every query in docs/analytics/queries/ and save today's results. "
        "Safe to rerun: a second run on the same day replaces the first."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        if connection.vendor != "postgresql":
            raise CommandError("The analytics queries need PostgreSQL.")

        errors = capture_snapshots()
        if errors:
            details = "\n".join(f"{name}: {error}" for name, error in errors.items())
            raise CommandError(f"{len(errors)} analytics queries failed:\n{details}")
        self.stdout.write(self.style.SUCCESS("Saved today's analytics results"))
