from datetime import date

from rest_framework.test import APITestCase

from employees.models import Employee
from organization.models import Branch, Company
from users.models import User
from .models import Attendance


class MonthlyAttendanceTests(APITestCase):
    url = "/api/attendance/summary/"

    def setUp(self):
        company = Company.objects.create(name="Test", code="T")
        self.branch = Branch.objects.create(company=company, name="Local", code="L")
        self.other = Branch.objects.create(company=company, name="Other", code="O")
        self.admin = User.objects.create_user("admin", role="ADMIN")
        self.client.force_authenticate(self.admin)
        self.employee = Employee.objects.create(
            name="Sam", phone="123", designation="Cook",
            joining_date=date(2024, 1, 1), branch=self.branch,
        )
        self.params = {"branch": self.branch.pk, "month": 2, "year": 2026}

    def mark(self, day, status):
        response = self.client.post("/api/attendance/bulk/", {
            "branch": self.branch.pk, "date": day,
            "records": [{"employee": self.employee.pk, "status": status}],
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_bulk_storage_month_boundaries_and_employee_summary(self):
        self.mark("2025-02-01", "ABSENT")
        self.mark("2026-01-31", "PRESENT")
        self.mark("2026-02-01", "ABSENT")
        self.mark("2026-02-01", "PRESENT")
        self.mark("2026-02-02", "ABSENT")
        self.mark("2026-02-03", "HALF_DAY")
        self.mark("2026-02-28", "LEAVE")
        self.mark("2026-03-01", "PRESENT")
        self.assertEqual(Attendance.objects.count(), 7)
        row = {
            "employee": self.employee.pk, "employee_name": "Sam", "designation": "Cook",
            "present": 1, "absent": 1, "half_day": 1, "leave": 1, "total_marked_days": 4,
        }
        report = self.client.get(self.url, self.params)
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json(), {**self.params, "employees": [row]})
        detail = self.client.get(
            f"/api/attendance/employee-summary/{self.employee.pk}/", {"month": 2, "year": 2026}
        )
        self.assertEqual(detail.json(), {**self.params, **row})
        records = self.client.get("/api/attendance/", {
            "employee": self.employee.pk, "month": 2, "year": 2026, "status": "LEAVE",
        })
        self.assertEqual([r["date"] for r in records.json()], ["2026-02-28"])

    def test_empty_branch_and_unmarked_employee(self):
        empty = self.client.get(self.url, {**self.params, "branch": self.other.pk})
        self.assertEqual(empty.json()["employees"], [])
        row = self.client.get(self.url, self.params).json()["employees"][0]
        self.assertEqual(row["total_marked_days"], 0)

    def test_saved_month_survives_employee_deactivation(self):
        self.mark("2026-02-01", "PRESENT")
        self.employee.is_active = False
        self.employee.save(update_fields=["is_active"])
        self.assertEqual(Attendance.objects.count(), 1)
        report = self.client.get(self.url, self.params)
        self.assertEqual([r["present"] for r in report.json()["employees"]], [1])
        detail = f"/api/attendance/employee-summary/{self.employee.pk}/"
        self.assertEqual(self.client.get(detail, self.params).json()["present"], 1)
        other_month = {**self.params, "month": 3}
        self.assertEqual(self.client.get(self.url, other_month).json()["employees"], [])
        self.assertEqual(self.client.get(detail, other_month).status_code, 404)
        self.client.force_authenticate(User.objects.create_user("unassigned"))
        self.assertEqual(self.client.get(self.url, self.params).status_code, 403)
        self.assertEqual(self.client.get(detail, self.params).status_code, 403)

    def test_access_and_required_parameters(self):
        for params in ({}, {**self.params, "month": 13}, {**self.params, "branch": "all"}):
            self.assertEqual(self.client.get(self.url, params).status_code, 400)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.url, self.params).status_code, 401)
        for role in ("MANAGER", "STAFF"):
            actor = User.objects.create_user(role, role=role)
            self.client.force_authenticate(actor)
            self.assertEqual(self.client.get(self.url, self.params).status_code, 403)
            self.branch.users.add(actor)
            self.assertEqual(self.client.get(self.url, self.params).status_code, 200)
