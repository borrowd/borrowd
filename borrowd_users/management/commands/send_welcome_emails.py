from typing import Any

from django.core.management.base import BaseCommand

from borrowd_users.welcome_email import send_due_welcome_emails


class Command(BaseCommand):
    help = "Send the one-time welcome email to users who joined a day ago"

    def handle(self, *args: Any, **options: Any) -> None:
        sent = send_due_welcome_emails()
        self.stdout.write(self.style.SUCCESS(f"Sent {sent} welcome emails"))
