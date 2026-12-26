from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from secrets import token_urlsafe
from threading import Barrier
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import authenticate
from django.contrib.auth.forms import ReadOnlyPasswordHashField
from django.db import connections
from django.test import RequestFactory, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from rest_framework.test import APIClient

from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

from organization.models import Branch, Company
from .models import User


class AdminPasswordResetTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = User.objects.create_user("owner", role="ADMIN")
        cls.old = token_urlsafe()
        cls.target = User.objects.create_user("ordinary-employee", password=cls.old)
        cls.manager = User.objects.create_user("manager", role="MANAGER")
        company = Company.objects.create(name="Test", code="T")
        cls.remote = Branch.objects.create(company=company, name="Remote", code="R")
        cls.manager.branches.add(cls.remote)

    def setUp(self):
        self.client.force_authenticate(self.actor)
        self.new = token_urlsafe()

    def reset(self, pk, **data):
        return self.client.post(f"/api/users/users/{pk}/reset-password/", data, format="json")

    def test_unassigned_staff_and_session_isolation(self):
        tokens = [RefreshToken.for_user(self.target) for _ in range(2)]
        access = tokens[0].access_token
        other = RefreshToken.for_user(self.manager)
        response = self.reset(self.target.pk, new_password=self.new, role="ADMIN",
                              branches=[self.remote.pk], is_active=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"message": "Password reset successfully."})
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)
        self.assertFalse(self.target.branches.exists())
        self.assertEqual(self.target.role, "STAFF")
        self.assertTrue(self.target.check_password(self.new))
        self.assertFalse(self.target.password == self.new)
        self.assertIsNone(authenticate(username=self.target.username, password=self.old))
        self.assertEqual(authenticate(username=self.target.username, password=self.new), self.target)
        client = APIClient()
        for token in tokens:
            client.cookies["refresh_token"] = str(token)
            self.assertEqual(client.post("/api/users/refresh/").status_code, 401)
        client.cookies["access_token"] = str(access)
        self.assertEqual(client.get("/api/users/profile/").status_code, 200)
        client.cookies["refresh_token"] = str(other)
        self.assertEqual(client.post("/api/users/refresh/").status_code, 200)

    def test_manager_in_another_branch_and_inactive_state(self):
        self.manager.is_active = False
        self.manager.save(update_fields=["is_active"])
        self.assertEqual(self.reset(self.manager.pk, new_password=self.new).status_code, 200)
        self.manager.refresh_from_db()
        self.assertTrue(self.manager.check_password(self.new))
        self.assertFalse(self.manager.is_active)
        self.assertEqual(self.manager.role, "MANAGER")
        self.assertEqual(list(self.manager.branches.all()), [self.remote])

    def test_unauthorized_and_protected_targets(self):
        RefreshToken.for_user(self.target)
        root = User.objects.create_superuser("root")
        User.objects.filter(pk=root.pk).update(role="STAFF")
        for target in (root, self.actor, User.objects.create_user("second", role="ADMIN")):
            self.assertEqual(self.reset(target.pk, new_password=self.new).status_code, 403)
        for pk in (999999, "unknown", "9" * 30):
            self.assertEqual(self.reset(pk, new_password=self.new).status_code, 404)
        for actor, code in ((self.manager, 403), (self.target, 403), (None, 401)):
            self.client.force_authenticate(actor)
            response = self.reset(self.target.pk if actor != self.target else self.manager.pk,
                                  new_password=self.new)
            self.assertEqual(response.status_code, code)
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.old))
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_invalid_input_and_target_password_policy(self):
        RefreshToken.for_user(self.target)
        for data in [{}, *({"new_password": x} for x in (
            "", None, "short", "password", "123456789", " " * 10, self.target.username, 123456789, [],
        ))]:
            response = self.reset(self.target.pk, **data)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(set(response.data), {"new_password"})
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.old))
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_revocation_failure_rolls_back_password_and_previous_revocations(self):
        RefreshToken.for_user(self.target)
        RefreshToken.for_user(self.target)
        revoke = BlacklistedToken.objects.get_or_create
        def fail_second(**kwargs):
            if BlacklistedToken.objects.exists():
                raise RuntimeError("test failure")
            return revoke(**kwargs)
        with patch.object(BlacklistedToken.objects, "get_or_create", side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                self.reset(self.target.pk, new_password=self.new)
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.old))
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_login_profile_update_and_reset_using_cookies(self):
        self.actor.set_password(self.old)
        self.actor.save()
        client = APIClient()
        response = client.post("/api/users/login/", {"username": self.actor.username, "password": self.old})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.patch("/api/users/profile/", {"phone": "12345"}).status_code, 200)
        self.assertEqual(client.get("/api/users/profile/").data["phone"], "12345")
        self.assertEqual(client.post(f"/api/users/users/{self.target.pk}/reset-password/",
                                     {"new_password": self.new}).status_code, 200)


