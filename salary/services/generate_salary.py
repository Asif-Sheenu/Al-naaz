from calendar import monthrange
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.db import models, transaction

from advance.models import Advance
from employees.models import Employee
from employees.services.salary_lookup_service import get_salary_for_date

from ..models import Salary
from .helpers import calculate_attendance


def money(value):
    return Decimal(value).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )


def _monthly_amounts(history, working_days, unpaid_days):
    if not history.monthly_salary or history.monthly_salary <= 0 or working_days <= 0:
        raise ValueError("Monthly salary and working days must be positive.")
    gross = money(history.monthly_salary)
    return gross, money(gross / Decimal(working_days) * Decimal(unpaid_days))


def _commitments(employee, month, year):
    return Advance.objects.filter(
        employee=employee, status=Advance.Status.APPROVED,
        date__month=month, date__year=year, recovery_salary__isnull=True,
    )


def validate_advance_commitment(employee, advance):
    """Caller holds the employee lock through approval or disbursement."""
    day = advance.date
    if not employee.is_active or day < employee.joining_date:
        raise ValueError("Advance requires an active employee and a date on or after joining.")
    if Salary.objects.filter(employee=employee, month=day.month, year=day.year).exists():
        raise ValueError("Payroll already generated for this advance period.")
    history = get_salary_for_date(employee, day.replace(day=monthrange(day.year, day.month)[1]))
    if not history:
        raise ValueError("No salary history for this advance period.")
    if history.salary_type != Employee.SalaryType.MONTHLY:
        raise ValueError("Advance eligibility for daily and biweekly employees is not yet confirmed.")
    attendance = calculate_attendance(employee, day.month, day.year)
    gross, deduction = _monthly_amounts(history, attendance["working_days"], attendance["unpaid_days"])
    other = _commitments(employee, day.month, day.year).exclude(pk=advance.pk)
    committed = other.aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
    if committed + advance.amount > gross - deduction:
        raise ValueError("Cumulative advances exceed recoverable monthly salary.")


