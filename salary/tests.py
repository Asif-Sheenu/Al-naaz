from datetime import date, datetime, timezone
from unittest import skipUnless
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.db import connection, connections
from django.test import TransactionTestCase
from rest_framework.test import APIClient, APITestCase

from advance.models import Advance
from attendance.models import Attendance
from employees.models import Employee, EmployeeSalaryHistory
from expenses.models import FinancialAccount, FinancialTransaction
from organization.models import Branch, Company
from users.models import User
from .models import Salary
from .services import generate_salary, mark_salary_as_paid


class PayrollFixture:
    def setUp(self):
        self.admin = User.objects.create_user("payroll", role="ADMIN")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        company = Company.objects.create(name="Test", code="T")
        self.branch = Branch.objects.create(company=company, name="Local", code="L")
        self.account = FinancialAccount.objects.create(
            branch=self.branch, name="Bank", account_type="BANK", opening_balance=31000,
            created_by=self.admin,
        )
        self.payment = {"payment_account": self.account.pk}
        self.payload = {
            "branch": self.branch.pk, "name": "Sam", "phone": "123", "designation": "Cook",
            "joining_date": "2024-01-01", "monthly_salary": "31000.00",
        }
        response = self.client.post("/api/employees/", self.payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.employee = Employee.objects.get(pk=response.data["id"])
        self.employee_url = f"/api/employees/{self.employee.pk}/"
        self.advance = {"employee": self.employee.pk, "date": "2025-01-01", "amount": "500.00"}
        self.mark = {"employee": self.employee.pk, "date": "2025-01-01", "status": "PRESENT"}
        self.period = {"employee": self.employee.pk, "month": 1, "year": 2025}

    def generate(self):
        return self.client.post("/api/salary/generate/", self.period, format="json")


class PayrollSafetyTests(PayrollFixture, APITestCase):
    def test_default_type_needs_salary_and_profile_edits_preserve_history(self):
        for data in ({"monthly_salary": None}, {"monthly_salary": "0"},
                     {"monthly_salary": None, "salary_type": "DAILY"}):
            response = self.client.post("/api/employees/", {**self.payload, **data}, format="json")
            self.assertEqual(response.status_code, 400)
        self.assertEqual(Employee.objects.count(), 1)
        for method in (self.client.patch, self.client.put):
            response = method(self.employee_url, {**self.payload, "monthly_salary": 40000}, format="json")
            self.assertEqual(response.status_code, 400)
        edited = self.client.patch(self.employee_url, {"phone": "456", "monthly_salary": 31000}, format="json")
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.data["phone"], "456")
        self.assertEqual(self.employee.salary_history.get().monthly_salary, 31000)
        self.assertEqual(self.client.delete(self.employee_url).status_code, 400)
        self.assertTrue(Employee.objects.filter(pk=self.employee.pk).exists())

    def test_revision_dates_and_backdated_insert(self):
        def revise(day, amount):
            return self.client.post(self.employee_url + "salary-history/", {
                "salary_type": "MONTHLY", "monthly_salary": amount, "effective_from": day,
            }, format="json")
        self.assertEqual(revise("2023-12-01", 1000).status_code, 400)
        self.assertEqual(revise("2024-06-01", 36000).status_code, 201)
        self.assertEqual(revise("2024-03-01", 32000).status_code, 201)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.monthly_salary, 36000)
        self.assertEqual(generate_salary(self.employee, 4, 2024).gross_salary, 32000)
        with self.assertRaisesRegex(ValueError, "joining"):
            generate_salary(self.employee, 12, 2023)

    def test_attendance_locked_for_generated_and_paid_periods(self):
        record = self.client.post("/api/attendance/", self.mark, format="json")
        url = f"/api/attendance/{record.data['id']}/"
        other = Attendance.objects.create(employee=self.employee, date="2025-02-01", status="PRESENT")
        salary = generate_salary(self.employee, 1, 2025)
        for paid in (False, True):
            if paid:
                mark_salary_as_paid(salary, user=self.admin, **self.payment)
            self.assertEqual(self.client.patch(url, {"status": "ABSENT"}).status_code, 400)
            self.assertEqual(self.client.patch(url, {"date": "2025-02-03"}).status_code, 400)
            self.assertEqual(self.client.patch(
                f"/api/attendance/{other.pk}/", {"date": "2025-01-03"}
            ).status_code, 400)
            self.assertEqual(self.client.delete(url).status_code, 400)
            create = self.client.post("/api/attendance/", {**self.mark, "date": "2025-01-02"})
            self.assertEqual(create.status_code, 400)
            bulk = self.client.post("/api/attendance/bulk/", {
                "branch": self.branch.pk, "date": self.mark["date"],
                "records": [{"employee": self.employee.pk, "status": "LEAVE"}],
            }, format="json")
            self.assertEqual(bulk.status_code, 400)
        self.assertEqual(Attendance.objects.count(), 2)
        self.assertEqual(Attendance.objects.get(pk=record.data["id"]).status, "PRESENT")

    def test_advance_retries_and_distinct_requests(self):
        def post(key, amount="500.00"):
            return self.client.post("/api/advance/", {**self.advance, "amount": amount},
                                    format="json", HTTP_IDEMPOTENCY_KEY=key)
        first = post("request-one")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.data, post("request-one").data)
        self.assertEqual(post("request-one", "501").status_code, 409)
        self.assertNotEqual(first.data["id"], post("request-two").data["id"])
        self.assertEqual(Advance.objects.count(), 2)
        approved = self.client.post(f"/api/advance/{first.data['id']}/approve/")
        self.assertEqual(approved.status_code, 200)
        self.assertFalse(FinancialTransaction.objects.exists())

    def test_late_approval_blocked_and_historical_rows_unchanged(self):
        pending = self.client.post("/api/advance/", self.advance, format="json")
        self.assertEqual(pending.status_code, 201)
        url = f"/api/advance/{pending.data['id']}/approve/"
        salary = generate_salary(self.employee, 1, 2025)
        self.assertEqual(self.client.post(url).status_code, 400)
        mark_salary_as_paid(salary, user=self.admin, **self.payment)
        before = Salary.objects.values().get()
        self.assertEqual(self.client.post(url).status_code, 400)
        self.assertEqual(self.generate().status_code, 400)
        self.assertEqual(self.client.post(f"/api/salary/{salary.pk}/pay/", self.payment).status_code, 400)
        self.assertEqual(before, Salary.objects.values().get())
        self.assertEqual(Advance.objects.get().status, "PENDING")
        self.assertEqual(FinancialTransaction.objects.get().pk, before["payment_transaction_id"])

    def test_net_salary_payslip_and_payment_retry(self):
        Attendance.objects.create(employee=self.employee, date="2025-01-01", status="ABSENT", is_paid=False)
        generated = self.generate()
        self.assertEqual(generated.status_code, 200)
        self.assertEqual(generated.data["attendance_deduction"], "1000.00")
        self.assertEqual(generated.data["net_salary"], "30000.00")
        url = f"/api/salary/{generated.data['id']}/"
        from reportlab.platypus import Table
        with patch("salary.pdf.Table", wraps=Table) as table:
            self.assertEqual(self.client.get(url + "payslip/").status_code, 200)
        rows = [row for call in table.call_args_list for row in call.args[0]]
        self.assertIn(["Attendance Deduction", "Rs. 1000.00"], rows)
        self.assertIn(["Other Deduction", "Rs. 0.00"], rows)
        self.assertEqual(self.client.post(url + "pay/", self.payment).data["salary"]["status"], "PAID")
        self.assertEqual(self.client.post(url + "pay/", self.payment).status_code, 400)

    def test_invalid_filters_and_local_dashboard_month(self):
        for path in ("attendance/?employee=bad", "attendance/daily/?branch=x&date=2025-01-01",
                     "advance/?month=13", "advance/?start_date=bad", "salary/?year=bad",
                     "salary/?status=bad", "employees/?department=bad", "employees/?is_active=bad"):
            self.assertEqual(self.client.get("/api/" + path).status_code, 400, path)
        with patch("django.utils.timezone.now", return_value=datetime(2024, 12, 31, 20, tzinfo=timezone.utc)):
            dashboard = self.client.get("/api/salary/dashboard/").data
        self.assertEqual((dashboard["month"], dashboard["year"]), (1, 2025))


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class PayrollConcurrencyTests(PayrollFixture, TransactionTestCase):
    def race(self, left, right):
        barrier = Barrier(2)

        def run(operation):
            try:
                client = APIClient()
                client.force_authenticate(self.admin)
                barrier.wait(timeout=10)
                return operation(client).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, (left, right)))

    def generate_request(self, client):
        return client.post("/api/salary/generate/", self.period, format="json")

    def test_generation_and_payment_once(self):
        self.assertCountEqual(self.race(self.generate_request, self.generate_request), [200, 400])
        salary = Salary.objects.get()

        def pay(client):
            return client.post(f"/api/salary/{salary.pk}/pay/", self.payment)

        self.assertCountEqual(self.race(pay, pay), [200, 400])

    def test_duplicate_revision(self):
        def revise(client):
            return client.post(self.employee_url + "salary-history/", {
                "effective_from": "2024-04-01", "salary_type": "MONTHLY", "monthly_salary": 40000,
            }, format="json")

        self.assertCountEqual(self.race(revise, revise), [201, 400])
        self.assertEqual(EmployeeSalaryHistory.objects.count(), 2)

    def test_attendance_or_generation_first(self):
        def mark(client):
            return client.post("/api/attendance/", {
                **self.mark, "status": "ABSENT", "is_paid": False,
            }, format="json")

        generated, marked = self.race(self.generate_request, mark)
        self.assertEqual(generated, 200)
        self.assertIn(marked, (201, 400))
        self.assertEqual(Salary.objects.get().attendance_deduction, 1000 if marked == 201 else 0)

    def test_advance_retry_and_approval_race(self):
        def request_advance(client):
            return client.post("/api/advance/", self.advance, format="json", HTTP_IDEMPOTENCY_KEY="retry")

        self.assertEqual(self.race(request_advance, request_advance), [201, 201])
        advance = Advance.objects.get()

        def approve(client):
            return client.post(f"/api/advance/{advance.pk}/approve/")

        generated, approved = self.race(self.generate_request, approve)
        # An approval that wins the lock now blocks generation until disbursement.
        self.assertIn((generated, approved), [(200, 400), (400, 200)])
        advance.refresh_from_db()
        self.assertEqual(advance.status, "APPROVED" if approved == 200 else "PENDING")

    def test_concurrent_commitments_and_disbursement(self):
        ids = [self.client.post("/api/advance/", {**self.advance, "amount": 20000}).data["id"]
               for _ in range(2)]
        results = self.race(*[
            lambda client, pk=pk: client.post(f"/api/advance/{pk}/approve/") for pk in ids
        ])
        self.assertCountEqual(results, [200, 400])
        approved = Advance.objects.get(status="APPROVED")

        def pay(client):
            return client.post(f"/api/advance/{approved.pk}/disburse/", self.payment)

        self.assertCountEqual(self.race(pay, pay), [200, 400])
        self.assertEqual(FinancialTransaction.objects.get().amount, 20000)

    def assert_competing_debit(self, debit):
        from expenses.services.financial_account_service import get_account_balance
        pk = self.generate().data["id"]

        def salary_payment(client):
            return client.post(f"/api/salary/{pk}/pay/", self.payment)

        results = self.race(salary_payment, debit)
        self.assertIn(results, ([200, 400], [400, 201]))
        self.assertEqual(FinancialTransaction.objects.filter(account=self.account, direction="OUT").count(), 1)
        self.assertEqual(get_account_balance(self.account), 0 if results[0] == 200 else 30000)
        self.assertEqual(Salary.objects.get().status, "PAID" if results[0] == 200 else "PENDING")

    def test_salary_and_expense_share_account_lock(self):
        from expenses.models import Expense, ExpenseCategory
        category = ExpenseCategory.objects.create(name="Equipment")
        self.assert_competing_debit(lambda client: client.post("/api/expenses/", {
            **self.payment, "branch": self.branch.pk, "category": category.pk,
            "expense_date": "2025-01-10", "amount": "1000.00",
        }, format="json"))
        self.assertEqual(Expense.objects.count(), int(Salary.objects.get().status == "PENDING"))

    def test_salary_and_supplier_payment_share_account_lock(self):
        from inventory.models import Purchase, Supplier
        from expenses.models import SupplierPayable
        supplier = Supplier.objects.create(name="Vendor")
        purchase = Purchase.objects.create(branch=self.branch, supplier=supplier, purchase_date="2025-01-01")
        payable = SupplierPayable.objects.create(branch=self.branch, supplier=supplier, purchase=purchase,
                                                  total_amount=1000, outstanding_amount=1000)
        self.assert_competing_debit(lambda client: client.post("/api/supplier-payments/", {
            **self.payment, "payable": payable.pk, "amount": "1000.00", "payment_date": "2025-01-10",
        }, format="json", HTTP_IDEMPOTENCY_KEY="supplier"))
        payable.refresh_from_db()
        self.assertEqual(payable.outstanding_amount, 1000 if Salary.objects.get().status == "PAID" else 0)

    def test_salary_and_transfer_share_account_lock(self):
        destination = FinancialAccount.objects.create(
            branch=self.branch, name="Till", account_type="CASH", created_by=self.admin,
        )
        self.assert_competing_debit(lambda client: client.post("/api/transfers/", {
            "from_account": self.account.pk, "to_account": destination.pk,
            "transaction_date": "2025-01-10", "amount": "1000.00",
        }, format="json"))
