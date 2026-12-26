from datetime import date
from decimal import Decimal
from unittest.mock import patch

from rest_framework.test import APITestCase

from attendance.models import Attendance
from expenses.models import ExpenseCategory, FinancialAccount, FinancialTransaction
from expenses.services.financial_account_service import get_account_balance
from organization.models import Branch
from salary.models import Salary
from salary.tests import PayrollFixture
from users.models import User


class DashboardAccountingTests(PayrollFixture, APITestCase):
    def main(self, month=1, **params):
        response = self.client.get("/api/dashboard/", {"month": month, "year": 2025, **params})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def finance(self, day=date(2025, 1, 31), period="month", **params):
        with patch("django.utils.timezone.localdate", return_value=day):
            response = self.client.get("/api/finance/dashboard/", {"period": period, **params})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def disburse(self, amount):
        response = self.client.post("/api/advance/", {**self.advance, "amount": amount}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        url = f"/api/advance/{response.data['id']}/"
        self.assertEqual(self.client.post(url + "approve/").status_code, 200)
        with patch("django.utils.timezone.localdate", return_value=date(2024, 12, 20)):
            response = self.client.post(url + "disburse/", self.payment, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def pay(self):
        with patch("django.utils.timezone.localdate", return_value=date(2025, 2, 5)):
            response = self.client.post(f"/api/salary/{Salary.objects.get().pk}/pay/",
                                        self.payment, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_unpaid_payroll_and_dashboard_contract(self):
        before = self.main()
        self.assertEqual(self.generate().status_code, 200)
        main = self.main()
        self.assertEqual(main.keys(), before.keys())
        summary = main["financial_summary"]
        self.assertEqual(summary.keys(), before["financial_summary"].keys())
        self.assertIsInstance(summary["monthly_expenses"], Decimal)
        self.assertEqual(summary["monthly_expenses"], 31000)
        self.assertEqual(summary["operating_profit"], -31000)
        self.assertEqual(summary["operating_result"], -31000)
        self.assertEqual(main["branch_performance"][0]["operating_result"], -31000)
        self.assertEqual(main["expense_breakdown"], [
            {"category_id": 0, "category": "Payroll", "amount": 31000}
        ])
        finance = self.finance()
        self.assertEqual(finance["income_expenses"]["net_income"], -31000)
        self.assertEqual(finance["cash_flow"]["total_outflow"], 0)
        self.assertFalse(FinancialTransaction.objects.exists())
        self.assertEqual(get_account_balance(self.account), 31000)

    def test_earned_cost_across_disbursement_payroll_and_payment_months(self):
        self.disburse(5000)
        Attendance.objects.create(employee=self.employee, date=date(2025, 1, 1),
                                  status="ABSENT", is_paid=False)
        self.assertEqual(self.generate().data["net_salary"], "25000.00")
        self.assertEqual(self.finance()["income_expenses"]["total_expenses"], 30000)
        self.assertEqual(get_account_balance(self.account), 26000)
        self.pay()
        for day, expense, cash in ((date(2024, 12, 31), 0, 5000),
                                   (date(2025, 1, 31), 30000, 0),
                                   (date(2025, 2, 28), 0, 25000)):
            data = self.finance(day)
            self.assertEqual(data["income_expenses"]["total_expenses"], expense)
            self.assertEqual(data["cash_flow"]["total_outflow"], cash)
            self.assertEqual(self.main(day.month, year=day.year)["financial_summary"]["monthly_expenses"], expense)
        self.assertEqual(get_account_balance(self.account), 1000)
        staff = User.objects.create_user("reader", role="STAFF")
        self.branch.users.add(staff)
        self.client.force_authenticate(staff)
        data = self.finance(date(2025, 2, 28), "all")
        self.assertEqual(data["recent_transactions"], [])
        self.assertEqual(data["income_expenses"]["total_expenses"], 30000)
        self.assertEqual(data["cash_flow"]["total_outflow"], 30000)
        self.assertEqual(data["account_balances"][0]["balance"], 1000)

    def test_zero_net_settlement_keeps_full_cost(self):
        self.disburse(31000)
        self.assertEqual(self.generate().data["net_salary"], "0.00")
        self.pay()
        self.assertEqual(FinancialTransaction.objects.count(), 1)
        self.assertEqual(self.main()["financial_summary"]["monthly_expenses"], 31000)
        self.assertEqual(self.finance()["income_expenses"]["total_expenses"], 31000)

    def test_year_to_date_and_annual_chart(self):
        for year, month, gross in ((2024, 12, 100), (2025, 1, 200), (2025, 2, 300)):
            Salary.objects.create(employee=self.employee, year=year, month=month,
                                  salary_type="MONTHLY", gross_salary=gross,
                                  other_deduction=10, net_salary=gross - 10)
        self.assertEqual([r["expenses"] for r in self.main()["yearly_chart"]], [200, 300] + [0] * 10)
        self.assertEqual(self.finance(period="year")["income_expenses"]["total_expenses"], 200)
        self.assertEqual(self.finance(date(2025, 2, 28), "year")["income_expenses"]["total_expenses"], 500)
        self.assertEqual(self.finance(period="all")["income_expenses"]["total_expenses"], 300)

    def test_branch_scope(self):
        self.generate()
        other = Branch.objects.create(company=self.branch.company, name="Other", code="O")
        self.assertEqual(self.main(branch=other.pk)["financial_summary"]["monthly_expenses"], 0)
        self.assertEqual(self.finance(branch=other.pk)["income_expenses"]["total_expenses"], 0)
        for role in ("STAFF", "MANAGER"):
            user = User.objects.create_user(role, role=role)
            other.users.add(user)
            self.client.force_authenticate(user)
            self.assertEqual(self.main()["yearly_chart"][0]["expenses"], 0)
            self.assertEqual(self.main()["expense_breakdown"], [])
            self.assertEqual(self.finance()["income_expenses"]["total_expenses"], 0)
            for url in ("/api/dashboard/", "/api/finance/dashboard/"):
                self.assertEqual(self.client.get(url, {"branch": self.branch.pk}).status_code, 400)
            self.branch.users.add(user)
            self.assertEqual(self.main(branch=self.branch.pk)["branch_performance"][0]["expenses"], 31000)
            self.assertEqual(self.finance(branch=self.branch.pk)["income_expenses"]["total_expenses"], 31000)

    def create_expense(self):
        response = self.client.post("/api/expenses/", {
            "branch": self.branch.pk, "payment_account": self.account.pk,
            "category": ExpenseCategory.objects.create(name="Supplies").pk,
            "expense_date": "2025-01-12", "amount": 1000,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return f"/api/expenses/{response.data['id']}/"

    def test_sequential_corrections_and_unrelated_adjustments(self):
        url = self.create_expense()
        for reference in ("MANUAL", "EXPENSE-999-ADJUSTMENT-999"):
            FinancialTransaction.objects.create(
                branch=self.branch, account=self.account, transaction_type="ADJUSTMENT",
                direction="OUT", amount=30, reference=reference,
                transaction_date=date(2025, 1, 12), created_by=self.admin,
            )
        for update, expected in (({"amount": 1500}, 1500), ({"amount": 700}, 700),
                                 ({"description": "corrected"}, 700)):
            self.assertEqual(self.client.patch(url, update).status_code, 200)
            self.assertEqual(self.main()["financial_summary"]["monthly_expenses"], expected)
            self.assertEqual(self.finance()["income_expenses"]["total_expenses"], expected)
        self.assertEqual(self.finance()["cash_flow"]["net_cash_flow"], -760)
        self.assertEqual(get_account_balance(self.account), 30240)

    def test_account_then_month_change(self):
        url = self.create_expense()
        other = FinancialAccount.objects.create(
            branch=self.branch, name="Cash", account_type="CASH", opening_balance=2000, created_by=self.admin
        )
        self.assertEqual(self.client.patch(url, {"payment_account": other.pk}).status_code, 200)
        self.assertEqual(self.finance()["income_expenses"]["total_expenses"], 1000)
        self.assertEqual(self.client.patch(url, {"expense_date": "2025-02-02"}).status_code, 200)
        for month, expected in ((1, 0), (2, 1000)):
            main = self.main(month)
            self.assertEqual(main["financial_summary"]["monthly_expenses"], expected)
            self.assertEqual(main["yearly_chart"][month - 1]["expenses"], expected)
            finance = self.finance(date(2025, month, 28))
            self.assertEqual(finance["income_expenses"]["total_expenses"], expected)
            self.assertEqual(finance["cash_flow"]["net_cash_flow"], -expected)
        self.assertEqual(get_account_balance(self.account), 31000)
        self.assertEqual(get_account_balance(other), 1000)