@transaction.atomic
def generate_salary(employee, month, year):
    """
    Generate salary for a single employee
    for the given month and year.

    Rules:
    - Salary can only be generated once for an employee/month/year.
    - Existing PENDING salary cannot be regenerated.
    - Existing PAID salary cannot be regenerated.
    - Required salary configuration must exist.
    - Monthly salary requires working_days > 0.
    - Only disbursed advances for the payroll month are deducted.
    """

    # --------------------------------------------------
    # 1. Basic validation
    # --------------------------------------------------

    branch_id = employee.branch_id
    employee = Employee.objects.select_for_update().get(pk=employee.pk)
    if employee.branch_id != branch_id:
        raise ValueError("Employee branch changed. Reload and retry.")
    if not employee.is_active:
        raise ValueError(
            f"Employee '{employee.name}' is inactive."
        )

    if not month or month < 1 or month > 12:
        raise ValueError(
            "Invalid payroll month."
        )

    if not year or not 2000 <= year <= 9999:
        raise ValueError(
            "Invalid payroll year."
        )

    # --------------------------------------------------
    # 2. Prevent regeneration
    # --------------------------------------------------

    if (year, month) < (employee.joining_date.year, employee.joining_date.month):
        raise ValueError("Payroll month cannot precede the employee's joining month.")

    existing_salary = Salary.objects.filter(
        employee=employee,
        month=month,
        year=year,
    ).first()

    if existing_salary:

        if existing_salary.status == Salary.Status.PAID:
            raise ValueError(
                f"Salary for {employee.name} "
                f"for {month}/{year} has already been paid "
                "and cannot be regenerated."
            )

        raise ValueError(
            f"Salary for {employee.name} "
            f"for {month}/{year} has already been generated."
        )

    # --------------------------------------------------
    # 3. Attendance calculation
    # --------------------------------------------------

    attendance_data = calculate_attendance(
        employee,
        month,
        year,
    )

    working_days = attendance_data["working_days"]
    present_days = attendance_data["present_days"]
    absent_days = attendance_data["absent_days"]
    half_days = attendance_data["half_days"]
    leave_days = attendance_data["leave_days"]
    unpaid_days = attendance_data["unpaid_days"]

    # --------------------------------------------------
    # 4. Validate attendance data
    # --------------------------------------------------

    if working_days < 0:
        raise ValueError(
            "Invalid working days calculated."
        )

    if present_days < 0:
        raise ValueError(
            "Invalid present days calculated."
        )

    if absent_days < 0:
        raise ValueError(
            "Invalid absent days calculated."
        )

    if half_days < 0:
        raise ValueError(
            "Invalid half days calculated."
        )

    if leave_days < 0:
        raise ValueError(
            "Invalid leave days calculated."
        )

    if unpaid_days < 0:
        raise ValueError(
            "Invalid unpaid days calculated."
        )

    # --------------------------------------------------
    # 5. Find salary history effective for payroll period
    # --------------------------------------------------

    payroll_date = date(
        year,
        month,
        monthrange(year, month)[1],
    )

    salary_history = get_salary_for_date(
        employee,
        payroll_date,
    )

    if not salary_history:
        raise ValueError(
            f"No salary history found for {employee.name} "
            f"for {month}/{year}."
        )

    # --------------------------------------------------
    # 6. Calculate gross salary
    # --------------------------------------------------

    salary_type = salary_history.salary_type

    # -----------------------------------------------
    # MONTHLY
    # -----------------------------------------------

    if salary_type == Employee.SalaryType.MONTHLY:

        gross_salary, attendance_deduction = _monthly_amounts(
            salary_history, working_days, unpaid_days,
        )

    # -----------------------------------------------
    # DAILY
    # -----------------------------------------------

    elif salary_type == Employee.SalaryType.DAILY:

        if not salary_history.daily_wage:
            raise ValueError(
                f"Daily wage is not configured for "
                f"{employee.name}."
            )

        if salary_history.daily_wage <= Decimal("0.00"):
            raise ValueError(
                f"Daily wage must be greater than zero "
                f"for {employee.name}."
            )

        daily_wage = money(
            salary_history.daily_wage
        )

        # Full day = 100%
        # Half day = 50%

        gross_salary = money(
            (
                Decimal(present_days)
                * daily_wage
            )
            + (
                Decimal(half_days)
                * (
                    daily_wage
                    / Decimal("2")
                )
            )
        )

        attendance_deduction = Decimal(
            "0.00"
        )

    # -----------------------------------------------
    # BIWEEKLY
    # -----------------------------------------------

    elif salary_type == Employee.SalaryType.BIWEEKLY:

        if not salary_history.biweekly_salary:
            raise ValueError(
                f"Biweekly salary is not configured for "
                f"{employee.name}."
            )

        if salary_history.biweekly_salary <= Decimal("0.00"):
            raise ValueError(
                f"Biweekly salary must be greater than zero "
                f"for {employee.name}."
            )

        gross_salary = money(
            salary_history.biweekly_salary
        )

        attendance_deduction = Decimal(
            "0.00"
        )

    # -----------------------------------------------
    # INVALID SALARY TYPE
    # -----------------------------------------------

    else:

        raise ValueError(
            f"Invalid salary type configured for "
            f"{employee.name}."
        )

    # --------------------------------------------------
    # 7. Reserve each disbursed advance for exactly one payroll.
    advances = list(_commitments(employee, month, year).select_for_update().order_by("pk"))
    unresolved = [
        str(item.pk) for item in advances
        if item.disbursement_status != Advance.DisbursementStatus.DISBURSED
        or not item.disbursement_transaction_id
    ]
    if unresolved:
        raise ValueError("Unresolved approved advances (undisbursed or unverified): " + ", ".join(unresolved))
    if advances and salary_type != Employee.SalaryType.MONTHLY:
        raise ValueError("Advance eligibility for daily and biweekly employees is not yet confirmed.")
    advance_total = money(sum(item.amount for item in advances))

    # 8. Other deductions
    # --------------------------------------------------

    other_deduction = Decimal(
        "0.00"
    )

    # --------------------------------------------------
    # 9. Calculate net salary
    # --------------------------------------------------

    net_salary = (
        gross_salary
        - attendance_deduction
        - advance_total
        - other_deduction
    )

    # Salary cannot be negative
    if net_salary < Decimal("0.00"):
        raise ValueError("Deductions exceed recoverable salary. Payroll was not generated.")

    net_salary = money(
        net_salary
    )

    # --------------------------------------------------
    # 10. Create salary record
    # --------------------------------------------------

    salary = Salary.objects.create(
        employee=employee,
        month=month,
        year=year,
        salary_type=salary_type,

        working_days=working_days,
        present_days=present_days,
        absent_days=absent_days,
        half_days=half_days,
        leave_days=leave_days,

        gross_salary=gross_salary,
        attendance_deduction=attendance_deduction,
        advance_deduction=advance_total,
        other_deduction=other_deduction,
        net_salary=net_salary,
    )

    if advances:
        Advance.objects.filter(pk__in=[a.pk for a in advances]).update(recovery_salary=salary)
    return salary