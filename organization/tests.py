from rest_framework.test import APITestCase

from users.models import User


class CompanyPageTests(APITestCase):
    def test_empty_list_with_admin_login_cookie(self):
        User.objects.create_user("company-admin", password="test-password", role="ADMIN")
        login = self.client.post(
            "/api/users/login/",
            {"username": "company-admin", "password": "test-password"},
            format="json", secure=True,
        )
        self.assertEqual(login.status_code, 200)
        response = self.client.get("/api/companies/", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_company_list_requires_valid_cookie(self):
        self.assertEqual(self.client.get("/api/companies/").status_code, 401)
        self.client.cookies["access_token"] = "invalid"
        self.assertEqual(self.client.get("/api/companies/", secure=True).status_code, 401)
