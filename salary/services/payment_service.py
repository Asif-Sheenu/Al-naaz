from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from advance.models import Advance
from notifications.services.notification_service import notify_admins_on_commit
from employees.models import Employee
from expenses.models import FinancialAccount, FinancialTransaction
from expenses.services.financial_transaction_service import create_financial_transaction
from organization.services.access_service import get_accessible_branches
from ..models import Salary
from .generate_salary import validate_advance_commitment


def _post_payment(*, employee, user, account_id, amount, kind, reference, day):
    if not account_id:
        raise ValueError("A payment account is required.")
    account = FinancialAccount.objects.select_for_update(no_key=True).filter(
        pk=account_id, branch_id=employee.branch_id, is_active=True,
        account_type__in=["CASH", "BANK", "UPI", "PETTY_CASH"],
    ).first()
    if not account:
        raise ValueError("Select an active payment account in the employee's branch.")
    if FinancialTransaction.objects.filter(transaction_type=kind, reference=reference).exists():
        raise ValueError("This payment has already been recorded.")
    return create_financial_transaction(
        branch=employee.branch, account=account, transaction_type=kind,
        direction=FinancialTransaction.Direction.OUT, amount=amount,
        transaction_date=day, created_by=user, reference=reference,
        description=reference,
    )


@transaction.atomic
def mark_salary_as_paid(salary, *, user, payment_account=None):
    employee = Employee.objects.select_for_update().get(pk=salary.employee_id)
    if not user.is_active or not (
        user.is_superuser or user.role == "ADMIN" or (
            user.role == "MANAGER" and get_accessible_branches(user).filter(pk=employee.branch_id).exists()
        )
    ):
        raise PermissionDenied("You cannot pay this salary.")
    salary = Salary.objects.select_for_update().get(pk=salary.pk)
    if salary.status != Salary.Status.PENDING or salary.payment_transaction_id:
        raise ValueError("Salary is already paid.")

    recovered = sum(a.amount for a in salary.recovered_advances.filter(
        employee=employee, status=Advance.Status.APPROVED,
        disbursement_status=Advance.DisbursementStatus.DISBURSED,
        disbursement_transaction__isnull=False,
    ))
    if recovered != salary.advance_deduction or salary.net_salary != (
        salary.gross_salary - salary.attendance_deduction - salary.other_deduction - recovered
    ) or salary.net_salary < 0:
        raise ValueError("Payroll amounts or advance links are inconsistent. Payment blocked.")

    salary.payment_date = timezone.localdate()
    if salary.net_salary > 0:
        posting = _post_payment(
            employee=employee, user=user, account_id=payment_account, amount=salary.net_salary,
            kind=FinancialTransaction.TransactionType.SALARY_PAYMENT,
            reference=f"SALARY-{salary.pk}", day=salary.payment_date,
        )
        salary.payment_account = posting.account
        salary.payment_transaction = posting
    salary.paid_by = user
    salary.status = Salary.Status.PAID
    salary.save(update_fields=["status", "payment_date", "paid_by", "payment_account", "payment_transaction"])
    return salary


@transaction.atomic
def disburse_advance(advance, *, user, payment_account):
    if not user.is_active or not (user.is_superuser or user.role == "ADMIN"):
        raise PermissionDenied("Only administrators can disburse advances.")
    employee = Employee.objects.select_for_update().get(pk=advance.employee_id)
    advance = Advance.objects.select_for_update().get(pk=advance.pk)
    if advance.status != Advance.Status.APPROVED:
        raise ValueError("Only approved advances can be disbursed.")
    if (advance.disbursement_status != Advance.DisbursementStatus.NOT_DISBURSED
            or advance.disbursement_transaction_id or advance.recovery_salary_id):
        raise ValueError("Advance already disbursed or disbursement status unknown.")
    validate_advance_commitment(employee, advance)
    now = timezone.now()
    posting = _post_payment(
        employee=employee, user=user, account_id=payment_account, amount=advance.amount,
        kind=FinancialTransaction.TransactionType.ADVANCE_DISBURSEMENT,
        reference=f"ADVANCE-{advance.pk}", day=timezone.localdate(now),
    )
    advance.payment_account = posting.account
    advance.disbursement_transaction = posting
    advance.disbursed_at = now
    advance.disbursed_by = user
    advance.disbursement_status = Advance.DisbursementStatus.DISBURSED
    advance.save(update_fields=[
        "payment_account", "disbursement_transaction", "disbursed_at",
        "disbursed_by", "disbursement_status",
    ])
    notify_admins_on_commit(
        notification_type="INFO", title="Advance Disbursed", module="ADVANCE",
        object_id=advance.pk, requester_id=advance.requested_by_id,
        message=(
            f"Salary advance of \u20b9{advance.amount:,.2f} for employee {employee.name} "
            f"at {employee.branch.name} branch was disbursed on {posting.transaction_date}."
        ),
    )
    return advance
