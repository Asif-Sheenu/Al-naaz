from datetime import date
from unittest.mock import patch

from django.db import IntegrityError, transaction
from rest_framework.test import APITestCase

from advance.models import Advance
from attendance.models import Attendance
from employees.models import Employee
from expenses.models import FinancialAccount, FinancialTransaction
from expenses.services.financial_account_service import get_account_balance
from expenses.services.financial_transaction_service import create_financial_transaction
from organization.models import Branch
from users.models import User
from .models import Salary
from .tests import PayrollFixture


class PayrollPostingTests(PayrollFixture, APITestCase):
    def request_advance(self, amount=500):
        response = self.client.post("/api/advance/", {**self.advance, "amount": amount}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["disbursement_status"], "NOT_DISBURSED")
        return response.data["id"]

    def approve(self, pk):
        return self.client.post(f"/api/advance/{pk}/approve/")

    def disburse(self, pk, data=None):
        return self.client.post(f"/api/advance/{pk}/disburse/",
                                self.payment if data is None else data, format="json")

    def pay(self, pk, data=None):
        return self.client.post(f"/api/salary/{pk}/pay/",
                                self.payment if data is None else data, format="json")

    def unpaid_day(self):
        Attendance.objects.create(employee=self.employee, date=date(2025, 1, 1),
                                  status="ABSENT", is_paid=False)

    def test_staff_advance_response_hides_posting_links(self):
        pk = self.request_advance()
        self.assertEqual(self.approve(pk).status_code, 200)
        self.assertEqual(self.disburse(pk).status_code, 200)
        url = f"/api/advance/{pk}/"
        self.assertIsNotNone(self.client.get(url).data["disbursement_transaction"])
        staff = User.objects.create_user("reader", role="STAFF")
        self.branch.users.add(staff)
        self.client.force_authenticate(staff)
        for row in (self.client.get(url).data, self.client.get("/api/advance/").data["results"][0]):
            self.assertEqual(row["id"], pk)
            for field in ("payment_account", "disbursement_transaction", "disbursed_by", "disbursed_at", "recovery_salary"):
                self.assertIsNone(row[field])

    def test_end_to_end_recovery_without_double_debit(self):
        pk = self.request_advance()
        self.assertEqual(self.approve(pk).status_code, 200)
        self.assertEqual(get_account_balance(self.account), 31000)
        self.assertFalse(FinancialTransaction.objects.exists())
        blocked = self.generate()
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("Unresolved", blocked.data["error"])
        self.assertFalse(Salary.objects.exists())
        self.assertEqual(self.disburse(pk).data["advance"]["disbursement_status"], "DISBURSED")
        self.assertEqual(self.disburse(pk).status_code, 400)
        self.assertEqual(get_account_balance(self.account), 30500)
        self.unpaid_day()
        generated = self.generate()
        self.assertEqual(generated.data["advance_deduction"], "500.00")
        self.assertEqual(generated.data["net_salary"], "29500.00")
        salary = Salary.objects.get()
        advance = Advance.objects.get()
        self.assertEqual(advance.disbursed_by, self.admin)
        self.assertEqual(advance.payment_account, self.account)
        self.assertIsNotNone(advance.disbursed_at)
        self.assertEqual(advance.recovery_salary, salary)
        self.assertEqual(advance.disbursement_transaction.reference, f"ADVANCE-{pk}")
        self.assertEqual(get_account_balance(self.account), 30500)
        self.assertEqual(self.pay(salary.pk).status_code, 200)
        self.assertEqual(self.pay(salary.pk).status_code, 400)
        salary.refresh_from_db()
        self.assertEqual(salary.paid_by, self.admin)
        self.assertEqual(salary.payment_account, self.account)
        self.assertEqual(salary.payment_transaction.reference, f"SALARY-{salary.pk}")
        self.assertEqual(salary.payment_transaction.amount, 29500)
        self.assertEqual(get_account_balance(self.account), 1000)
        self.assertCountEqual(FinancialTransaction.objects.values_list("transaction_type", flat=True),
                              ["SALARY_PAYMENT", "ADVANCE_DISBURSEMENT"])
        for posting in FinancialTransaction.objects.all():
            self.assertEqual(posting.direction, "OUT")
            posting.pk = None
            with self.assertRaises(IntegrityError), transaction.atomic():
                posting.save(force_insert=True)

    def test_approval_disbursement_and_generation_recheck_limits(self):
        first = self.request_advance(20000)
        second = self.request_advance(11000)
        excess = self.request_advance(1)
        self.assertEqual(self.approve(first).status_code, 200)
        self.assertEqual(self.approve(second).status_code, 200)
        self.assertEqual(self.disburse(first).status_code, 200)
        self.assertEqual(self.approve(excess).status_code, 400)
        self.unpaid_day()
        self.assertEqual(self.disburse(second).status_code, 400)
        self.assertEqual(get_account_balance(self.account), 11000)
        self.assertFalse(Salary.objects.exists())

    def test_generation_never_clamps_excess_or_reserves_on_failure(self):
        pk = self.request_advance(31000)
        self.approve(pk)
        self.disburse(pk)
        self.unpaid_day()
        self.assertEqual(self.generate().status_code, 400)
        self.assertFalse(Salary.objects.exists())
        self.assertIsNone(Advance.objects.get().recovery_salary_id)

    def test_zero_settlement(self):
        pk = self.request_advance(31000)
        self.approve(pk)
        self.disburse(pk)
        salary = self.generate().data
        self.assertEqual(salary["net_salary"], "0.00")
        paid = self.pay(salary["id"], {}).data["salary"]
        self.assertEqual(paid["status"], "PAID")
        self.assertEqual(paid["paid_by"], self.admin.pk)
        self.assertIsNone(paid["payment_transaction"])
        self.assertEqual(FinancialTransaction.objects.count(), 1)

    def test_invalid_state_and_legacy_approval(self):
        pk = self.request_advance()
        self.assertEqual(self.disburse(pk).status_code, 400)
        self.assertEqual(self.client.post(f"/api/advance/{pk}/reject/").status_code, 200)
        self.assertEqual(self.disburse(pk).status_code, 400)
        legacy = Advance.objects.create(employee=self.employee, amount=100, date=date(2025, 1, 1),
                                        status="APPROVED", disbursement_status=None)
        self.assertEqual(self.disburse(legacy.pk).status_code, 400)
        self.assertEqual(self.generate().status_code, 400)
        self.assertFalse(FinancialTransaction.objects.exists())

    def test_invalid_accounts_and_insufficient_funds(self):
        remote = Branch.objects.create(company=self.branch.company, code="B", name="Other")
        options = [{}]
        for name, attrs in (("other", {"branch": remote}), ("inactive", {"is_active": False}),
                            ("empty", {"opening_balance": 1}), ("receivable", {"account_type": "RECEIVABLE"})):
            fields = {"branch": self.branch, "account_type": "CASH", "opening_balance": 50000, **attrs}
            account = FinancialAccount.objects.create(name=name, created_by=self.admin, **fields)
            options.append({"payment_account": account.pk})
        pk = self.request_advance()
        self.approve(pk)
        self.period["month"] = 2
        salary = self.generate().data["id"]
        for option in options:
            self.assertEqual(self.disburse(pk, option).status_code, 400)
            self.assertEqual(self.pay(salary, option).status_code, 400)
        self.assertFalse(FinancialTransaction.objects.exists())
        self.assertEqual(Advance.objects.get().disbursement_status, "NOT_DISBURSED")
        self.assertEqual(Salary.objects.get().status, "PENDING")

    def test_authorization(self):
        pk = self.request_advance()
        self.approve(pk)
        self.period["month"] = 2
        salary = self.generate().data["id"]
        manager = User.objects.create_user("manager", role="MANAGER")
        staff = User.objects.create_user("staff")
        self.branch.users.add(staff)
        self.client.force_authenticate(staff)
        self.assertEqual(self.pay(salary).status_code, 403)
        self.assertEqual(self.disburse(pk).status_code, 403)
        self.client.force_authenticate(manager)
        self.assertEqual(self.pay(salary).status_code, 404)
        self.branch.users.add(manager)
        self.assertEqual(self.disburse(pk).status_code, 403)
        self.assertEqual(self.pay(salary).status_code, 200)

    def test_transaction_failure_rolls_back_both_operations(self):
        pk = self.request_advance()
        self.approve(pk)
        self.period["month"] = 2
        salary = self.generate().data["id"]

        def fail_after_insert(**kwargs):
            create_financial_transaction(**kwargs)
            raise ValueError("Posting failed")

        with patch("salary.services.payment_service.create_financial_transaction", fail_after_insert):
            self.assertEqual(self.pay(salary).status_code, 400)
            self.assertEqual(self.disburse(pk).status_code, 400)
        self.assertFalse(FinancialTransaction.objects.exists())
        self.assertEqual(Salary.objects.get().status, "PENDING")
        self.assertEqual(Advance.objects.get().disbursement_status, "NOT_DISBURSED")

    def test_unconfirmed_salary_types(self):
        for kind in (Employee.SalaryType.DAILY, Employee.SalaryType.BIWEEKLY):
            self.employee.salary_history.update(salary_type=kind)
            pk = self.request_advance()
            self.assertEqual(self.approve(pk).status_code, 400)
            Advance.objects.filter(pk=pk).update(status="APPROVED")
            response = self.disburse(pk)
            self.assertEqual(response.status_code, 400)
            self.assertIn("not yet confirmed", str(response.data))
        self.assertFalse(FinancialTransaction.objects.exists())
