from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework.exceptions import PermissionDenied
from notifications.models import Notification
from .services.expense_adjustment_service import request_expense_adjustment

from organization.models import Branch, Company
from users.models import User
from .services.financial_account_service import get_account_balance
from .models import (
    ExpenseAdjustment,
    DailySales, DailySalesPayment, Expense, ExpenseCategory, FinancialAccount,
    FinancialTransaction,
)


class DeliveryPartnerBranchTests(APITestCase):
    url = "/api/delivery-partners/"

    def setUp(self):
        self.admin = User.objects.create_user("admin", role="ADMIN")
        self.client.force_authenticate(self.admin)
        company = Company.objects.create(name="Test", code="T")
        self.local = Branch.objects.create(company=company, name="Kozhikode", code="K")
        self.other = Branch.objects.create(company=company, name="Kochi", code="C")

    def create_partner(self, branch):
        response = self.client.post(self.url, {"branch": branch.pk, "name": "Local Delivery"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIs(type(response.data["branch"]), int)
        self.assertEqual(response.data["branch"], branch.pk)
        self.assertEqual(response.data["branch_name"], branch.name)
        return response.data

    def test_list_and_detail_match_branches_without_extra_queries(self):
        local = self.create_partner(self.local)
        other = self.create_partner(self.other)
        with self.assertNumQueries(1):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(response.data, [local, other])
        self.assertEqual(self.client.get(f"{self.url}{local['id']}/").data, local)

    def test_updates_use_associated_branch_and_ignore_submitted_name(self):
        partner = self.create_partner(self.local)
        url = f"{self.url}{partner['id']}/"
        response = self.client.put(url, {"branch": self.other.pk, "name": "Delivery"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["branch"], self.other.pk)
        self.assertEqual(response.data["branch_name"], self.other.name)
        response = self.client.patch(url, {"branch_name": "Wrong", "is_active": False}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["is_active"])
        self.assertEqual(response.data["branch_name"], self.other.name)
        self.assertEqual(self.client.get(url).data, response.data)

    def test_configuration_remains_admin_only(self):
        partner = self.create_partner(self.local)
        url = f"{self.url}{partner['id']}/"
        for role in ("MANAGER", "STAFF"):
            user = User.objects.create_user(role, role=role)
            self.local.users.add(user)
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(self.url, {"branch": self.local.pk, "name": "New"}).status_code, 403)
            self.assertEqual(self.client.patch(url, {"branch": self.other.pk}).status_code, 403)
        self.client.force_authenticate(User.objects.create_user("root", role="STAFF", is_superuser=True))
        self.assertEqual(self.client.get(url).data, partner)


class ExpenseWorkflowTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user("admin", role="ADMIN")
        self.client.force_authenticate(self.admin)
        company = Company.objects.create(name="Test", code="T")
        self.branch = Branch.objects.create(company=company, name="Local", code="L")
        self.account = FinancialAccount.objects.create(
            branch=self.branch, name="Cash", account_type="CASH", opening_balance=500, created_by=self.admin
        )
        self.today = timezone.localdate()
        self.payload = {
            "branch": self.branch.pk, "payment_account": self.account.pk,
            "category": ExpenseCategory.objects.create(name="Supplies").pk,
            "amount": "100.00", "expense_date": self.today.isoformat(),
        }
        response = self.client.post("/api/expenses/", self.payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.pk = response.data["id"]

    def adjustment_data(self):
        return {
            "expense": self.pk, "new_amount": "90.00", "new_payment_account": self.account.pk,
            "new_category": self.payload["category"], "new_expense_date": self.today.isoformat(),
            "reason": "Correction",
        }

    def test_adjustment_scope_and_no_disclosure(self):
        other = Branch.objects.create(company=self.branch.company, name="Other", code="O")
        before = list(FinancialTransaction.objects.values())
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            for role in ("STAFF", "MANAGER"):
                user = User.objects.create_user(role, role=role)
                self.client.force_authenticate(user)
                for assignment in ([], [other]):
                    user.branches.set(assignment)
                    result = self.client.post("/api/expense-adjustments/", self.adjustment_data(), format="json")
                    self.assertEqual(result.status_code, 400)
                    self.assertEqual(set(result.data), {"expense", "new_payment_account"})
                    self.assertNotIn("100.00", str(result.data))
            user.branches.add(self.branch)
            self.branch.is_active = False
            self.branch.save(update_fields=["is_active"])
            self.assertEqual(self.client.post("/api/expense-adjustments/", self.adjustment_data()).status_code, 400)
        self.assertEqual(callbacks, [])
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(ExpenseAdjustment.objects.exists())
        self.assertEqual(list(FinancialTransaction.objects.values()), before)
        self.assertEqual(get_account_balance(self.account), 400)

    def test_adjustment_account_and_service_access(self):
        other = Branch.objects.create(company=self.branch.company, name="Other", code="O")
        remote = FinancialAccount.objects.create(
            branch=other, name="Cash", account_type="CASH", created_by=self.admin,
        )
        staff = User.objects.create_user("staff")
        staff.branches.add(self.branch)
        self.client.force_authenticate(staff)
        data = dict(self.adjustment_data(), new_payment_account=remote.pk)
        with self.assertRaises(PermissionDenied):
            request_expense_adjustment(
                expense=Expense.objects.get(pk=self.pk), new_amount=90, new_payment_account=remote,
                new_expense_date=self.today, new_category=ExpenseCategory.objects.get(),
                new_description="", reason="Correction", requested_by=staff,
            )
        response = self.client.post("/api/expense-adjustments/", data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data), {"new_payment_account"})
        staff.branches.add(other)
        self.assertEqual(self.client.post("/api/expense-adjustments/", data).status_code, 400)
        self.assertFalse(ExpenseAdjustment.objects.exists())

    def test_authorized_adjustment_decisions(self):
        url = "/api/expense-adjustments/"
        staff = User.objects.create_user("staff")
        manager = User.objects.create_user("manager", role="MANAGER")
        self.branch.users.add(staff, manager)
        for actor, approver, decision in ((staff, manager, "reject"), (manager, self.admin, "approve")):
            self.client.force_authenticate(actor)
            result = self.client.post(url, self.adjustment_data())
            self.assertEqual(result.status_code, 201, result.data)
            self.client.force_authenticate(approver)
            response = self.client.post(
                f"{url}{result.data['id']}/{decision}/",
                {"rejection_reason": "Check again"} if decision == "reject" else {},
            )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(get_account_balance(self.account), 400 if decision == "reject" else 410)

    def test_account_creation_requires_valid_opening_fields(self):
        payload = dict(branch=self.branch.pk, name="Bank", account_type="BANK",
                       account_purpose="GENERAL", opening_balance="10.00", opening_balance_date=self.today.isoformat())
        for key in ("opening_balance_date", "account_purpose", "opening_balance"):
            invalid = payload.copy()
            invalid.pop(key)
            r = self.client.post("/api/accounts/", invalid, format="json")
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json(), {key: ["This field is required."]})
        for day in (None, "2026-02-30"):
            r = self.client.post("/api/accounts/", dict(payload, opening_balance_date=day), format="json")
            self.assertEqual(r.status_code, 400)
            self.assertIn("opening_balance_date", r.data)
        self.assertEqual(FinancialAccount.objects.count(), 1)
        self.assertEqual(FinancialTransaction.objects.count(), 1)
        r = self.client.post("/api/accounts/", payload, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(get_account_balance(FinancialAccount.objects.get(pk=r.data["id"])), 10)
        self.assertEqual(self.client.patch(f"/api/accounts/{r.data['id']}/", {"name": "Bank 2"}).status_code, 200)

    def test_payment_list_and_dashboards(self):
        payment = FinancialTransaction.objects.get(reference=f"EXPENSE-{self.pk}")
        self.assertEqual(payment.transaction_type, "EXPENSE")
        self.assertEqual(payment.direction, "OUT")
        self.assertEqual(payment.amount, Decimal("100.00"))
        self.assertEqual(payment.transaction_date, self.today)
        self.assertEqual(payment.account_id, self.account.pk)
        self.assertEqual(payment.branch_id, self.branch.pk)
        rows = self.client.get("/api/expenses/").data["results"]
        self.assertEqual([row["id"] for row in rows], [self.pk])
        for day, expected in ((self.today, 100), (self.today.replace(day=1) - timedelta(days=1), 0)):
            response = self.client.get("/api/dashboard/", {
                "branch": self.branch.pk, "month": day.month, "year": day.year,
            })
            self.assertEqual(response.data["financial_summary"]["monthly_expenses"], expected)
        finance = self.client.get("/api/finance/dashboard/", {"period": "today"})
        self.assertEqual(finance.data["income_expenses"]["total_expenses"], 100)

    def test_paid_expense_cannot_be_deleted(self):
        with patch.object(Expense, "delete") as delete:
            response = self.client.delete(f"/api/expenses/{self.pk}/")
            delete.assert_not_called()
        self.assertEqual(response.status_code, 400)
        self.assertTrue(FinancialTransaction.objects.filter(reference=f"EXPENSE-{self.pk}").exists())

    def test_expense_access_requires_assigned_branch(self):
        staff = User.objects.create_user("staff")
        self.client.force_authenticate(staff)
        self.assertEqual(self.client.get("/api/expenses/").data["count"], 0)
        self.assertEqual(self.client.get(f"/api/expenses/{self.pk}/").status_code, 404)
        self.branch.users.add(staff)
        self.assertEqual(self.client.get("/api/expenses/").data["count"], 1)

    def test_latest_expense_first_on_same_date(self):
        second = self.client.post("/api/expenses/", self.payload, format="json")
        first_page = self.client.get("/api/expenses/", {"page_size": 1})
        self.assertEqual(first_page.data["results"][0]["id"], second.data["id"])


    def test_update_metadata_amount_and_retries(self):
        url = f"/api/expenses/{self.pk}/"
        response = self.client.patch(url, {"description": "Office supplies"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["description"], "Office supplies")
        self.assertEqual(FinancialTransaction.objects.count(), 1)
        for amount in (150, 80, 80):
            response = self.client.put(url, {**self.payload, "amount": amount}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(Decimal(response.data["amount"]), amount)
            self.assertEqual(get_account_balance(self.account), 500 - amount)
        self.assertEqual(list(FinancialTransaction.objects.order_by("pk").values_list(
            "direction", "amount")), [("OUT", 100), ("OUT", 50), ("IN", 70)])

    def test_update_account_and_date(self):
        other = FinancialAccount.objects.create(
            branch=self.branch, name="Bank", account_type="BANK", opening_balance=200, created_by=self.admin
        )
        url = f"/api/expenses/{self.pk}/"
        response = self.client.patch(url, {"payment_account": other.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["payment_account"], other.pk)
        self.assertEqual(get_account_balance(self.account), 500)
        self.assertEqual(get_account_balance(other), 100)
        yesterday = self.today - timedelta(days=1)
        response = self.client.patch(url, {"expense_date": yesterday.isoformat()})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["expense_date"], yesterday.isoformat())
        self.assertEqual(get_account_balance(other), 100)
        self.assertEqual(list(FinancialTransaction.objects.filter(account=other).order_by("pk")
                              .values_list("direction", "transaction_date")),
                         [("OUT", self.today), ("IN", self.today), ("OUT", yesterday)])

    def test_update_insufficient_funds_and_rollback(self):
        url = f"/api/expenses/{self.pk}/"
        empty = FinancialAccount.objects.create(
            branch=self.branch, name="Empty", account_type="BANK", opening_balance=0, created_by=self.admin
        )
        for data in ({"amount": 501}, {"payment_account": empty.pk}):
            response = self.client.patch(url, data)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn("Insufficient", str(response.data))
        with patch("expenses.views.log_activity", side_effect=RuntimeError("audit failed")):
            with self.assertRaises(RuntimeError):
                self.client.patch(url, {"amount": 200})
        self.assertEqual(Expense.objects.get(pk=self.pk).amount, 100)
        self.assertEqual(get_account_balance(self.account), 400)
        self.assertEqual(FinancialTransaction.objects.count(), 1)
        self.assertFalse(ExpenseAdjustment.objects.exists())

    def test_update_requires_branch_and_approval_permission(self):
        url = f"/api/expenses/{self.pk}/"
        manager = User.objects.create_user("manager", role="MANAGER")
        staff = User.objects.create_user("staff", role="STAFF")
        self.branch.users.add(staff)
        self.client.force_authenticate(staff)
        self.assertEqual(self.client.patch(url, {"amount": 120}).status_code, 403)
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.patch(url, {"amount": 120}).status_code, 404)
        self.branch.users.add(manager)
        self.assertEqual(self.client.patch(url, {"amount": 120}).status_code, 200)
        self.assertEqual(get_account_balance(self.account), 380)
        remote = Branch.objects.create(company=self.branch.company, name="Remote", code="R")
        account = FinancialAccount.objects.create(
            branch=remote, name="Cash", account_type="CASH", opening_balance=500, created_by=self.admin
        )
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.patch(url, {"branch": remote.pk, "payment_account": account.pk}).status_code, 400)
        self.assertEqual(FinancialTransaction.objects.count(), 2)

    def test_payroll_visibility_filters_history_and_cash_flow(self):
        staff = User.objects.create_user("staff", role="STAFF")
        manager = User.objects.create_user("manager", role="MANAGER")
        self.branch.users.add(staff)
        payroll = []
        for kind in ("SALARY_PAYMENT", "ADVANCE_DISBURSEMENT"):
            payroll.append(FinancialTransaction.objects.create(
                branch=self.branch, account=self.account, transaction_type=kind, direction="OUT",
                amount=25, transaction_date=self.today, reference=kind, created_by=self.admin
            ))
        history = f"/api/accounts/{self.account.pk}/transactions/"
        dashboard = "/api/finance/dashboard/?period=today"
        self.client.force_authenticate(staff)
        for url in ("/api/transactions/", history):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([row["transaction_type"] for row in response.data], ["EXPENSE"])
        for item in payroll:
            self.assertEqual(self.client.get("/api/transactions/", {
                "account": self.account.pk, "transaction_type": item.transaction_type, "direction": "OUT",
            }).data, [])
            self.assertEqual(self.client.get(f"/api/transactions/{item.pk}/").status_code, 404)
        data = self.client.get(dashboard).data
        self.assertEqual([row["transaction_type"] for row in data["recent_transactions"]], ["EXPENSE"])
        self.assertEqual(data["cash_flow"]["total_outflow"], 150)
        self.assertEqual(data["account_balances"][0]["balance"], 350)
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.get("/api/transactions/").data, [])
        self.assertEqual(self.client.get(history).status_code, 404)
        self.assertEqual(self.client.get(f"/api/transactions/{payroll[0].pk}/").status_code, 404)
        self.branch.users.add(manager)
        for user in (manager, self.admin):
            self.client.force_authenticate(user)
            self.assertEqual(len(self.client.get(history).data), 3)
            self.assertEqual(len(self.client.get(dashboard).data["recent_transactions"]), 3)
            for item in payroll:
                self.assertEqual(self.client.get(f"/api/transactions/{item.pk}/").status_code, 200)


class UpiPaymentTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user("finance", role="ADMIN")
        self.client.force_authenticate(self.admin)
        company = Company.objects.create(name="Test", code="T")
        self.branch = Branch.objects.create(company=company, name="Local", code="L")
        self.petty = FinancialAccount.objects.create(
            branch=self.branch, name="Petty", account_type="PETTY_CASH",
            account_purpose="CASH", created_by=self.admin,
        )
        self.upi = FinancialAccount.objects.create(
            branch=self.branch, name="UPI", account_type="UPI",
            account_purpose="UPI", created_by=self.admin,
        )
        self.sale = DailySales.objects.create(
            branch=self.branch, business_date=timezone.localdate(),
            total_gross=150, created_by=self.admin,
        )
        DailySalesPayment.objects.create(daily_sales=self.sale, payment_method="UPI", amount=150)
        self.post_url = f"/api/daily-sales/{self.sale.pk}/post/"

    def balance(self, account):
        return self.client.get(f"/api/accounts/{account.pk}/balance/").data["balance"]

    def test_upi_revenue_and_expense_affect_only_upi(self):
        self.assertEqual(self.client.post(self.post_url).status_code, 200)
        self.assertEqual(self.balance(self.upi), 150)
        response = self.client.post("/api/expenses/", {
            "branch": self.branch.pk, "category": ExpenseCategory.objects.create(name="Tea").pk,
            "payment_account": self.upi.pk, "amount": "100.00",
            "expense_date": self.sale.business_date.isoformat(),
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.balance(self.upi), 50)
        self.assertEqual(self.balance(self.petty), 0)

    def test_wrong_account_type_cannot_capture_upi_sale(self):
        FinancialAccount.objects.filter(pk=self.petty.pk).update(account_purpose="UPI")
        self.assertEqual(self.client.post(self.post_url).status_code, 200)
        self.assertEqual(FinancialTransaction.objects.get().account_id, self.upi.pk)

    def test_no_valid_upi_account_keeps_sale_unposted(self):
        FinancialAccount.objects.filter(pk=self.petty.pk).update(account_purpose="UPI")
        FinancialAccount.objects.filter(pk=self.upi.pk).update(is_active=False)
        self.assertEqual(self.client.post(self.post_url).status_code, 400)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, DailySales.Status.DRAFT)
        self.assertFalse(FinancialTransaction.objects.exists())
