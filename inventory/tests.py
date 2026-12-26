from datetime import timedelta

from django.utils import timezone
from rest_framework.test import APITestCase

from expenses.models import FinancialAccount, FinancialTransaction, SupplierPayable
from expenses.models import SupplierPayment
from expenses.services.financial_account_service import get_account_balance
from notifications.models import Notification
from .models import IdempotencyRecord, StockUsage
from organization.models import Branch, Company
from users.models import User
from .models import Product, Purchase, StockBalance, StockLedger, Supplier


class SupplierPaginationTests(APITestCase):
    def test_supplier_pages_follow_primary_key_order(self):
        self.client.force_authenticate(User.objects.create_user("reader", role="STAFF"))
        expected = [
            Supplier.objects.create(name=f"Supplier {pk}", pk=pk, is_active=pk <= 10).pk
            for pk in range(31, 0, -1)
        ]
        expected.sort()
        url = "/api/suppliers/"
        self.assertEqual(len(self.client.get(url).data["results"]), 20)
        for _ in range(2):
            ids = []
            for page, size in enumerate((10, 10, 10, 1), start=1):
                response = self.client.get(url, {"page": page, "page_size": 10})
                self.assertEqual(response.status_code, 200)
                data = response.data
                self.assertEqual(set(data), {"count", "next", "previous", "results"})
                self.assertEqual(data["count"], 31)
                self.assertEqual(len(data["results"]), size)
                self.assertEqual(data["next"] is None, page == 4)
                self.assertEqual(data["previous"] is None, page == 1)
                self.assertEqual(set(data["results"][0]), {
                    "id", "name", "phone", "email", "address", "is_active", "created_at", "updated_at",
                })
                ids.extend(row["id"] for row in data["results"])
            self.assertEqual(ids, expected)


class PurchaseRecordTests(APITestCase):
    url = "/api/purchases/"

    def setUp(self):
        self.admin = User.objects.create_user("admin", role="ADMIN")
        self.client.force_authenticate(self.admin)
        company = Company.objects.create(name="Test", code="T")
        self.branch = Branch.objects.create(company=company, name="Local", code="L")
        self.supplier = Supplier.objects.create(name="Supplier")
        self.product = Product.objects.create(name="Rice", unit="KG")
        self.account = FinancialAccount.objects.create(
            branch=self.branch, name="Cash", account_type="CASH", opening_balance=500, created_by=self.admin,
        )

    def purchase(self, key, amount=None):
        payload = {
            "branch": self.branch.pk, "supplier": self.supplier.pk,
            "purchase_date": timezone.localdate().isoformat(),
            "items": [{"product": self.product.pk, "quantity": "2", "total_price": "100.00"}],
        }
        if amount:
            payload["initial_payment"] = {"amount": amount, "payment_account": self.account.pk}
        response = self.client.post(self.url, payload, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_posted_supplier_payments_immutable_for_both_creation_paths(self):
        self.purchase("partial", "20.00")
        payable = SupplierPayable.objects.get()
        url = "/api/supplier-payments/"
        data = dict(payable=payable.pk, amount="20.00", payment_account=self.account.pk,
                    payment_date=timezone.localdate().isoformat())
        result = self.client.post(url, data, format="json", HTTP_IDEMPOTENCY_KEY="second")
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(self.client.get(url).data["count"], 2)

        def snapshot():
            return (
                list(SupplierPayment.objects.order_by("pk").values()),
                list(FinancialTransaction.objects.order_by("pk").values()),
                SupplierPayable.objects.values().get(), Purchase.objects.values().get(),
                get_account_balance(self.account),
            )

        before = snapshot()
        self.assertEqual(before[2]["outstanding_amount"], 60)
        self.assertEqual(before[-1], 460)
        for payment in SupplierPayment.objects.all():
            path = f"{url}{payment.pk}/"
            self.assertEqual(self.client.get(path).status_code, 200)
            for method, body in (("put", dict(data, amount="10.00")), ("patch", {"amount": "10.00"}), ("delete", {})):
                response = getattr(self.client, method)(path, body, format="json")
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response.json(), {
                    "detail": "Posted supplier payments cannot be directly modified or deleted.",
                })
                self.assertEqual(snapshot(), before)

    def test_supplier_payment_branch_isolation(self):
        self.purchase("initial", "20.00")
        path = f"/api/supplier-payments/{SupplierPayment.objects.get().pk}/"
        user = User.objects.create_user("staff")
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.patch(path, {"amount": 10}).status_code, 404)
        user.branches.add(self.branch)
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.delete(path).status_code, 405)
        self.assertEqual(get_account_balance(self.account), 480)

    def test_credit_retry_stock_and_supplier_history(self):
        row = self.purchase("credit")
        self.assertEqual(self.purchase("credit")["id"], row["id"])
        self.assertEqual(row["payment_status"], "CREDIT")
        self.assertEqual(Purchase.objects.count(), 1)
        payable = SupplierPayable.objects.get(purchase_id=row["id"])
        self.assertEqual(payable.status, "OPEN")
        self.assertEqual(payable.outstanding_amount, 100)
        self.assertEqual(payable.paid_amount, 0)
        self.assertFalse(FinancialTransaction.objects.exists())
        self.assertEqual(StockBalance.objects.get().quantity, 2)
        self.assertEqual(StockLedger.objects.get().reference_id, row["id"])
        history = self.client.get(f"/api/suppliers/{self.supplier.pk}/purchases/")
        self.assertEqual(history.data["results"][0]["purchase"], row["id"])

    def test_recent_credit_visible_on_first_page(self):
        paid = self.purchase("paid", "100.00")
        credit = self.purchase("credit")
        for page, expected in ((1, credit), (2, paid)):
            response = self.client.get(self.url, {"page_size": 1, "page": page})
            self.assertEqual(response.data["results"][0]["id"], expected["id"])

    def test_initial_payment_status_matches_saved_purchase(self):
        for amount, status in (("25.00", "PARTIAL"), ("100.00", "PAID")):
            with self.subTest(status=status):
                row = self.purchase(status, amount)
                saved = Purchase.objects.get(pk=row["id"])
                self.assertEqual(saved.payment_status, status)
                self.assertEqual(row["payment_status"], saved.payment_status)

    def test_credit_visibility_by_branch(self):
        credit = self.purchase("credit")
        staff = User.objects.create_user("staff")
        self.client.force_authenticate(staff)
        self.assertEqual(self.client.get(self.url).data["count"], 0)
        self.branch.users.add(staff)
        self.assertEqual(self.client.get(self.url).data["results"][0]["id"], credit["id"])


class BranchStockTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user("admin", role="ADMIN")
        self.client.force_authenticate(self.admin)
        company = Company.objects.create(name="Test", code="T")
        self.a, self.b, self.c, self.empty = [
            Branch.objects.create(company=company, name=code, code=code) for code in "ABCD"
        ]
        self.product = Product.objects.create(name="Rice", unit="KG", minimum_stock=12)
        self.supplier = Supplier.objects.create(name="Supplier")
        self.day = timezone.localdate().isoformat()
        for branch, quantity in ((self.a, 10), (self.b, 20), (self.c, 70)):
            self.buy(branch, quantity)

    def post(self, path, branch, **data):
        response = self.client.post(
            f"/api/{path}/", {"branch": branch.pk, **data}, format="json",
            HTTP_IDEMPOTENCY_KEY=f"{path}-{branch.pk}",
        )
        self.assertEqual(response.status_code, 201, response.data)

    def buy(self, branch, quantity):
        self.post("purchases", branch, supplier=self.supplier.pk, purchase_date=self.day,
                  items=[{"product": self.product.pk, "quantity": quantity, "total_price": 100}])

    def use(self, branch):
        self.post("usages", branch, product=self.product.pk, quantity=2, usage_date=self.day)

    def adjust(self, branch):
        self.post("stock-adjustments", branch, product=self.product.pk, quantity=1,
                  adjustment_type="INCREASE", adjustment_date=self.day, reason="Count correction")

    def login_as(self, role, *branches):
        user = User.objects.create_user(role, role=role)
        user.branches.add(*branches)
        self.client.force_authenticate(user)
        return user

    def get(self, path, **params):
        response = self.client.get(f"/api/{path}/", params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_usage_without_balance_rolls_back(self):
        ledger_count = StockLedger.objects.count()
        notices = Notification.objects.count()
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            response = self.client.post("/api/usages/", {
                "branch": self.empty.pk, "product": self.product.pk, "quantity": 1, "usage_date": self.day,
            }, format="json", HTTP_IDEMPOTENCY_KEY="empty")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), ["Insufficient stock. Available stock: 0.00"])
        self.assertEqual(callbacks, [])
        self.assertFalse(StockUsage.objects.exists())
        self.assertFalse(StockBalance.objects.filter(branch=self.empty).exists())
        self.assertFalse(IdempotencyRecord.objects.filter(key="empty").exists())
        self.assertEqual(StockLedger.objects.count(), ledger_count)
        self.assertEqual(Notification.objects.count(), notices)
        self.assertFalse(FinancialTransaction.objects.exists())

    def test_usage_stable_date_and_pk_pagination(self):
        today = timezone.localdate()
        rows = [StockUsage.objects.create(branch=branch, product=self.product, quantity=1,
                                         usage_date=today - timedelta(days=days))
                for branch, days in ((self.a, 0), (self.a, 0), (self.a, 1), (self.b, 0), (self.c, 0))]
        self.login_as("STAFF", self.a, self.b)
        self.assertEqual(self.get("usages")["count"], 4)
        for _ in range(2):
            ids = []
            for page in (1, 2):
                data = self.get("usages", branch=self.a.pk, page=page, page_size=2)
                self.assertEqual(set(data), {"count", "next", "previous", "results"})
                self.assertEqual(data["count"], 3)
                ids.extend(row["id"] for row in data["results"])
            self.assertEqual(ids, [rows[1].pk, rows[0].pk, rows[2].pk])

    def test_admin_live_stock_and_response_fields(self):
        self.assertEqual(self.get("stock"), [{
            "product": self.product.pk, "product_name": "Rice", "unit": "KG",
            "current_stock": "100.00", "minimum_stock": "12.00", "status": "GOOD",
        }])
        self.assertEqual(self.get("stock", branch=self.a.pk, search="Rice",
                                  status="LOW_STOCK")[0]["current_stock"], "10.00")
        self.assertEqual(self.get("stock/ledger")["count"], 3)

    def test_single_and_multiple_assignments(self):
        for role in ("MANAGER", "STAFF"):
            user = self.login_as(role, self.a)
            self.assertEqual(self.get("stock")[0]["current_stock"], "10.00")
            self.assertEqual(self.get("stock/ledger")["count"], 1)
            user.branches.add(self.b)
            self.assertEqual(self.get("stock")[0]["current_stock"], "30.00")
            self.assertEqual(self.get("stock", branch=self.b.pk)[0]["current_stock"], "20.00")
            for path in ("stock", "stock/ledger", "stock/low-stock"):
                response = self.client.get(f"/api/{path}/", {"branch": self.c.pk})
                self.assertEqual(response.status_code, 403)

    def test_unassigned_users(self):
        for role in ("MANAGER", "STAFF"):
            self.login_as(role)
            self.assertEqual(self.get("stock"), [])
            self.assertEqual(self.get("stock/low-stock"), [])
            self.assertEqual(self.get("stock/ledger", product=self.product.pk),
                             {"count": 0, "next": None, "previous": None, "results": []})

    def test_ledger_scope_before_pagination(self):
        for role in ("MANAGER", "STAFF"):
            self.login_as(role, self.a, self.b)
            seen = []
            for page in (1, 2):
                data = self.get("stock/ledger", page=page, page_size=1, product=self.product.pk,
                                start_date=self.day, end_date=self.day, movement_type="purchase")
                self.assertEqual(set(data), {"count", "next", "previous", "results"})
                self.assertEqual(data["count"], 2)
                self.assertEqual(len(data["results"]), 1)
                seen.append(data["results"][0]["branch"])
            self.assertCountEqual(seen, [self.a.pk, self.b.pk])
            self.assertEqual(self.get("stock/ledger", branch=self.b.pk)["count"], 1)

    def test_immediate_stock_after_each_movement(self):
        for operation, amount, total in (
            (None, "0.00", "100.00"), (lambda b: self.buy(b, 10), "10.00", "110.00"),
            (self.use, "8.00", "108.00"), (self.adjust, "9.00", "109.00"),
        ):
            if operation:
                operation(self.empty)
            self.assertEqual(self.get("stock", branch=self.empty.pk)[0]["current_stock"], amount)
            self.assertEqual(self.get("stock")[0]["current_stock"], total)

    def test_low_stock_without_balances_and_with_search(self):
        rows = self.get("stock/low-stock")
        self.assertCountEqual([row["branch"] for row in rows], [self.a.pk, self.empty.pk])
        self.login_as("STAFF", self.b, self.empty)
        row, = self.get("stock/low-stock")
        self.assertEqual(row["branch"], self.empty.pk)
        self.assertEqual(row["branch_name"], self.empty.name)
        self.assertEqual(row["status"], "OUT_OF_STOCK")
        self.assertEqual(row["current_stock"], 0)
        flour = Product.objects.create(name="Flour", unit="KG", category="Dry")
        row, = self.get("stock/low-stock", branch=self.b.pk, search="Flour", category="Dry")
        self.assertEqual(row["product"], flour.pk)
        self.assertEqual(row["current_stock"], 0)

    def test_movement_list_filters_within_scope(self):
        for branch in (self.a, self.b, self.c):
            self.use(branch)
            self.adjust(branch)
        for role in ("ADMIN", "MANAGER", "STAFF"):
            if role != "ADMIN":
                self.login_as(role, self.a, self.b)
            for path in ("purchases", "usages", "stock-adjustments"):
                data = self.get(path, branch=self.b.pk)
                self.assertEqual(data["count"], 1)
                self.assertEqual([row["branch"] for row in data["results"]], [self.b.pk])
                self.assertEqual(self.get(path)["count"], 3 if role == "ADMIN" else 2)
                if role != "ADMIN":
                    self.assertEqual(self.get(path, branch=self.c.pk)["count"], 0)
