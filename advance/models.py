from django.db import models
from employees.models import Employee
from django.conf import settings



class Advance(models.Model):


    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"

    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="advances"
    )

    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    date = models.DateField()

    reason = models.CharField(
        max_length=255,
        blank=True
    )

    remarks = models.TextField(
        blank=True
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    status = models.CharField(
    max_length=20,
    choices=Status.choices,
    default=Status.PENDING
    )
    
    class DisbursementStatus(models.TextChoices):
        NOT_DISBURSED = "NOT_DISBURSED", "Not disbursed"
        DISBURSED = "DISBURSED", "Disbursed"

    disbursement_status = models.CharField(
        max_length=20, choices=DisbursementStatus.choices, null=True,
        default=DisbursementStatus.NOT_DISBURSED,
    )
    disbursed_at = models.DateTimeField(null=True, blank=True)
    disbursed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
    )
    payment_account = models.ForeignKey(
        "expenses.FinancialAccount", on_delete=models.PROTECT, null=True, blank=True,
    )
    disbursement_transaction = models.OneToOneField(
        "expenses.FinancialTransaction", on_delete=models.PROTECT, null=True, blank=True,
    )
    recovery_salary = models.ForeignKey(
        "salary.Salary", related_name="recovered_advances", on_delete=models.PROTECT,
        null=True, blank=True,
    )

    requested_by = models.ForeignKey(
    settings.AUTH_USER_MODEL,
    on_delete=models.SET_NULL,
    null=True,
    blank=True,
    related_name="requested_advances"
)
    approved_by = models.ForeignKey(
    settings.AUTH_USER_MODEL,
    on_delete=models.SET_NULL,
    null=True,
    blank=True,
    related_name="approved_advances"
)

    approved_at = models.DateTimeField(
    null=True,
    blank=True
    )

    def __str__(self):
        return f"{self.employee.name} - ₹{self.amount}"