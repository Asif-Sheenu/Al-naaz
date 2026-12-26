import logging
from decimal import Decimal
from uuid import uuid4

from django.db import transaction

from expenses.models import (
    FinancialAccount,
    FinancialTransaction,
    Receivable,
    ReceivableSettlement,
)

from notifications.services.notification_service import (
    notify_admins_and_managers,
)

logger = logging.getLogger(__name__)


def _notify_receivable_settled(
    *,
    branch,
    settlement_id,
    receivable_id,
    gross_amount,
    received_amount,
    outstanding_amount,
    status,
):
    """
    Notify admins and branch managers after a receivable
    settlement has successfully committed.
    """
    try:
        notify_admins_and_managers(
            notification_type="INFO",
            title="Receivable Settlement Recorded",
            message=(
                f"Settlement recorded for Receivable #{receivable_id}. "
                f"Gross amount: ₹{gross_amount}. "
                f"Amount received: ₹{received_amount}. "
                f"Outstanding amount: ₹{outstanding_amount}. "
                f"Status: {status}."
            ),
            module="FINANCE",
            object_id=settlement_id,
            branch=branch,
        )
    except Exception:
        logger.exception(
            "Failed to send notification for settlement ID %s",
            settlement_id,
        )


@transaction.atomic
def settle_receivable(
    *,
    receivable,
    destination_account,
    gross_amount,
    settlement_date,
    created_by,
    reference="",
    description="",
):
    gross_amount = Decimal(gross_amount)

    if gross_amount <= Decimal("0.00"):
        raise ValueError(
            "Gross settlement amount must be greater than zero."
        )

    # 1. Lock the receivable
    receivable = (
        Receivable.objects
        .select_for_update(of=("self",))
        .select_related(
            "branch",
            "receivable_account",
        )
        .get(pk=receivable.pk)
    )

    if receivable.status == Receivable.Status.SETTLED:
        raise ValueError(
            "This receivable has already been fully settled."
        )

    # 2. Validate settlement amount
    if gross_amount > receivable.outstanding_amount:
        raise ValueError(
            f"Settlement amount cannot exceed outstanding "
            f"receivable of ₹{receivable.outstanding_amount}."
        )

    # 3. Validate destination account
    if receivable.branch_id != destination_account.branch_id:
        raise ValueError(
            "Receivable and destination account must belong "
            "to the same branch."
        )

    if destination_account.account_type not in {
        FinancialAccount.AccountType.CASH,
        FinancialAccount.AccountType.BANK,
        FinancialAccount.AccountType.UPI,
    }:
        raise ValueError(
            "Destination account must be a cash, bank, or UPI account."
        )

    # 4. Calculate commission proportionally
    if receivable.gross_amount <= Decimal("0.00"):
        raise ValueError(
            "Receivable gross amount must be greater than zero."
        )

    commission_amount = (
        gross_amount
        * receivable.commission_rate
        / Decimal("100.00")
    ).quantize(Decimal("0.01"))

    received_amount = (
        gross_amount - commission_amount
    ).quantize(Decimal("0.01"))

    if received_amount <= Decimal("0.00"):
        raise ValueError(
            "Received amount must be greater than zero."
        )

    # 5. Lock financial accounts
    accounts = {
        account.pk: account for account in FinancialAccount.objects
        .select_for_update(no_key=True)
        .filter(pk__in=[receivable.receivable_account_id, destination_account.pk])
        .order_by("pk")
    }
    receivable_account = accounts[receivable.receivable_account_id]
    destination_account = accounts[destination_account.pk]

    # 6. Create settlement group
    settlement_group_id = uuid4()

    # 7. Reduce receivable
    FinancialTransaction.objects.create(
        branch=receivable.branch,
        account=receivable_account,
        transaction_type=(
            FinancialTransaction.TransactionType.TRANSFER_OUT
        ),
        direction=FinancialTransaction.Direction.OUT,
        amount=gross_amount,
        transaction_date=settlement_date,
        description=(
            description or "Receivable settlement"
        ),
        reference=(
            reference
            or f"SETTLEMENT-{settlement_group_id}"
        ),
        transfer_group_id=settlement_group_id,
        created_by=created_by,
    )

    # 8. Increase actual cash/bank/UPI
    FinancialTransaction.objects.create(
        branch=receivable.branch,
        account=destination_account,
        transaction_type=(
            FinancialTransaction.TransactionType.TRANSFER_IN
        ),
        direction=FinancialTransaction.Direction.IN,
        amount=received_amount,
        transaction_date=settlement_date,
        description=(
            description or "Receivable settlement"
        ),
        reference=(
            reference
            or f"SETTLEMENT-{settlement_group_id}"
        ),
        transfer_group_id=settlement_group_id,
        created_by=created_by,
    )

    # 9. Save settlement history
    settlement = ReceivableSettlement.objects.create(
        receivable=receivable,
        destination_account=destination_account,
        gross_amount=gross_amount,
        commission_amount=commission_amount,
        received_amount=received_amount,
        settlement_date=settlement_date,
        reference=reference,
        description=description,
        created_by=created_by,
    )

    # 10. Update receivable
    receivable.settled_amount += gross_amount

    receivable.outstanding_amount = (
        receivable.gross_amount
        - receivable.settled_amount
    )

    if receivable.outstanding_amount == Decimal("0.00"):
        receivable.status = Receivable.Status.SETTLED
    else:
        receivable.status = (
            Receivable.Status.PARTIALLY_SETTLED
        )

    receivable.save(
        update_fields=[
            "settled_amount",
            "outstanding_amount",
            "status",
            "updated_at",
        ]
    )

    # 11. Notify after the transaction commits
    transaction.on_commit(
        lambda: _notify_receivable_settled(
            branch=receivable.branch,
            settlement_id=settlement.id,
            receivable_id=receivable.id,
            gross_amount=settlement.gross_amount,
            received_amount=settlement.received_amount,
            outstanding_amount=receivable.outstanding_amount,
            status=receivable.status,
        )
    )

    return settlement