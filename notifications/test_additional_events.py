from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from advance.models import Advance
from expenses.models import FinancialTransaction
from inventory.models import Product, StockBalance, StockUsage, Supplier
from inventory.services.usage_service import process_usage
from organization.models import Branch
from salary.models import Salary
from salary.tests import PayrollFixture
from users.models import User
from .models import Notification


class CommittedNotificationTests(PayrollFixture, TransactionTestCase):
    day = "2025-01-01"

    def setUp(self):
        super().setUp()
        self.manager = User.objects.create_user("manager", role="MANAGER")
        self.staff = User.objects.create_user("staff", role="STAFF")
        self.root = User.objects.create_user("root", role="STAFF", is_superuser=True)
        self.inactive = User.objects.create_user("inactive", role="ADMIN", is_active=False)
        self.branch.users.add(self.manager, self.staff)
        self.other = Branch.objects.create(company=self.branch.company, name="Other", code="O")
        self.product = Product.objects.create(name="Rice", unit="KG", minimum_stock=10)
        self.supplier = Supplier.objects.create(name="Shop")
        self.key = 0

    def movement(self, path, amount, branch=None, product=None, status=201):
        self.key += 1
        product = product or self.product
        data = {"branch": (branch or self.branch).pk}
        if path == "purchases":
            data.update(supplier=self.supplier.pk, purchase_date=self.day,
                        items=[{"product": product.pk, "quantity": amount, "total_price": 100}])
        elif path == "usages":
            data.update(product=product.pk, quantity=amount, usage_date=self.day)
        else:
            data.update(product=product.pk, quantity=abs(amount), adjustment_date=self.day,
                        adjustment_type="INCREASE" if amount > 0 else "DECREASE", reason="Stock count")
        response = self.client.post(f"/api/{path}/", data, format="json", HTTP_IDEMPOTENCY_KEY=str(self.key))
        self.assertEqual(response.status_code, status, response.data)

    def alerts(self):
        return Notification.objects.filter(notification_type="ALERT", module="INVENTORY")

    def test_stock_transitions_and_replenishment(self):
        self.movement("purchases", 15)
        self.assertFalse(self.alerts().exists())
        self.movement("usages", 5)
        self.assertCountEqual(self.alerts().values_list("recipient_id", flat=True), [self.admin.pk, self.root.pk])
        self.movement("usages", 2)
        self.movement("purchases", 1)
        self.assertEqual(self.alerts().count(), 2)
        self.movement("stock-adjustments", -9)
        self.movement("purchases", 3)
        self.movement("stock-adjustments", 10)
        self.movement("usages", 13)
        rows = self.alerts().filter(recipient=self.admin).order_by("pk")
        self.assertEqual(list(rows.values_list("title", flat=True)), [
            "Low Stock Alert", "Out of Stock Alert", "Low Stock Alert", "Out of Stock Alert",
        ])
        self.assertIn("10.00 KG", rows[0].message)
        self.assertIn("Rice", rows[0].message)
        self.assertIn("Local", rows[0].message)
        self.assertEqual(self.client.get("/api/stock/").data[0]["status"], "OUT_OF_STOCK")
        self.assertEqual(self.client.get("/api/stock/low-stock/").status_code, 200)
        self.assertEqual(self.alerts().count(), 8)

    def test_independent_products_branches_and_reentry(self):
        flour = Product.objects.create(name="Flour", unit="KG", minimum_stock=5)
        self.movement("purchases", 5)
        self.movement("purchases", 5, branch=self.other)
        self.movement("purchases", 3, product=flour)
        self.movement("stock-adjustments", 10)
        self.movement("stock-adjustments", -6)
        rows = self.alerts().filter(recipient=self.admin)
        self.assertEqual(rows.filter(object_id=self.product.pk).count(), 3)
        self.assertEqual(rows.filter(object_id=flour.pk).count(), 1)
        self.assertEqual(rows.filter(message__contains="Other").count(), 1)

    def test_inactive_branch_and_product(self):
        for branch, product in ((self.other, self.product), (self.branch, self.product)):
            if branch == self.other:
                branch.is_active = False
                branch.save()
            else:
                product.is_active = False
                product.save()
            StockBalance.objects.create(branch=branch, product=product, quantity=12)
            usage = StockUsage.objects.create(branch=branch, product=product, quantity=3,
                                              usage_date=self.day, created_by=self.admin)
            process_usage(usage)
        self.assertFalse(self.alerts().exists())

    def test_stock_failure_and_rollback(self):
        self.movement("purchases", 12)
        self.movement("usages", 13, status=400)
        with transaction.atomic():
            self.movement("usages", 2)
            self.assertFalse(self.alerts().exists())
            transaction.set_rollback(True)
        self.assertEqual(StockBalance.objects.get().quantity, 12)
        self.assertFalse(self.alerts().exists())

    def race(self, operation):
        barrier = Barrier(2)

        def run(i):
            try:
                client = APIClient()
                client.force_authenticate(self.admin)
                barrier.wait(timeout=10)
                return operation(client, i).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, range(2)))

    @skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
    def test_concurrent_stock_transition(self):
        self.movement("purchases", 11)
        def use(client, i):
            return client.post("/api/usages/", {
                "product": self.product.pk, "branch": self.branch.pk, "quantity": 2, "usage_date": self.day,
            }, format="json", HTTP_IDEMPOTENCY_KEY=f"use-{i}")
        self.assertEqual(self.race(use), [201, 201])
        self.assertEqual(StockBalance.objects.get().quantity, 7)
        self.assertEqual(self.alerts().filter(recipient=self.admin).count(), 1)

    def request_advance(self, requester, decision="approve"):
        self.client.force_authenticate(requester)
        response = self.client.post("/api/advance/", self.advance, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.client.force_authenticate(self.admin)
        url = f"/api/advance/{response.data['id']}/"
        self.assertEqual(self.client.post(url + decision + "/").status_code, 200)
        return url + "disburse/"

    def disbursed(self):
        return Notification.objects.filter(title="Advance Disbursed")

    def test_disbursement_and_recovery(self):
        url = self.request_advance(self.staff)
        self.assertFalse(self.disbursed().exists())
        self.assertTrue(Notification.objects.filter(title="Advance Approved", recipient=self.staff).exists())
        self.assertEqual(self.client.post(url, self.payment).status_code, 200)
        self.assertEqual(self.client.post(url, self.payment).status_code, 400)
        self.assertCountEqual(self.disbursed().values_list("recipient_id", flat=True),
                              [self.admin.pk, self.root.pk, self.staff.pk])
        notice = self.disbursed().get(recipient=self.staff)
        self.assertEqual(notice.object_id, Advance.objects.get().pk)
        self.assertIn(str(FinancialTransaction.objects.get().transaction_date), notice.message)
        self.assertNotIn(self.account.name, notice.message)
        self.assertEqual(self.generate().data["advance_deduction"], "500.00")
        self.assertEqual(FinancialTransaction.objects.count(), 1)

    def test_rejected_unauthorized_failed_and_rolled_back_disbursements(self):
        rejected = self.request_advance(self.staff, "reject")
        self.assertEqual(self.client.post(rejected, self.payment).status_code, 400)
        url = self.request_advance(self.staff)
        self.client.force_authenticate(self.manager)
        self.assertEqual(self.client.post(url, self.payment).status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(url, {}).status_code, 400)
        with transaction.atomic():
            self.assertEqual(self.client.post(url, self.payment).status_code, 200)
            self.assertFalse(self.disbursed().exists())
            transaction.set_rollback(True)
        self.assertFalse(self.disbursed().exists())
        self.assertFalse(FinancialTransaction.objects.exists())
        self.staff.is_active = False
        self.staff.save()
        self.assertEqual(self.client.post(url, self.payment).status_code, 200)
        self.assertFalse(self.disbursed().filter(recipient=self.staff).exists())

    @skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
    def test_concurrent_admin_disbursement(self):
        url = self.request_advance(self.admin)
        self.assertCountEqual(self.race(lambda c, i: c.post(url, self.payment)), [200, 400])
        self.assertCountEqual(self.disbursed().values_list("recipient_id", flat=True),
                              [self.admin.pk, self.root.pk])

    def test_payslip_responses_and_failure(self):
        salary = self.generate().data
        url = f"/api/salary/{salary['id']}/payslip/"
        notices = Notification.objects.filter(title="Payslip Downloaded")
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_authenticate(User.objects.create_user("outside", role="MANAGER"))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_authenticate(self.manager)
        self.assertEqual(self.client.get("/api/salary/999999/payslip/").status_code, 404)
        with patch("salary.views.generate_payslip_pdf", side_effect=RuntimeError("PDF failed")):
            with self.assertRaises(RuntimeError):
                self.client.get(url)
        self.assertFalse(notices.exists())
        for _ in range(2):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/pdf")
            self.assertIn("payslip_Sam_1_2025.pdf", response["Content-Disposition"])
            self.assertTrue(b"".join(response.streaming_content).startswith(b"%PDF"))
        self.assertCountEqual(notices.values_list("recipient_id", flat=True), [self.admin.pk, self.root.pk] * 2)
        self.assertIn("manager", notices.first().message)
        self.assertNotIn("31000", notices.first().message)
        with patch("notifications.services.notification_service._create_notifications",
                   side_effect=RuntimeError("delivery failed")), self.assertLogs("django.db.backends", "ERROR"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            response.close()
        self.assertEqual(Salary.objects.get().status, "PENDING")
        self.assertFalse(FinancialTransaction.objects.exists())

    def test_personal_inbox(self):
        self.movement("purchases", 5)
        url = self.request_advance(self.staff)
        self.client.post(url, self.payment)
        inbox = "/api/notifications/"
        alert = self.client.get(inbox, {"notification_type": "ALERT", "page_size": 1}).data
        self.assertEqual(alert["count"], 1)
        pk = alert["results"][0]["id"]
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get(f"{inbox}{pk}/").status_code, 404)
        self.assertEqual(self.client.get(inbox, {"notification_type": "ALERT"}).data["count"], 0)
        info = self.client.get(inbox, {"module": "ADVANCE", "notification_type": "INFO"}).data
        self.assertEqual({r["title"] for r in info["results"]}, {"Advance Approved", "Advance Disbursed"})
        self.assertEqual(self.client.get(inbox + "unread-count/").data["unread_count"], 2)
        self.assertEqual(self.client.post(f"{inbox}{info['results'][0]['id']}/mark-read/").status_code, 200)
        self.assertEqual(self.client.post(inbox + "mark-all-read/").data["updated_count"], 1)
        self.assertEqual(self.client.get(inbox + "unread-count/").data["unread_count"], 0)
