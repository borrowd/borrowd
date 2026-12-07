from typing import Any

from django.db.models.signals import post_save
from django.dispatch import receiver

from borrowd_items.models import TransactionStatus, TransactionStatusChange

from .services import award_confidant_if_needed


@receiver(post_save, sender=TransactionStatusChange)
def award_confidant_on_return(
    sender: type[TransactionStatusChange],
    instance: TransactionStatusChange,
    created: bool,
    **kwargs: Any,
) -> None:
    """Every Transaction status change writes a TransactionStatusChange
    row, so this catches a return however the transaction reached RETURNED.
    """
    if created and instance.to_status == TransactionStatus.RETURNED:
        award_confidant_if_needed(instance.transaction.party2)
