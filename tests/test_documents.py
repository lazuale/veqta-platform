from datetime import date

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase

from directories.models import Direction, Organization
from documents.models import (
    Document,
    DocumentEvent,
    DocumentOrganization,
    DocumentType,
    OrganizationScope,
)
from documents.validators import validate_archive_path


class DocumentFoundationTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_user(username="registrar")
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="waybills", name="Путевые листы")

    def fields(self, **overrides):
        return {
            "title": "Отчёт",
            "document_type": self.kind,
            "direction": self.direction,
            "organization_scope": OrganizationScope.COMMON,
            "document_date": date(2026, 12, 14),
            "registered_by": self.actor,
            "original_filename": "report.xlsx",
            "size_bytes": 100,
            "sha256": "a" * 64,
            "relative_path": "Архив/Общие/2026/Report.xlsx",
            **overrides,
        }

    def rejects(self, **overrides):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Document.objects.create(**self.fields(**overrides))

    def test_metadata_identity_and_scope(self):
        document = Document(**self.fields())
        document.full_clean()
        document.save()
        # Одинаковые байты не означают один предметный документ.
        other = Document.objects.create(**self.fields(
            title="Другой контекст", relative_path="Архив/Организация/2026/Other.xlsx",
            organization_scope=OrganizationScope.ORGANIZATIONS,
        ))
        org = Organization.objects.create(name="Организация")
        other.organizations.add(org)
        self.assertNotEqual(document.pk, other.pk)
        self.assertEqual(document.sha256, other.sha256)
        self.assertEqual(other.organizations.get(), org)
        with self.assertRaises(IntegrityError), transaction.atomic():
            DocumentOrganization.objects.create(document=other, organization=org)
        self.rejects(relative_path="Архив/Общие/2026/report.xlsx")
        self.rejects(relative_path="Архив/Общие/2026/Unknown.xlsx", organization_scope="")
        with self.assertRaises(ProtectedError):
            self.kind.delete()

    def test_date_period_and_digest_constraints(self):
        self.rejects(document_date=None)
        self.rejects(period_start=date(2026, 12, 1))
        self.rejects(period_start=date(2026, 12, 31), period_end=date(2026, 12, 1))
        self.rejects(sha256="A" * 64)
        self.rejects(sha256="a" * 63)
        self.rejects(size_bytes=-1)
        self.rejects(title=" ")
        self.rejects(relative_path="../outside.xlsx")
        self.rejects(relative_path="/archive/file.xlsx")
        self.rejects(relative_path=r"C:\archive\file.xlsx")
        document = Document.objects.create(**self.fields(
            document_date=None, period_start=date(2026, 12, 1), period_end=date(2026, 12, 31),
        ))
        self.assertIsNone(document.document_date)

    def test_archive_path_validation(self):
        for path in ("", "a//b", "a/../b", "/a", "a/CON.txt", "a/COM¹.txt", "a/b.",
                     "a/b ", "a/b:c", r"a\b", "a/\x01b", "a/e\u0301.txt", "a/" + "x" * 256):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                validate_archive_path(path)
        validate_archive_path("Эксплуатация/Общие/2026/Отчёт.xlsx")
        validate_archive_path("2026/Документ [1].pdf")

    def test_original_and_registration_event(self):
        document = Document.objects.create(**self.fields())
        event = DocumentEvent.objects.create(document=document, actor=self.actor, kind=DocumentEvent.Kind.REGISTERED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            DocumentEvent.objects.create(document=document, actor=self.actor, kind=event.kind)
        for changes in ({"sha256": "b" * 64}, {"size_bytes": 101}, {"original_filename": "other.xlsx"}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                Document.objects.filter(pk=document.pk).update(**changes)
        Document.objects.filter(pk=document.pk).update(title="Уточнённое название")
        document.refresh_from_db()
        self.assertEqual(document.title, "Уточнённое название")
        self.assertEqual(document.original_filename, "report.xlsx")
        with self.assertRaises(ProtectedError):
            document.delete()