class SecureUserAdminTests(APITestCase):
    def setUp(self):
        self.root = User.objects.create_superuser("root", password=token_urlsafe())
        self.client.force_login(self.root)
        self.target = User.objects.create_user("worker", password=token_urlsafe())
        self.site = admin.site._registry[User]
        self.request = RequestFactory().get("/")
        self.request.user = self.root
        self.new = token_urlsafe()

    def test_admin_creation_and_superuser_role(self):
        data = dict(username="added", role="STAFF", phone="123", is_active=True,
                    is_superuser=True, is_staff=True, usable_password="true")
        url = reverse("admin:users_user_add")
        self.assertEqual(self.client.post(url, dict(data, password1="password", password2="password")).status_code, 200)
        self.assertFalse(User.objects.filter(username="added").exists())
        response = self.client.post(url, dict(data, password1=self.new, password2=self.new))
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username="added")
        self.assertTrue(user.check_password(self.new))
        self.assertTrue(user.is_superuser)
        self.assertEqual(user.role, "ADMIN")
        self.assertEqual(user.phone, "123")

    def test_change_form_preserves_password_and_custom_fields(self):
        form = self.site.get_form(self.request, self.target)
        self.assertIsInstance(form.base_fields["password"], ReadOnlyPasswordHashField)
        self.assertTrue(form.base_fields["password"].disabled)
        self.assertTrue({"role", "phone", "groups", "user_permissions"} <= set(form.base_fields))
        original = self.target.password
        url = reverse("admin:users_user_change", args=[self.target.pk])
        self.assertFalse(original in self.client.get(url).content.decode())
        response = self.client.post(url, dict(
            username="worker", password=self.new, role="STAFF", phone="456", is_active=True,
            date_joined_0="2025-01-01", date_joined_1="12:00:00",
        ))
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.password == original)
        self.assertEqual(self.target.phone, "456")
        self.request.user = self.target
        self.assertFalse(self.site.has_change_permission(self.request, self.root))

    def test_admin_password_change_validates_and_revokes(self):
        token = RefreshToken.for_user(self.target)
        url = reverse("admin:auth_user_password_change", args=[self.target.pk])
        for password, code in (("password", 200), (self.new, 302)):
            response = self.client.post(url, dict(password1=password, password2=password, usable_password="true"))
            self.assertEqual(response.status_code, code)
            self.assertEqual(BlacklistedToken.objects.filter(token__jti=token["jti"]).exists(), code == 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.new))

    def test_admin_self_change_revokes_tokens(self):
        old = token_urlsafe()
        self.root.set_password(old)
        self.root.save()
        self.client.force_login(self.root)
        token = RefreshToken.for_user(self.root)
        response = self.client.post(reverse("admin:password_change"), dict(
            old_password=old, new_password1=self.new, new_password2=self.new,
        ))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(BlacklistedToken.objects.filter(token__jti=token["jti"]).exists())


class PasswordResetConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_refresh_racing_reset_leaves_no_usable_refresh(self):
        actor = User.objects.create_user("owner", role="ADMIN")
        target = User.objects.create_user("worker")
        token = RefreshToken.for_user(target)
        gate = Barrier(2, timeout=15)

        def run(reset):
            client = APIClient()
            try:
                if reset:
                    client.force_authenticate(actor)
                else:
                    client.cookies["refresh_token"] = str(token)
                gate.wait()
                if reset:
                    return client.post(f"/api/users/users/{target.pk}/reset-password/",
                                       {"new_password": token_urlsafe()})
                return client.post("/api/users/refresh/")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            reset, refresh = pool.map(run, [True, False])
        self.assertEqual(reset.status_code, 200)
        self.assertIn(refresh.status_code, (200, 401))
        if refresh.status_code == 200:
            self.client.cookies["refresh_token"] = refresh.cookies["refresh_token"].value
            self.assertEqual(self.client.post("/api/users/refresh/").status_code, 401)
        self.assertFalse(target.outstandingtoken_set.filter(blacklistedtoken__isnull=True).exists())


