import hashlib
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase, override_settings

from directories.models import Direction
from documents.models import ArchivePolicy, Document, DocumentRegistration, DocumentType
from documents.registration import accept_original, finish_registration
from documents.storage import publish_staged_file, stage_upload


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class DocumentReconcileTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        self.enterContext(patch("documents.registration.storage_roots", return_value=(self.archive, self.staging)))
        self.trash = root / "trash"
        self.trash.mkdir()
        roots = patch(
            "documents.management.commands.document_reconcile.storage_roots",
            return_value=(self.archive, self.staging),
        )
        roots.start()
        self.addCleanup(roots.stop)
        self.actor = get_user_model().objects.create_user(username="registrar")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "add_document"),
        ))
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        ArchivePolicy.objects.create(direction=self.direction, folder="ГСМ", monthly=True)

    def prepare(self, name):
        staged = stage_upload(self.staging, [Path(name).stem.encode()])
        document = Document(
            title=Path(name).stem, document_type=self.kind, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14),
            registered_by=self.actor, original_filename="source.txt",
        )
        return staged, accept_original(actor=self.actor, document=document, staged=staged)

    def finish(self, operation):
        return finish_registration(operation.pk)

    def reconcile(self, *, errors=False, full=False):
        output = StringIO()
        if errors:
            with self.assertRaisesMessage(CommandError, "Сверка выявила отклонения"):
                call_command("document_reconcile", hash=full, stdout=output)
        else:
            call_command("document_reconcile", hash=full, stdout=output)
        return output.getvalue()

    def test_clean_archive_and_optional_full_hash(self):
        _, operation = self.prepare("original.txt")
        document = self.finish(operation)
        self.assertIn("DOCUMENT RECONCILE: PASS", self.reconcile(full=True))
        path = self.archive / document.relative_path
        path.write_bytes(b"modified")
        self.assertIn("DOCUMENT RECONCILE: PASS", self.reconcile())
        self.assertIn("HASH_OR_READ_FAILURE", self.reconcile(errors=True, full=True))
        self.assertEqual(Document.objects.get().sha256, hashlib.sha256(b"original").hexdigest())
        self.assertEqual(path.read_bytes(), b"modified")

    def test_pending_publication_is_tracked_not_orphaned(self):
        staged, operation = self.prepare("pending.txt")
        result = self.reconcile(errors=True, full=True)
        self.assertIn("PENDING:", result)
        self.assertNotIn("MISSING:", result)
        self.assertNotIn("UNTRACKED_", result)
        publish_staged_file(staged, self.archive, operation.relative_path)
        result = self.reconcile(errors=True, full=True)
        self.assertIn("PENDING:", result)
        self.assertNotIn("UNTRACKED_", result)
        self.assertNotIn("PENDING_CONFLICT:", result)
        self.assertTrue(staged.path.samefile(self.archive / operation.relative_path))
        self.assertIsNone(DocumentRegistration.objects.get(pk=operation.pk).document_id)

    def test_missing_corrupt_untracked_and_unsafe_entries(self):
        _, missing = self.prepare("missing.txt")
        self.finish(missing)
        (self.archive / missing.relative_path).unlink()
        _, wrong_size = self.prepare("size.txt")
        self.finish(wrong_size)
        (self.archive / wrong_size.relative_path).write_bytes(b"x")
        staged, pending = self.prepare("conflict.txt")
        (self.archive / pending.relative_path).write_bytes(staged.path.read_bytes())
        orphan = stage_upload(self.staging, [b"orphan"])
        (self.archive / "unknown.txt").write_bytes(b"unknown")
        (self.archive / "link").symlink_to(self.staging, target_is_directory=True)
        result = self.reconcile(errors=True, full=True)
        for code in (
            "MISSING:", "SIZE_MISMATCH:", "PENDING_CONFLICT:",
            "UNTRACKED_ARCHIVE:", "UNTRACKED_STAGING:", "UNEXPECTED_ENTRY:",
        ):
            self.assertIn(code, result)
        self.assertTrue(orphan.path.exists())
        self.assertTrue(staged.path.exists())
        self.assertEqual((self.archive / "unknown.txt").read_bytes(), b"unknown")
        self.assertEqual(Document.objects.count(), 2)

    def test_completed_staging_is_reported_without_cleanup(self):
        staged, operation = self.prepare("registered.txt")
        with (
            patch.object(Path, "unlink", side_effect=OSError("cleanup interrupted")),
            self.assertLogs("documents.registration", level="WARNING"),
        ):
            self.finish(operation)
        self.assertIn("COMPLETED_STAGING:", self.reconcile(errors=True))
        self.assertTrue(staged.path.exists())
        self.assertEqual(Document.objects.count(), 1)
        staged.path.unlink()
        self.assertIn("DOCUMENT RECONCILE: PASS", self.reconcile(full=True))

    def test_missing_pending_staging_is_reported(self):
        staged, operation = self.prepare("pending.txt")
        staged.path.unlink()
        result = self.reconcile(errors=True)
        self.assertIn("MISSING: staging/", result)
        self.assertIn(str(operation.pk), result)
