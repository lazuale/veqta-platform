from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from directories.models import Direction, DocumentType, Operation, Organization, Site


class FoundationTests(TestCase):
    def test_classifiers(self):
        self.assertEqual(Direction.objects.count(), 12)
        self.assertEqual(Operation.objects.count(), 13)
        self.assertEqual(DocumentType.objects.count(), 14)
        self.assertEqual(Direction.objects.get(code="incidents").name, "Происшествия")
        self.assertFalse(Organization.objects.exists())
        self.assertFalse(Site.objects.exists())

    def test_database_rejects_invalid_directory_data(self):
        for values in [
            {"code": "UPPER", "name": "Valid"},
            {"code": "test_invalid", "name": "   "},
            {"code": "waybills", "name": "Duplicate"},
        ]:
            with (
                self.subTest(values=values),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                Direction.objects.create(**values)

    def test_authenticated_home_and_logout(self):
        user = get_user_model().objects.create_user(
            username="employee", password="test-password-42"
        )
        self.assertRedirects(self.client.get(reverse("home")), "/login/?next=/")
        self.assertRedirects(
            self.client.post(
                reverse("login"),
                {
                    "username": user.username,
                    "password": "test-password-42",
                },
            ),
            reverse("home"),
        )
        self.assertContains(self.client.get(reverse("home")), user.username)
        self.assertContains(self.client.get(reverse("account")), reverse("password_change"))
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        self.assertRedirects(self.client.post(reverse("logout")), reverse("login"))
        self.assertRedirects(self.client.get(reverse("home")), "/login/?next=/")

    def test_inactive_user_cannot_log_in(self):
        get_user_model().objects.create_user(
            username="inactive", password="test-password-42", is_active=False
        )
        self.assertFalse(self.client.login(username="inactive", password="test-password-42"))

    def test_login_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.post(reverse("login"), {}).status_code, 403)

    def test_employee_cannot_access_admin(self):
        user = get_user_model().objects.create_user(username="employee")
        self.client.force_login(user)
        self.assertRedirects(self.client.get(reverse("admin:index")), "/admin/login/?next=/admin/")

    def test_directory_permission_and_no_delete(self):
        user = get_user_model().objects.create_user(username="catalog_editor", is_staff=True)
        user.user_permissions.add(
            Permission.objects.get(
                codename="view_direction", content_type__app_label="directories"
            ),
            Permission.objects.get(
                codename="change_direction", content_type__app_label="directories"
            ),
        )
        self.client.force_login(user)
        direction = Direction.objects.get(code="waybills")
        url = reverse("admin:directories_direction_change", args=[direction.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, {"code": "wrong", "name": direction.name, "_save": "Save"})
        self.assertEqual(response.status_code, 302)
        direction.refresh_from_db()
        self.assertEqual(direction.code, "waybills")
        self.assertFalse(direction.is_active)
        self.assertEqual(
            self.client.get(
                reverse("admin:directories_direction_delete", args=[direction.pk])
            ).status_code,
            403,
        )

    def test_account_delete_not_available_even_for_admin(self):
        admin_user = get_user_model().objects.create_superuser(username="root")
        employee = get_user_model().objects.create_user(username="employee")
        self.client.force_login(admin_user)
        response = self.client.post(
            reverse("admin:accounts_user_delete", args=[employee.pk]), {"post": "yes"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=employee.pk).exists())
