"""
Tests for the item card action row: at most two buttons, with any further
actions in an overflow menu.
"""

from types import SimpleNamespace

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from borrowd_items.models import ItemAction, ItemActionContext

TEMPLATE = "components/items/action_buttons_with_status.html"


def render_card_actions(action_context: ItemActionContext) -> str:
    return render_to_string(
        TEMPLATE,
        {
            "item": SimpleNamespace(pk=1),
            "action_context": action_context,
            "variant": "card",
            "modal_suffix": "-1",
        },
    )


class ActionContextSplitTests(SimpleTestCase):
    def test_unsupported_third_action_stays_a_button(self) -> None:
        context = ItemActionContext(
            actions=(
                ItemAction.CONFIRM_RETURNED,
                ItemAction.REQUEST_RETURN,
                ItemAction.RAISE_DISPUTE,
            ),
            status_text="",
        )
        self.assertEqual(
            context.card_button_actions,
            (
                ItemAction.CONFIRM_RETURNED,
                ItemAction.REQUEST_RETURN,
                ItemAction.RAISE_DISPUTE,
            ),
        )
        self.assertEqual(context.card_overflow_actions, ())

    def test_lent_item_lender_overflows_give_away(self) -> None:
        context = ItemActionContext(
            actions=(
                ItemAction.CONFIRM_RETURNED,
                ItemAction.REQUEST_RETURN,
                ItemAction.OFFER_GIVEAWAY,
            ),
            status_text="",
        )
        self.assertEqual(
            context.card_button_actions,
            (ItemAction.CONFIRM_RETURNED, ItemAction.REQUEST_RETURN),
        )
        self.assertEqual(context.card_overflow_actions, (ItemAction.OFFER_GIVEAWAY,))

    def test_two_actions_have_no_overflow(self) -> None:
        context = ItemActionContext(
            actions=(ItemAction.ACCEPT_REQUEST, ItemAction.REJECT_REQUEST),
            status_text="",
        )
        self.assertEqual(len(context.card_button_actions), 2)
        self.assertEqual(context.card_overflow_actions, ())

    def test_waiting_text_takes_a_button_slot(self) -> None:
        context = ItemActionContext(
            actions=(ItemAction.CONFIRM_RETURNED, ItemAction.OFFER_GIVEAWAY),
            status_text="",
            waiting_text="Waiting",
        )
        self.assertEqual(context.card_button_actions, (ItemAction.CONFIRM_RETURNED,))
        self.assertEqual(context.card_overflow_actions, (ItemAction.OFFER_GIVEAWAY,))

    def test_modal_owned_action_takes_no_slot(self) -> None:
        context = ItemActionContext(
            actions=(
                ItemAction.RESOLVE_DISPUTE_NOT_RETURNED,
                ItemAction.RESOLVE_DISPUTE_RETURNED,
            ),
            status_text="",
        )
        self.assertEqual(
            context.card_button_actions, (ItemAction.RESOLVE_DISPUTE_RETURNED,)
        )
        self.assertEqual(context.card_overflow_actions, ())


class CardActionRowRenderTests(SimpleTestCase):
    def test_overflow_menu_holds_give_away(self) -> None:
        html = render_card_actions(
            ItemActionContext(
                actions=(
                    ItemAction.CONFIRM_RETURNED,
                    ItemAction.REQUEST_RETURN,
                    ItemAction.OFFER_GIVEAWAY,
                ),
                status_text="",
            )
        )
        self.assertIn('aria-haspopup="menu"', html)
        self.assertEqual(html.count('role="menuitem"'), 1)
        self.assertIn("giveaway-offer-modal-1", html)
        self.assertNotIn("btn-warning", html)
        # Give away appears only inside the menu, after the two buttons.
        self.assertGreater(html.index("Give away"), html.index("Request return"))
        self.assertGreater(html.index("Give away"), html.index('role="menu"'))

    def test_no_menu_when_actions_fit(self) -> None:
        html = render_card_actions(
            ItemActionContext(
                actions=(ItemAction.ACCEPT_REQUEST, ItemAction.REJECT_REQUEST),
                status_text="",
            )
        )
        self.assertNotIn('aria-haspopup="menu"', html)

    def test_unsupported_third_action_stays_a_button(self) -> None:
        """An action the menu can't hold is still shown, with its own modal."""
        html = render_card_actions(
            ItemActionContext(
                actions=(
                    ItemAction.CONFIRM_RETURNED,
                    ItemAction.REQUEST_RETURN,
                    ItemAction.RAISE_DISPUTE,
                ),
                status_text="",
            )
        )
        self.assertIn("raise-dispute-modal-1", html)
        self.assertNotIn('aria-haspopup="menu"', html)
