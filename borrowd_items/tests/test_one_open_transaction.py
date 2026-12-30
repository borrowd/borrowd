"""An item has at most one open transaction."""

from importlib import import_module
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.apps import apps
from django.db import IntegrityError, connection
from django.db.transaction import atomic
from django.test import TestCase

from borrowd_items.exceptions import ItemAlreadyRequested
from borrowd_items.models import (
    OPEN_TRANSACTION_STATUSES,
    TERMINAL_TRANSACTION_STATUSES,
    Item,
    ItemAction,
    ItemStatus,
    ListingType,
    PrecomputedItemState,
    Transaction,
    TransactionStatus,
)
from borrowd_users.models import BorrowdUser

migration = import_module("borrowd_items.migrations.0029_unique_open_transaction")


class OneOpenTransactionTestCase(TestCase):
    owner: BorrowdUser
    borrower: BorrowdUser

    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner, cls.borrower = (
            BorrowdUser.objects.create_user(
                username=name, email=f"{name}@example.com", password="password"
            )
            for name in ("one_open_owner", "one_open_borrower")
        )

    def setUp(self) -> None:
        self.item = Item.objects.create(
            name="Drill",
            description="A drill",
            owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )

    def make_transaction(self, status: TransactionStatus) -> Transaction:
        return Transaction.objects.create(
            item=self.item,
            party1=self.owner,
            party2=self.borrower,
            status=status,
            created_by=self.borrower,
            updated_by=self.borrower,
        )


class OneOpenTransactionPerItemTests(OneOpenTransactionTestCase):
    def test_a_second_open_transaction_is_rejected(self) -> None:
        self.make_transaction(TransactionStatus.COLLECTED)
        for status in OPEN_TRANSACTION_STATUSES:
            with self.subTest(status=status):
                with self.assertRaises(IntegrityError), atomic():
                    self.make_transaction(status)

    def test_finished_transactions_do_not_count(self) -> None:
        for status in TERMINAL_TRANSACTION_STATUSES:
            self.make_transaction(status)
        self.make_transaction(TransactionStatus.REQUESTED)

        self.assertEqual(
            Transaction.objects.filter(item=self.item).count(),
            len(TERMINAL_TRANSACTION_STATUSES) + 1,
        )

    def test_a_request_that_loses_to_the_constraint_is_told_so(self) -> None:
        # Another request is already open, but this caller read the item
        # before it landed.
        self.make_transaction(TransactionStatus.REQUESTED)
        late = BorrowdUser.objects.create_user(username="one_open_late")
        empty = PrecomputedItemState.from_transaction(None)

        with mock.patch.object(Item, "precompute_state_for", return_value=empty):
            with self.assertRaises(ItemAlreadyRequested):
                self.item.process_action(late, ItemAction.REQUEST_ITEM)
        self.assertEqual(Transaction.objects.filter(item=self.item).count(), 1)

    def test_a_history_failure_is_not_reported_as_a_competing_request(self) -> None:
        for listing_type, action in (
            (ListingType.LEND, ItemAction.REQUEST_ITEM),
            (ListingType.GIVEAWAY, ItemAction.REQUEST_GIVEAWAY),
        ):
            with self.subTest(listing_type=listing_type):
                self.item.listing_type = listing_type
                self.item.save(update_fields=("listing_type",))
                with mock.patch.object(
                    Transaction,
                    "_record_status_change",
                    side_effect=IntegrityError("history failed"),
                ):
                    with self.assertRaisesMessage(IntegrityError, "history failed"):
                        self.item.process_action(self.borrower, action)
                self.assertFalse(Transaction.objects.filter(item=self.item).exists())
                self.item.refresh_from_db()
                self.assertEqual(self.item.status, ItemStatus.AVAILABLE)


@skipUnless(
    connection.vendor == "postgresql",
    "Drops the constraint inside the test transaction, which needs Postgres DDL.",
)
class MigrationPreCheckTests(OneOpenTransactionTestCase):
    def run_check(self) -> None:
        migration.check_for_multiple_open_transactions(
            apps, SimpleNamespace(connection=connection)
        )

    def test_names_the_items_to_fix(self) -> None:
        (constraint,) = Transaction._meta.constraints
        with connection.schema_editor() as editor:
            editor.remove_constraint(Transaction, constraint)
        accepted = self.make_transaction(TransactionStatus.ACCEPTED)
        requested = self.make_transaction(TransactionStatus.REQUESTED)

        with self.assertRaises(RuntimeError) as raised:
            self.run_check()
        message = str(raised.exception)
        self.assertIn(f"item {self.item.pk}", message)
        self.assertIn(f"{accepted.pk} (status {TransactionStatus.ACCEPTED})", message)
        self.assertIn(f"{requested.pk} (status {TransactionStatus.REQUESTED})", message)

    def test_passes_on_clean_data(self) -> None:
        self.make_transaction(TransactionStatus.RETURNED)
        self.make_transaction(TransactionStatus.REQUESTED)
        self.run_check()
