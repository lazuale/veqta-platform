from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase, override_settings

from directories.models import Direction
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentReclassification,
    DocumentType,
)
from documents.reclassification import finish_reclassification, prepare_reclassification
from documents.registration import finish_registration, prepare_archive_registration
from documents.storage import stage_upload


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class DocumentReclassificationTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        for module in (
            "registration", "reclassification", "management.commands.document_reconcile",
        ):
            guard = patch(
                f"documents.{module}.storage_roots", return_value=(self.archive, self.staging)
            )
            guard.start()
            self.addCleanup(guard.stop)
        self.actor = get_user_model().objects.create_user(username="employee")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "change_document")
        ))
        self.other = get_user_model().objects.create_user(username="other")
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        ArchivePolicy.objects.create(direction=self.direction, folder="02. ГСМ", monthly=True)
        self.document = self.metadata("Исходный отчёт")
        self.document.registered_by = self.actor
        self.document.original_filename = "source.txt"
        staged = stage_upload(self.staging, [b"original"])
        operation = prepare_archive_registration(self.document, staged)
        self.document = finish_registration(
            operation.pk, archive_root=self.archive, staging_root=self.staging,
        )
        self.old = self.archive / self.document.relative_path

    def metadata(self, title):
        return Document(
            title=title, document_type=self.kind, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14),
        )

    def prepare(self):
        return prepare_reclassification(
            actor=self.actor, document_id=self.document.pk, metadata=self.metadata("Новый контекст"),
        )

    def test_identity_and_history_preserved(self):
        operation = self.prepare()
        result = finish_reclassification(operation.pk)
        self.assertEqual(result.pk, self.document.pk)
        self.assertEqual(result.sha256, self.document.sha256)
        self.assertEqual(result.registered_at, self.document.registered_at)
        self.assertEqual(result.registered_by, self.actor)
        self.assertEqual(result.original_filename, "source.txt")
        self.assertEqual(result.title, "Новый контекст")
        self.assertFalse(self.old.exists())
        self.assertEqual((self.archive / result.relative_path).read_bytes(), b"original")
        event = result.events.get(kind=DocumentEvent.Kind.RECLASSIFIED)
        self.assertEqual(event.details["before"]["relative_path"], self.document.relative_path)
        self.assertEqual(event.details["after"]["relative_path"], result.relative_path)
        self.assertEqual(finish_reclassification(operation.pk).pk, result.pk)
        self.assertEqual(result.events.count(), 2)
        self.assertTrue(DocumentReclassification.objects.get(pk=operation.pk).completed)

    def test_permission_and_pending_exclusion(self):
        with self.assertRaises(PermissionDenied):
            prepare_reclassification(
                actor=self.other, document_id=self.document.pk, metadata=self.metadata("Другой"),
            )
        self.prepare()
        with self.assertRaises(ValidationError):
            self.prepare()

    def test_failure_after_link_rolls_back_metadata_and_resumes(self):
        operation = self.prepare()
        with (
            patch.object(DocumentEvent.objects, "create", side_effect=RuntimeError("interrupted")),
            self.assertRaises(RuntimeError),
        ):
            finish_reclassification(operation.pk)
        self.document.refresh_from_db()
        self.assertEqual(self.document.relative_path, operation.source_path)
        self.assertTrue(self.old.samefile(self.archive / operation.target_path))
        operation.refresh_from_db()
        self.assertFalse(operation.applied)
        self.assertEqual(self.document.events.count(), 1)
        result = finish_reclassification(operation.pk)
        self.assertEqual(result.events.count(), 2)
        self.assertFalse(self.old.exists())

    def test_cleanup_failure_keeps_both_paths_tracked(self):
        operation = self.prepare()
        with (
            patch("documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted")),
            self.assertRaises(OSError),
        ):
            finish_reclassification(operation.pk)
        operation.refresh_from_db()
        self.assertTrue(operation.applied)
        self.assertFalse(operation.completed)
        self.assertTrue(self.old.samefile(self.archive / operation.target_path))
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("document_reconcile", hash=True, stdout=output)
        self.assertIn("RECLASSIFICATION_PENDING", output.getvalue())
        self.assertNotIn("UNTRACKED_ARCHIVE", output.getvalue())
        finish_reclassification(operation.pk)
        self.assertFalse(self.old.exists())
        self.assertEqual(DocumentEvent.objects.count(), 2)
        call_command("document_reconcile", hash=True, stdout=StringIO())

    def test_existing_unrelated_file_is_not_overwritten(self):
        operation = self.prepare()
        target = self.archive / operation.target_path
        target.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            finish_reclassification(operation.pk)
        self.assertTrue(self.old.exists())
        self.assertFalse(self.old.samefile(target))
        self.document.refresh_from_db()
        self.assertEqual(self.document.relative_path, operation.source_path)
