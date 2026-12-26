from datetime import date
from unittest.mock import patch

from rest_framework.test import APITestCase

from advance.models import Advance
from attendance.models import Attendance
from employees.models import Employee
from expenses.models import (
    DailySales, DailySalesPayment, Expense, ExpenseCategory, FinancialAccount, Receivable,
)
from organization.models import Branch
from users.models import User
from .models import Salary
from .tests import PayrollFixture


class ReportFilterTests(PayrollFixture, APITestCase):
    def setUp(self):
        super().setUp()
        self.remote = Branch.objects.create(company=self.branch.company, name="Remote", code="R")
        response = self.client.post("/api/employees/", {
            **self.payload, "branch": self.remote.pk, "name": "Bob", "phone": "987",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.other = Employee.objects.get(pk=response.data["id"])
        self.manager = User.objects.create_user("manager", role="MANAGER")
        self.staff = User.objects.create_user("staff", role="STAFF")
        self.root = User.objects.create_user("root", role="STAFF", is_superuser=True)
        self.branch.users.add(self.manager, self.staff)

    def seed_hr(self):
        for day, employee in enumerate((self.employee, self.other), start=1):
            when = date(2025, 1, day)
            Attendance.objects.create(employee=employee, date=when, status="PRESENT")
            Advance.objects.create(employee=employee, date=when, amount=100, requested_by=self.admin)
            Salary.objects.create(employee=employee, month=1, year=2025, salary_type="MONTHLY",
                                  gross_salary=31000, net_salary=31000)

    def rows(self, module, **params):
        response = self.client.get(f"/api/{module}/", params)
        self.assertEqual(response.status_code, 200, response.data)
        if module == "advance":
            self.assertEqual(response.data["count"], len(response.data["results"]))
            return response.data["results"]
        return response.data

    def test_reports_reject_before_query_and_preserve_admin_totals(self):
        urls = [
            "/api/reports/?start_date=2025-01-01&end_date=2025-01-01",
            "/api/reports/daily/?date=2025-01-01",
            "/api/reports/monthly/?month=1&year=2025",
            "/api/reports/yearly/?year=2025",
        ]
        Expense.objects.create(branch=self.branch, expense_date=date(2025, 1, 1),
                               category=ExpenseCategory.objects.create(name="Office"),
                               amount=100, payment_account=self.account, created_by=self.admin)
        for user in (self.admin, self.root):
            self.client.force_authenticate(user)
            for url in urls:
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["total_expense"], "100.00")
                self.assertEqual(response.data["expense_count"], 1)
        with patch("expenses.views.get_expense_report") as report:
            for user in (self.manager, self.staff, User.objects.create_user("unassigned"), None):
                self.client.force_authenticate(user)
                for url in urls:
                    self.assertEqual(self.client.get(url).status_code, 403 if user else 401)
            report.assert_not_called()

    def test_branch_combined_filters_and_pagination(self):
        self.seed_hr()
        for module in ("attendance", "salary", "advance"):
            status = "PRESENT" if module == "attendance" else "PENDING"
            rows = self.rows(module, branch=self.branch.pk, year=2025, month=1, status=status)
            self.assertEqual([row["employee"] for row in rows], [self.employee.pk])
            self.assertEqual(self.rows(module, branch=self.branch.pk, employee=self.other.pk), [])
            for invalid in ("bad", "-1", "0", "1.2", str(2**63)):
                response = self.client.get(f"/api/{module}/", {"branch": invalid})
                self.assertEqual(response.status_code, 400)
        Advance.objects.create(employee=self.employee, date=date(2025, 1, 3), amount=10)
        page = self.client.get("/api/advance/", {"branch": self.branch.pk, "page_size": 1}).data
        self.assertEqual(page["count"], 2)
        self.assertEqual(len(page["results"]), 1)
        self.assertIsNotNone(page["next"])

    def test_branch_selection_never_expands_permissions(self):
        self.seed_hr()
        for module, user in (("salary", self.manager), ("advance", self.staff),
                             ("attendance", self.manager), ("attendance", self.staff)):
            self.client.force_authenticate(user)
            self.assertEqual(self.rows(module, branch=self.remote.pk), [])
            self.assertEqual(len(self.rows(module, branch=self.branch.pk)), 1)
        self.client.force_authenticate(self.manager)
        self.assertEqual(self.client.get("/api/advance/", {"branch": self.branch.pk}).status_code, 403)
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get("/api/salary/", {"branch": self.branch.pk}).status_code, 403)

    def test_inclusive_independent_dates_and_invalid_ranges(self):
        self.seed_hr()
        first, last = "2025-01-01", "2025-01-02"
        for module in ("attendance", "advance"):
            self.assertEqual(len(self.rows(module)), 2)
            self.assertEqual(self.rows(module, start_date=last)[0]["employee"], self.other.pk)
            self.assertEqual(len(self.rows(module, start_date=last)), 1)
            self.assertEqual([r["employee"] for r in self.rows(module, end_date=first)], [self.employee.pk])
            self.assertEqual(len(self.rows(module, start_date=first, end_date=last)), 2)
            self.assertEqual(self.rows(module, branch=self.branch.pk, start_date=last), [])
            for params in ({"start_date": last, "end_date": first}, {"start_date": "2025-02-30"},
                           {"end_date": "invalid"}):
                self.assertEqual(self.client.get(f"/api/{module}/", params).status_code, 400)

    def test_salary_dashboard_period_defaults_and_scope(self):
        self.seed_hr()
        self.client.force_authenticate(self.manager)
        Advance.objects.create(employee=self.employee, date=date(2024, 12, 1), amount=10)
        Advance.objects.create(employee=self.employee, date=date(2025, 1, 1), amount=20, status="APPROVED")
        url = "/api/salary/dashboard/"
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 23)):
            for params, period in (({}, (12, 2026)), ({"month": 1}, (1, 2026)),
                                   ({"year": 2025}, (12, 2025)), ({"month": 1, "year": 2025}, (1, 2025))):
                data = self.client.get(url, params).data
                self.assertEqual((data["month"], data["year"]), period)
                self.assertEqual(data["pending_advance_requests"], 2)
                self.assertEqual(data["active_employees"], 1)
            self.assertEqual(data["pending_salaries"], 1)
            self.assertEqual(data["total_payroll"], "31000.00")
            self.assertEqual(data["approved_advances"], 1)
        for params in ({"month": 0}, {"month": 13}, {"year": "bad"}, {"year": 10000}, {"year": ""}):
            self.assertEqual(self.client.get(url, params).status_code, 400)

    def test_employee_active_status(self):
        Employee.objects.filter(pk=self.other.pk).update(is_active=False)
        self.assertEqual(self.rows("employees", is_active=""), self.rows("employees"))
        for active, employee in (("true", self.employee), ("false", self.other)):
            self.assertEqual([r["id"] for r in self.rows("employees", is_active=active)], [employee.pk])
        self.assertEqual(self.client.get("/api/employees/?is_active=bad").status_code, 400)

    def test_receivable_status_for_all_roles(self):
        for day, (branch, status) in enumerate(((self.branch, "PENDING"), (self.branch, "SETTLED"),
                                                (self.remote, "PENDING")), start=1):
            when = date(2025, 1, day)
            sale = DailySales.objects.create(branch=branch, business_date=when, total_gross=100,
                                             created_by=self.admin)
            payment = DailySalesPayment.objects.create(daily_sales=sale, payment_method="FOOD_DELIVERY", amount=100)
            account = FinancialAccount.objects.create(branch=branch, name=f"Due {day}", account_type="RECEIVABLE",
                                                       created_by=self.admin)
            Receivable.objects.create(branch=branch, business_date=when, created_by=self.admin,
                                      daily_sales_payment=payment, receivable_account=account,
                                      platform="Delivery", gross_amount=100, status=status,
                                      outstanding_amount=100 if status == "PENDING" else 0,
                                      settled_amount=100 if status == "SETTLED" else 0)
        for user, count in ((self.admin, 2), (self.root, 2), (self.manager, 1), (self.staff, 1)):
            self.client.force_authenticate(user)
            rows = self.rows("receivables", status="PENDING")
            self.assertEqual([row["status"] for row in rows], ["PENDING"] * count)
