"""Предметные гарантии первого физического фундамента."""

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase

from directories.models import Department, Direction, Organization

User = get_user_model()


class FoundationTests(TestCase):
    def rejects(self, operation):
        with self.assertRaises(IntegrityError), transaction.atomic():
            operation()

    def test_foundation_is_independent(self):
        self.assertEqual(User._meta.label, "accounts.User")
        self.assertFalse(apps.is_installed("workwear"))
        self.assertTrue(apps.is_installed("documents"))
        document = apps.get_model("documents", "Document")
        # Documents не владеет ссылками на задачи; единственная обратная
        # связь разрешена через принадлежащий Tasks TaskDocument.
        task = apps.get_model("tasks", "Task")
        link = apps.get_model("tasks", "TaskDocument")
        relations = [
            field for field in document._meta.get_fields()
            if field.is_relation and field.related_model
            and field.related_model._meta.app_label == "tasks"
        ]
        self.assertEqual(relations, [document._meta.get_field("task_links")])
        relation = relations[0]
        self.assertTrue(relation.auto_created)
        self.assertFalse(relation.concrete)
        self.assertIs(relation.related_model, link)
        self.assertIs(link._meta.get_field("document").remote_field.model, document)
        self.assertIs(link._meta.get_field("task").remote_field.model, task)
        self.assertNotIn("requests_enabled", {field.name for field in Organization._meta.fields})

    def test_organization_identity_and_unknown_external_id(self):
        first = Organization.objects.create(name="Организация", external_id="org-a")
        other = Organization.objects.create(name=first.name, external_id="org-b")
        self.assertNotEqual(first.pk, other.pk)
        Organization.objects.create(name="Без 1С")
        Organization.objects.create(name="Без 1С")
        self.rejects(lambda: Organization.objects.create(name="Дубль", external_id="org-a"))
        self.rejects(lambda: Organization.objects.create(name="Ошибка", external_id="UPPER"))
        self.rejects(lambda: Organization.objects.create(name=" ", external_id="org-c"))
        first.name = "Новое название"
        first.save()
        self.assertEqual(Organization.objects.get(pk=first.pk).external_id, "org-a")
        self.rejects(lambda: Organization.objects.filter(pk=first.pk).update(external_id="org-c"))
        self.rejects(lambda: Organization.objects.filter(pk=first.pk).update(external_id=None))
        unknown = Organization.objects.filter(external_id__isnull=True).first()
        Organization.objects.filter(pk=unknown.pk).update(external_id="org-c")
        self.assertEqual(Organization.objects.get(pk=unknown.pk).external_id, "org-c")

    def test_directory_codes_and_deactivation(self):
        for model in (Department, Direction):
            model.objects.create(code="known", name="Наименование")
            self.rejects(lambda model=model: model.objects.create(code="known", name="Дубль"))
            self.rejects(lambda model=model: model.objects.create(code="Bad code", name="Ошибка"))
            self.rejects(lambda model=model: model.objects.create(code="blank", name=" "))
            model.objects.filter(code="known").update(is_active=False)
            self.assertFalse(model.objects.get(code="known").is_active)

    def test_native_permissions_are_independent_of_department(self):
        department = Department.objects.create(code="analysis", name="Аналитики")
        a = User.objects.create_user(username="a", department=department)
        b = User.objects.create_user(username="b", department=department)
        group = Group.objects.create(name="Координация")
        group.permissions.add(Permission.objects.get(
            content_type__app_label="directories", codename="view_direction"
        ))
        a.groups.add(group)
        self.assertTrue(a.has_perm("directories.view_direction"))
        self.assertFalse(b.has_perm("directories.view_direction"))
        with self.assertRaises(ProtectedError):
            department.delete()
        department.is_active = False
        department.save()
        a.full_clean()
        b.department = None
        b.save()
        b.department = department
        with self.assertRaises(ValidationError):
            b.full_clean()

    def test_login_admin_and_inactive_account(self):
        actor = User.objects.create_user(username="worker", password="synthetic-test-password")
        self.assertTrue(self.client.login(username=actor.username, password="synthetic-test-password"))
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/admin/accounts/user/add/").status_code, 302)
        actor.is_staff = True
        actor.save()
        actor.user_permissions.add(Permission.objects.get(
            content_type__app_label="accounts", codename="add_user"
        ))
        self.assertEqual(self.client.get("/admin/accounts/user/add/").status_code, 403)
        actor.is_active = False
        actor.save()
        self.client.logout()
        self.assertFalse(self.client.login(username=actor.username, password="synthetic-test-password"))

    def test_native_admin_creates_and_edits_user(self):
        root = User.objects.create_superuser(username="admin", password="synthetic-test-password")
        department = Department.objects.create(code="analysis", name="Аналитики")
        self.client.force_login(root)
        url = "/admin/accounts/user/add/"
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, {
            "username": "analyst",
            "usable_password": "true",
            "password1": "synthetic-analyst-password",
            "password2": "synthetic-analyst-password",
            "department": department.pk,
            "_save": "Сохранить",
        })
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username="analyst")
        self.assertEqual(user.department_id, department.pk)
        self.assertTrue(user.check_password("synthetic-analyst-password"))
        self.assertEqual(self.client.get(f"/admin/accounts/user/{user.pk}/change/").status_code, 200)