class RefreshAndLogoutTests(APITestCase):
    refresh_url = "/api/users/refresh/"
    logout_url = "/api/users/logout/"

    def setUp(self):
        self.user = User.objects.create_user("cookie-user")
        self.token = RefreshToken.for_user(self.user)

    def assert_cleared(self, response):
        for key in ("access_token", "refresh_token"):
            cookie = response.cookies[key]
            self.assertFalse(cookie.value)
            self.assertEqual(cookie["max-age"], 0)
            self.assertIn("1970", cookie["expires"])
            self.assertTrue(cookie["httponly"])
            self.assertTrue(cookie["secure"])
            self.assertEqual(cookie["samesite"], "None")
            self.assertEqual(cookie["path"], "/")
            self.assertEqual(cookie["domain"], "")

    def assert_rejected(self, token):
        self.client.cookies["refresh_token"] = str(token)
        response = self.client.post(self.refresh_url, secure=True)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "Refresh token expired or invalid. Please log in again."})
        self.assert_cleared(response)

    def test_missing_refresh(self):
        response = self.client.post(self.refresh_url, secure=True)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "Refresh token missing. Please log in again."})
        self.assert_cleared(response)

    def test_malformed_and_wrong_token_type(self):
        self.assert_rejected("malformed")
        self.assert_rejected(self.token.access_token)

    def test_expired_refresh(self):
        self.token.set_exp(lifetime=timedelta(seconds=-60))
        self.assert_rejected(self.token)

    def test_inactive_user_refresh(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assert_rejected(self.token)

    def test_rotation_and_blacklisted_refresh(self):
        self.client.cookies["refresh_token"] = str(self.token)
        response = self.client.post(self.refresh_url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"message": "Token refreshed successfully"})
        for name, lifetime in (("access_token", 1800), ("refresh_token", 604800)):
            cookie = response.cookies[name]
            self.assertTrue(cookie.value and cookie["httponly"] and cookie["secure"])
            self.assertEqual(cookie["max-age"], lifetime)
            self.assertEqual(cookie["samesite"], "None")
            self.assertEqual(cookie["domain"], "")
            self.assertEqual(cookie["path"], "/")
        rotated = RefreshToken(response.cookies["refresh_token"].value)
        self.assertNotEqual(rotated["jti"], self.token["jti"])
        self.assert_rejected(self.token)
        self.assertEqual(self.client.get("/api/users/profile/", secure=True).status_code, 401)

    def test_logout_revokes_refresh_even_with_invalid_access(self):
        access = self.token.access_token
        for _ in range(2):
            self.client.cookies["access_token"] = "invalid"
            self.client.cookies["refresh_token"] = str(self.token)
            response = self.client.post(self.logout_url, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"message": "Logged out successfully"})
            self.assert_cleared(response)
        self.assertEqual(BlacklistedToken.objects.filter(token__jti=self.token["jti"]).count(), 1)
        self.assert_rejected(self.token)
        self.client.cookies["access_token"] = str(access)
        self.assertEqual(self.client.get("/api/users/profile/", secure=True).status_code, 200)

    def test_logout_missing_malformed_expired_or_blacklisted(self):
        expired = RefreshToken.for_user(self.user)
        expired.set_exp(lifetime=timedelta(seconds=-60))
        self.token.blacklist()
        for value in (None, "invalid", str(expired), str(self.token)):
            self.client.cookies.clear()
            if value:
                self.client.cookies["refresh_token"] = value
            response = self.client.post(self.logout_url, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assert_cleared(response)


class UserAccessTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("admin", role="ADMIN")
        cls.manager = User.objects.create_user("manager", role="MANAGER")
        cls.staff = User.objects.create_user("staff")
        cls.other = User.objects.create_user("other")
        cls.legacy = User.objects.create_superuser("legacy")
        User.objects.filter(pk=cls.legacy.pk).update(role="STAFF")
        company = Company.objects.create(name="Test", code="T")
        cls.local = Branch.objects.create(company=company, name="Local", code="L")
        cls.remote = Branch.objects.create(company=company, name="Remote", code="R")
        closed = Branch.objects.create(company=company, name="Closed", code="C", is_active=False)
        cls.local.users.add(cls.manager, cls.staff, cls.legacy)
        cls.remote.users.add(cls.staff, cls.other)
        closed.users.add(cls.manager, cls.other)

    def test_company_list_and_detail_for_admin(self):
        self.client.force_authenticate(self.admin)
        company = self.local.company
        response = self.client.get("/api/companies/")
        self.assertEqual(response.status_code, 200)
        rows = response.json()
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]), {
            "id", "name", "code", "address", "phone", "email", "is_active",
            "branch_count", "created_at", "updated_at",
        })
        self.assertEqual(rows[0]["id"], company.pk)
        self.assertEqual(rows[0]["name"], company.name)
        self.assertEqual(rows[0]["branch_count"], 3)
        detail = self.client.get(f"/api/companies/{company.pk}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json(), rows[0])

    def test_company_access_denied_to_managers_and_staff(self):
        for actor in (self.manager, self.staff):
            self.client.force_authenticate(actor)
            for url in ("/api/companies/", f"/api/companies/{self.local.company_id}/"):
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_creation_defaults_and_django_validation(self):
        self.assertEqual(self.staff.role, "STAFF")
        root = User.objects.create_superuser("root", role="STAFF")
        self.assertEqual(root.role, "ADMIN")
        self.assertTrue(root.is_superuser and root.is_staff)
        for flag in ("is_staff", "is_superuser"):
            with self.assertRaises(ValueError):
                User.objects.create_superuser("invalid", **{flag: False})

    async def test_async_superuser(self):
        root = await User.objects.acreate_superuser("async-root")
        self.assertEqual(root.role, "ADMIN")

    def test_list_permissions_and_branch_scope(self):
        url = "/api/users/staff/list/"
        self.assertIn(self.client.get(url).status_code, (401, 403))
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_authenticate(self.manager)
        rows = self.client.get(url).data
        self.assertEqual([row["id"] for row in rows], [self.staff.pk])
        self.assertEqual([b["id"] for b in rows[0]["branches"]], [self.local.pk])
        self.client.force_authenticate(self.admin)
        self.assertCountEqual([row["id"] for row in self.client.get(url).data],
                              [self.staff.pk, self.other.pk])

    def test_manager_updates(self):
        self.client.force_authenticate(self.manager)
        url = f"/api/users/staff/{self.staff.pk}/update/"
        for method in (self.client.patch, self.client.put):
            for role in ("ADMIN", "MANAGER"):
                response = method(url, {"username": "staff", "role": role})
                self.assertEqual(response.status_code, 400)
        managed = f"/api/users/users/{self.staff.pk}/"
        self.assertEqual(self.client.patch(managed, {"role": "ADMIN"}).status_code, 200)
        own = f"/api/users/users/{self.manager.pk}/"
        response = self.client.patch(own, {"branches": [self.remote.pk]}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.patch(url, {"phone": "123"}).status_code, 200)
        self.staff.refresh_from_db()
        self.assertEqual(self.staff.role, "STAFF")
        self.assertEqual(self.staff.phone, "123")
        for path in (f"staff/{self.other.pk}/update/", f"users/{self.other.pk}/"):
            response = self.client.patch("/api/users/" + path, {"phone": "999"})
            self.assertEqual(response.status_code, 404)

    def test_only_admin_can_create_then_assign(self):
        url = "/api/users/users/"
        data = {"username": "newstaff", "password": "test-password", "role": "STAFF"}
        for actor in (self.manager, self.staff):
            self.client.force_authenticate(actor)
            self.assertEqual(self.client.post(url, data, format="json").status_code, 403)
        self.assertFalse(User.objects.filter(username="newstaff").exists())
        self.client.force_authenticate(self.admin)
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 201)
        user = User.objects.get(pk=response.data["id"])
        self.assertFalse(user.branches.exists())
        response = self.client.patch(
            f"{url}{user.pk}/", {"branches": [self.local.pk]}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(user.branches.all()), [self.local])

    def test_unassigned_users_have_no_branch_access_until_assigned(self):
        for role in ("MANAGER", "STAFF"):
            with self.subTest(role=role):
                self.client.force_authenticate(self.admin)
                credentials = {"username": f"new-{role}", "password": "test-password"}
                created = self.client.post(
                    "/api/users/users/", {**credentials, "role": role}, format="json"
                )
                self.assertEqual(created.status_code, 201)
                self.assertEqual(created.data["branches"], [])
                user_id = created.data["id"]
                detail = self.client.get(f"/api/users/users/{user_id}/")
                self.assertEqual(detail.data["branches"], [])

                self.client.force_authenticate(None)
                login = self.client.post("/api/users/login/", credentials, format="json", secure=True)
                self.assertEqual(login.data["user"]["branches"], [])
                profile = self.client.get("/api/users/profile/", secure=True)
                self.assertEqual(profile.data["role"], role)
                self.assertEqual(profile.data["branches"], [])
                self.assertEqual(self.client.get("/api/branches/").json(), [])
                self.assertEqual(self.client.get(f"/api/branches/{self.local.pk}/").status_code, 404)

                self.client.force_authenticate(self.admin)
                assigned = self.client.post(
                    f"/api/branches/{self.local.pk}/assign-user/", {"user_id": user_id}, format="json"
                )
                self.assertEqual(assigned.status_code, 200)
                self.client.force_authenticate(User.objects.get(pk=user_id))
                profile = self.client.get("/api/users/profile/")
                self.assertEqual(profile.data["branches"], [
                    {"id": self.local.pk, "name": self.local.name, "code": self.local.code}
                ])
                branches = self.client.get("/api/branches/").json()
                self.assertEqual([branch["id"] for branch in branches], [self.local.pk])
                self.assertEqual(self.client.get(f"/api/branches/{self.remote.pk}/").status_code, 404)

    def test_admin_can_list_all_branches_without_assignments(self):
        self.client.force_authenticate(self.admin)
        profile = self.client.get("/api/users/profile/")
        self.assertEqual(profile.data["role"], "ADMIN")
        self.assertEqual(profile.data["branches"], [])
        branches = self.client.get("/api/branches/").json()
        self.assertCountEqual([b["id"] for b in branches], Branch.objects.values_list("id", flat=True))

    def test_manager_cannot_change_even_accessible_branches(self):
        self.remote.users.add(self.manager)
        self.other.branches.set([self.remote])
        url = f"/api/users/users/{self.other.pk}/"
        self.client.force_authenticate(self.manager)
        for method in (self.client.put, self.client.patch):
            for branches in ([], [self.local.pk], [self.local.pk, self.remote.pk]):
                response = method(url, {"branches": branches}, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(list(self.other.branches.all()), [self.remote])
        self.assertEqual(self.client.patch(url, {"phone": "456"}).status_code, 200)
        self.other.refresh_from_db()
        self.assertEqual(self.other.phone, "456")

    def test_legacy_superuser_protected(self):
        self.client.force_authenticate(self.admin)
        pk = self.legacy.pk
        rows = self.client.get("/api/users/users/").data
        self.assertNotIn(pk, [row["id"] for row in rows])
        for path in (f"staff/{pk}/update/", f"staff/{pk}/deactivate/", f"users/{pk}/"):
            response = self.client.patch("/api/users/" + path, {"phone": "999"})
            self.assertEqual(response.status_code, 404)
        self.legacy.refresh_from_db()
        self.assertTrue(self.legacy.is_active)
        self.assertIsNone(self.legacy.phone)


class ChangePasswordTests(APITestCase):
    url = "/api/users/change-password/"
    current = "Original-pass-479!"
    new = "Updated-pass-826!"

    def setUp(self):
        self.user = User.objects.create_user("password-test", password=self.current)

    def login(self, password):
        return self.client.post(
            "/api/users/login/",
            {"username": self.user.username, "password": password},
            format="json", secure=True,
        )

    def test_password_change_with_login_cookie(self):
        self.assertEqual(self.login(self.current).status_code, 200)
        self.assertIn("access_token", self.client.cookies)
        response = self.client.post(
            self.url, {"current_password": self.current, "new_password": self.new},
            format="json", secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "message": "Password changed successfully. Please log in again."
        })
        self.client.cookies.clear()
        self.assertEqual(self.login(self.current).status_code, 401)
        self.assertEqual(self.login(self.new).status_code, 200)

    def test_missing_access_cookie(self):
        response = self.client.post(
            self.url, {"current_password": self.current, "new_password": self.new},
            format="json", secure=True,
        )
        self.assertEqual(response.status_code, 401)

    def test_invalid_requests_leave_password_unchanged(self):
        self.assertEqual(self.login(self.current).status_code, 200)
        for payload, field in (
            ({"current_password": "wrong", "new_password": self.new}, "current_password"),
            ({"current_password": self.current, "new_password": self.current}, "new_password"),
            ({"current_password": self.current}, "new_password"),
            ({"new_password": self.new}, "current_password"),
        ):
            with self.subTest(field=field, keys=list(payload)):
                response = self.client.post(self.url, payload, format="json", secure=True)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.current))
