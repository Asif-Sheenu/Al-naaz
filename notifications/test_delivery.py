from rest_framework.test import APITestCase

from employees.models import Employee
from organization.models import Branch
from salary.tests import PayrollFixture
from users.models import User
from .models import Notification
from .services.notification_service import notify_admins_and_managers, notify_clearance_approvers


class NotificationDeliveryTests(PayrollFixture, APITestCase):
    def setUp(self):
        super().setUp()
        self.other = Branch.objects.create(company=self.branch.company, name="Remote", code="R")
        self.local = User.objects.create_user("local", role="MANAGER")
        self.remote = User.objects.create_user("remote", role="MANAGER")
        self.both = User.objects.create_user("both", role="MANAGER")
        self.free = User.objects.create_user("free", role="MANAGER")
        self.branch.users.add(self.local, self.both)
        self.other.users.add(self.remote, self.both)
        self.assertEqual(self.client.post("/api/employees/", {
            **self.payload, "name": "Other", "phone": "789", "branch": self.other.pk,
        }, format="json").status_code, 201)

    def bulk(self, user, expected):
        self.client.force_authenticate(user)
        response = self.client.post("/api/salary/generate_all/", {"month": 1, "year": 2025}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        notices = Notification.objects.filter(title="Bulk Salary Generation Completed")
        self.assertCountEqual(notices.values_list("recipient_id", flat=True), [u.pk for u in expected])

    def test_manager_run_excludes_other_and_unassigned_managers(self):
        self.bulk(self.local, [self.admin, self.local, self.both])

    def test_admin_run_sends_once_across_processed_branches(self):
        self.bulk(self.admin, [self.admin, self.local, self.remote, self.both])

    def test_skipped_employees_still_belong_to_the_run(self):
        self.assertEqual(self.generate().status_code, 200)
        self.bulk(self.local, [self.admin, self.local, self.both])

    def test_empty_run_does_not_broadcast_to_managers(self):
        Employee.objects.update(is_active=False)
        self.bulk(self.admin, [self.admin])

    def test_inactive_assignment_cannot_receive_branch_notifications(self):
        self.branch.is_active = False
        self.branch.save(update_fields=["is_active"])
        fields = dict(branch=self.branch, title="Test", message="Example", object_id=1)
        notes = notify_admins_and_managers(notification_type="INFO", module="FINANCE", **fields)
        self.assertEqual([n.recipient for n in notes], [self.admin])
        self.assertEqual(notify_clearance_approvers(approval_stage="MANAGER", **fields), [])

    def test_inbox_filters_pagination_read_state_and_recipient_isolation(self):
        url = "/api/notifications/"
        self.client.force_authenticate(self.both)
        page = self.client.get(url, {"module": "employees", "notification_type": "info",
                                     "is_read": "false", "page_size": 1}).data
        self.assertEqual(page["count"], 1)
        pk = page["results"][0]["id"]
        other = Notification.objects.filter(recipient=self.admin).first()
        self.assertEqual(self.client.get(f"{url}{other.pk}/").status_code, 404)
        self.assertEqual(self.client.post(f"{url}{other.pk}/mark-read/").status_code, 404)
        self.assertEqual(self.client.get(url + "unread-count/").data["unread_count"], 1)
        for _ in range(2):
            self.assertEqual(self.client.post(f"{url}{pk}/mark-read/").status_code, 200)
        self.assertIsNotNone(self.client.get(f"{url}{pk}/").data["read_at"])
        self.assertEqual(self.client.get(url, {"is_read": "false"}).data["count"], 0)
        self.assertEqual(self.client.post(url + "mark-all-read/").data["updated_count"], 0)
        self.assertFalse(Notification.objects.get(pk=other.pk).is_read)
