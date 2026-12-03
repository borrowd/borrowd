from typing import Any

from django.core.management.base import BaseCommand

from borrowd_users.no_group_email import send_due_no_group_emails


class Command(BaseCommand):
    help = "Send the one-time start-a-group email to users a week in without a group"

    def handle(self, *args: Any, **options: Any) -> None:
        sent = send_due_no_group_emails()
        self.stdout.write(self.style.SUCCESS(f"Sent {sent} no-group emails"))
