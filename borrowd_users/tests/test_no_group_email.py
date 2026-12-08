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
from borrowd_users.no_group_email import send_due_no_group_emails


@override_settings(
    BASE_URL="https://app.example.org",
    DEFAULT_FROM_EMAIL="noreply@example.org",
    ONBOARDING_EMAIL_REPLY_TO="hello@example.org",
)
class NoGroupEmailTests(TestCase):
    def _create_user(
        self,
        username: str,
        *,
        joined_ago: timedelta = timedelta(days=8),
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

    def _create_group(self, creator: BorrowdUser) -> BorrowdGroup:
        return BorrowdGroup.objects.create_group(
            name="Maple Street", created_by=creator, updated_by=creator
        )

    def test_sends_to_user_a_week_in_without_a_group(self) -> None:
        user = self._create_user("ada")

        self.assertEqual(send_due_no_group_emails(), 1)

        email = mail.outbox[0]
        self.assertEqual(email.to, ["ada@example.com"])
        self.assertEqual(email.from_email, "noreply@example.org")
        self.assertEqual(email.reply_to, ["hello@example.org"])
        self.assertEqual(email.subject, "Who would you lend a ladder to?")
        self.assertIn("Hi Ada,", email.body)
        self.assertIn("https://app.example.org/groups/create/", email.body)
        user.profile.refresh_from_db()
        self.assertIsNotNone(user.profile.no_group_email_sent_at)

    def test_reaches_users_who_joined_long_ago(self) -> None:
        self._create_user("old_timer", joined_ago=timedelta(days=400))

        self.assertEqual(send_due_no_group_emails(), 1)

    def test_skips_users_who_joined_less_than_a_week_ago(self) -> None:
        self._create_user("new", joined_ago=timedelta(days=6))

        self.assertEqual(send_due_no_group_emails(), 0)
        self.assertEqual(mail.outbox, [])

    def test_sends_only_once(self) -> None:
        self._create_user("ada")

        send_due_no_group_emails()
        self.assertEqual(send_due_no_group_emails(), 0)

        self.assertEqual(len(mail.outbox), 1)

    def test_waits_six_days_after_the_welcome_email(self) -> None:
        user = self._create_user("ada")
        Profile.objects.filter(user=user).update(
            welcome_email_sent_at=timezone.now() - timedelta(days=5)
        )

        self.assertEqual(send_due_no_group_emails(), 0)

        Profile.objects.filter(user=user).update(
            welcome_email_sent_at=timezone.now() - timedelta(days=6, minutes=1)
        )
        self.assertEqual(send_due_no_group_emails(), 1)

    def test_skips_active_group_members(self) -> None:
        user = self._create_user("ada")
        self._create_group(creator=user)

        self.assertEqual(send_due_no_group_emails(), 0)

    def test_skips_users_waiting_for_approval(self) -> None:
        creator = self._create_user("creator")
        user = self._create_user("ada")
        group = self._create_group(creator=creator)
        Membership.objects.create(
            user=user, group=group, status=MembershipStatus.PENDING
        )

        self.assertEqual(send_due_no_group_emails(), 0)

    def test_sends_to_users_whose_only_group_is_deleted_or_left(self) -> None:
        deleted_group_member = self._create_user("deleted_group_member")
        group = self._create_group(creator=deleted_group_member)
        BorrowdGroup.objects.filter(pk=group.pk).update(deleted_at=timezone.now())

        left_member = self._create_user("left_member")
        other_group = self._create_group(creator=left_member)
        Membership.objects.filter(user=left_member, group=other_group).update(
            status=MembershipStatus.ENDED
        )

        self.assertEqual(send_due_no_group_emails(), 2)

    def test_skips_inactive_and_never_logged_in_users(self) -> None:
        inactive = self._create_user("inactive")
        BorrowdUser.objects.filter(pk=inactive.pk).update(is_active=False)
        self._create_user("never_logged_in", logged_in=False)

        self.assertEqual(send_due_no_group_emails(), 0)

    @patch("borrowd_users.no_group_email.NO_GROUP_EMAIL_BATCH_SIZE", 2)
    def test_caps_each_run_at_the_batch_size(self) -> None:
        for i in range(3):
            self._create_user(f"user{i}")

        self.assertEqual(send_due_no_group_emails(), 2)
        self.assertEqual(send_due_no_group_emails(), 1)

    def test_html_part_has_logo_preheader_and_button(self) -> None:
        self._create_user("ada")

        send_due_no_group_emails()

        email = mail.outbox[0]
        assert isinstance(email, EmailMultiAlternatives)
        html, mimetype = email.alternatives[0]
        assert isinstance(html, str)
        self.assertEqual(mimetype, "text/html")
        self.assertIn('src="https://app.example.org/static/email/logo.png"', html)
        self.assertIn("Start small. Here’s how.", html)
        self.assertIn('href="https://app.example.org/groups/create/"', html)

    def test_blank_first_name_falls_back(self) -> None:
        self._create_user("ada", first_name="")

        send_due_no_group_emails()

        self.assertIn("Hi there,", mail.outbox[0].body)

    def test_failed_send_is_not_retried(self) -> None:
        user = self._create_user("ada")

        with patch(
            "django.core.mail.EmailMultiAlternatives.send",
            side_effect=OSError("SMTP down"),
        ):
            self.assertEqual(send_due_no_group_emails(), 0)

        self.assertIsNotNone(Profile.objects.get(user=user).no_group_email_sent_at)
        self.assertEqual(send_due_no_group_emails(), 0)

    def test_management_command_sends(self) -> None:
        self._create_user("ada")

        call_command("send_no_group_emails", stdout=StringIO())

        self.assertEqual(len(mail.outbox), 1)
