from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from borrowd_groups.models import BorrowdGroup, Membership, MembershipStatus
from borrowd_users.models import BorrowdUser, Profile
from borrowd_users.welcome_email import send_due_welcome_emails


@override_settings(
    BASE_URL="https://app.example.org",
    DEFAULT_FROM_EMAIL="noreply@example.org",
    ONBOARDING_EMAIL_REPLY_TO="hello@example.org",
)
class WelcomeEmailTests(TestCase):
    def _create_user(
        self,
        username: str,
        *,
        joined_ago: timedelta = timedelta(hours=25),
        first_name: str = "Ada",
        logged_in: bool = True,
    ) -> BorrowdUser:
        user = BorrowdUser.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="password",
            first_name=first_name,
        )
        joined_at = timezone.now() - joined_ago
        BorrowdUser.objects.filter(pk=user.pk).update(
            date_joined=joined_at, last_login=joined_at if logged_in else None
        )
        user.refresh_from_db()
        return user

    def _create_group(self, name: str, creator: BorrowdUser) -> BorrowdGroup:
        return BorrowdGroup.objects.create_group(
            name=name, created_by=creator, updated_by=creator
        )

    def test_sends_to_user_who_joined_over_a_day_ago(self) -> None:
        user = self._create_user("ada")

        self.assertEqual(send_due_welcome_emails(), 1)

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["ada@example.com"])
        self.assertEqual(email.from_email, "noreply@example.org")
        self.assertEqual(email.reply_to, ["hello@example.org"])
        self.assertEqual(email.subject, "Welcome to Borrow’d, Ada")
        self.assertIn("Hi Ada,", email.body)
        user.profile.refresh_from_db()
        self.assertIsNotNone(user.profile.welcome_email_sent_at)

    def test_sends_only_once(self) -> None:
        self._create_user("ada")

        send_due_welcome_emails()
        self.assertEqual(send_due_welcome_emails(), 0)

        self.assertEqual(len(mail.outbox), 1)

    def test_skips_users_outside_the_window(self) -> None:
        self._create_user("too_new", joined_ago=timedelta(hours=23))
        self._create_user("too_old", joined_ago=timedelta(days=8))

        self.assertEqual(send_due_welcome_emails(), 0)
        self.assertEqual(mail.outbox, [])

    def test_skips_inactive_and_never_logged_in_users(self) -> None:
        inactive = self._create_user("inactive")
        BorrowdUser.objects.filter(pk=inactive.pk).update(is_active=False)
        self._create_user("never_logged_in", logged_in=False)

        self.assertEqual(send_due_welcome_emails(), 0)
        self.assertEqual(mail.outbox, [])

    def test_user_in_a_group_is_asked_to_add_items(self) -> None:
        user = self._create_user("ada")
        self._create_group("Maple Street", creator=user)

        send_due_welcome_emails()

        email = mail.outbox[0]
        self.assertIn("You’re already in Maple Street", email.body)
        self.assertIn("Add your first three items:", email.body)
        self.assertIn("https://app.example.org/items/create/", email.body)
        self.assertNotIn("Not in a group yet?", email.body)

    def test_user_without_a_group_is_asked_to_start_one(self) -> None:
        self._create_user("ada")

        send_due_welcome_emails()

        email = mail.outbox[0]
        self.assertIn("Not in a group yet?", email.body)
        self.assertIn("Start a group:", email.body)
        self.assertIn("https://app.example.org/groups/create/", email.body)

    def test_pending_membership_does_not_count_as_in_a_group(self) -> None:
        creator = self._create_user("creator", joined_ago=timedelta(days=30))
        user = self._create_user("ada")
        group = self._create_group("Maple Street", creator=creator)
        Membership.objects.create(
            user=user, group=group, status=MembershipStatus.PENDING
        )

        send_due_welcome_emails()

        self.assertIn("Not in a group yet?", mail.outbox[0].body)

    def test_names_the_group_joined_first(self) -> None:
        user = self._create_user("ada")
        first = self._create_group("First Group", creator=user)
        second = self._create_group("Second Group", creator=user)
        now = timezone.now()
        Membership.objects.filter(user=user, group=second).update(joined_at=now)
        Membership.objects.filter(user=user, group=first).update(
            joined_at=now - timedelta(hours=1)
        )

        send_due_welcome_emails()

        self.assertIn("You’re already in First Group", mail.outbox[0].body)

    def test_html_part_escapes_group_name_and_has_preheader(self) -> None:
        user = self._create_user("ada")
        self._create_group("<b>Tools</b>", creator=user)

        send_due_welcome_emails()

        email = mail.outbox[0]
        assert isinstance(email, EmailMultiAlternatives)
        html, mimetype = email.alternatives[0]
        assert isinstance(html, str)
        self.assertEqual(mimetype, "text/html")
        self.assertIn("&lt;b&gt;Tools&lt;/b&gt;", html)
        self.assertIn("Three small steps to your first borrow.", html)
        self.assertIn('src="https://app.example.org/static/email/logo.png"', html)

    def test_blank_first_name_falls_back(self) -> None:
        self._create_user("ada", first_name="")

        send_due_welcome_emails()

        email = mail.outbox[0]
        self.assertEqual(email.subject, "Welcome to Borrow’d")
        self.assertIn("Hi there,", email.body)

    def test_failed_send_is_not_retried(self) -> None:
        user = self._create_user("ada")

        with patch(
            "django.core.mail.EmailMultiAlternatives.send",
            side_effect=OSError("SMTP down"),
        ):
            self.assertEqual(send_due_welcome_emails(), 0)

        self.assertIsNotNone(
            Profile.objects.get(user=user).welcome_email_sent_at,
        )
        self.assertEqual(send_due_welcome_emails(), 0)

    def test_management_command_sends(self) -> None:
        self._create_user("ada")

        call_command("send_welcome_emails", stdout=StringIO())

        self.assertEqual(len(mail.outbox), 1)
