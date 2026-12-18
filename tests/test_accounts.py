from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import Resolver404, resolve


class AccountsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "regular", password="synthetic-test"
        )
        self.staff = get_user_model().objects.create_user(
            "staff", password="synthetic-test", is_staff=True
        )
        self.superuser = get_user_model().objects.create_superuser(
            "owner", password="synthetic-test"
        )

    def test_native_model_and_login(self):
        self.assertEqual(get_user_model()._meta.label, "accounts.User")
        self.assertEqual(get_user_model()._meta.pk.get_internal_type(), "BigAutoField")
        self.assertTrue(
            self.client.login(username="regular", password="synthetic-test")
        )
        self.assertEqual(self.client.get("/admin/").status_code, 302)
        self.client.logout()
        self.assertTrue(self.client.login(username="owner", password="synthetic-test"))
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    def test_admin_permissions(self):
        account_admin = admin.site.get_model_admin(get_user_model())
        for user, allowed in (
            (self.user, False),
            (self.staff, False),
            (self.superuser, True),
        ):
            request = RequestFactory().get("/admin/")
            request.user = user
            self.assertEqual(account_admin.has_add_permission(request), allowed)
            self.assertEqual(account_admin.has_change_permission(request), allowed)
            self.assertFalse(account_admin.has_delete_permission(request))

    def test_inactive_denied_and_no_old_routes(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertFalse(
            self.client.login(username="regular", password="synthetic-test")
        )
        for path in ("/", "/work/", "/archive/", "/search/", "/control/"):
            with self.assertRaises(Resolver404):
                resolve(path)
