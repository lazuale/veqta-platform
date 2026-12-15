from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TransactionTestCase, override_settings

from directories.models import Direction, Organization
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentRegistration,
    DocumentType,
)
from documents.registration import (
    DuplicateOriginals,
    accept_original,
    finish_registration,
    register_employee_original,
)
from documents.storage import stage_upload


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class EmployeeRegistrationTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        roots = patch(
            "documents.registration.storage_roots", return_value=(self.archive, self.staging)
        )
        roots.start()
        self.addCleanup(roots.stop)
        self.actor = get_user_model().objects.create_user(username="employee")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "add_document")
        ))
        self.other = get_user_model().objects.create_user(username="other")
        self.other.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="view_document"
        ))
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        ArchivePolicy.objects.create(direction=self.direction, folder="02. ГСМ", monthly=True)

    def metadata(self, **overrides):
        return Document(**({
            "title": "Расход ГСМ", "document_type": self.kind, "direction": self.direction,
            "organization_scope": "common", "document_date": date(2026, 12, 14),
            "registered_by": self.other, "original_filename": "source.xlsx",
            "relative_path": "untrusted.xlsx",
        } | overrides))

    def register(self, staged, confirmed=(), **overrides):
        return register_employee_original(
            actor=self.actor, document=self.metadata(**overrides), staged=staged,
            confirmed_duplicate_ids=confirmed,
        )

    def test_permissions_and_server_owned_author(self):
        staged = stage_upload(self.staging, [b"original"])
        with self.assertRaises(PermissionDenied):
            register_employee_original(
                actor=self.other, document=self.metadata(), staged=staged,
            )
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertTrue(staged.path.is_file())
        document = self.register(staged)
        self.assertEqual(document.registered_by, self.actor)
        self.assertEqual(document.events.get().actor, self.actor)
        self.assertNotEqual(document.relative_path, "untrusted.xlsx")
        self.assertFalse(staged.path.exists())
        self.assertEqual((self.archive / document.relative_path).read_bytes(), b"original")

    def test_duplicate_requires_explicit_current_decision(self):
        original = self.register(stage_upload(self.staging, [b"original"]))
        staged = stage_upload(self.staging, [b"original"])
        with self.assertRaises(DuplicateOriginals) as conflict:
            self.register(staged)
        self.assertEqual(conflict.exception.document_ids, (original.pk,))
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertTrue(staged.path.is_file())
        second = self.register(
            stage_upload(self.staging, [b"original"]), confirmed=(original.pk,),
        )
        with self.assertRaises(DuplicateOriginals) as conflict:
            self.register(staged, confirmed=(original.pk,))
        self.assertEqual(conflict.exception.document_ids, (original.pk, second.pk))
        third = self.register(staged, confirmed=(original.pk, second.pk))
        self.assertEqual(Document.objects.filter(sha256=original.sha256).count(), 3)
        self.assertEqual(DocumentEvent.objects.count(), 3)
        self.assertEqual(len({original.relative_path, second.relative_path, third.relative_path}), 3)
        for document in (original, second, third):
            self.assertEqual((self.archive / document.relative_path).read_bytes(), b"original")

    def test_pending_duplicate_in_another_direction_blocks_new_intent(self):
        direction = Direction.objects.create(code="other", name="Другое")
        ArchivePolicy.objects.create(direction=direction, folder="09. Другое", monthly=False)
        pending = accept_original(
            actor=self.actor, document=self.metadata(direction=direction),
            staged=stage_upload(self.staging, [b"original"]),
        )
        staged = stage_upload(self.staging, [b"original"])
        with self.assertRaisesMessage(ValidationError, "ещё регистрируется"):
            self.register(staged)
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertTrue(staged.path.is_file())
        existing = finish_registration(pending.pk)
        with self.assertRaises(DuplicateOriginals) as conflict:
            self.register(staged)
        self.assertEqual(conflict.exception.document_ids, (existing.pk,))
        self.register(staged, confirmed=(existing.pk,))
        self.assertEqual(Document.objects.count(), 2)

    def test_changed_staging_is_rejected_before_intent(self):
        staged = stage_upload(self.staging, [b"original"])
        staged.path.write_bytes(b"modified")
        with self.assertRaises(OSError):
            self.register(staged)
        self.assertFalse(DocumentRegistration.objects.exists())

    def test_new_intent_rechecks_stale_classification(self):
        organization = Organization.objects.create(name="Организация")
        metadata = self.metadata(organization_scope="organizations")
        staged = stage_upload(self.staging, [b"original"])
        for entry, message in (
            (self.direction, "Направление и вид документа должны быть активны"),
            (self.kind, "Направление и вид документа должны быть активны"),
            (organization, "Выберите действующие организации"),
        ):
            rows = type(entry).objects.filter(pk=entry.pk)
            rows.update(is_active=False)
            with self.subTest(model=type(entry)), self.assertRaisesMessage(ValidationError, message):
                accept_original(
                    actor=self.actor, document=metadata, staged=staged, organization_ids=[organization.pk],
                )
            rows.update(is_active=True)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.archive.iterdir()))
        self.assertTrue(staged.path.is_file())
