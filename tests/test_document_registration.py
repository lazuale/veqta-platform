import errno
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.test import TransactionTestCase, override_settings

from directories.models import Direction, Organization
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentRegistration,
    DocumentType,
)
from documents.registration import accept_original, finish_registration
from documents.storage import stage_upload


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class DocumentRegistrationTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        self.enterContext(patch("documents.registration.storage_roots", return_value=(self.archive, self.staging)))
        self.actor = get_user_model().objects.create_user(username="registrar")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "add_document"),
        ))
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="waybills", name="Путевые листы")
        ArchivePolicy.objects.create(direction=self.direction, folder="Путевые листы", monthly=True)
        self.org = Organization.objects.create(name="Организация")

    def prepare(self):
        staged = stage_upload(self.staging, [b"original"])
        document = Document(
            title="Отчёт", document_type=self.kind, direction=self.direction,
            organization_scope="organizations", document_date=date(2026, 12, 14),
            registered_by=self.actor, original_filename="source.xlsx",
        )
        operation = accept_original(actor=self.actor, document=document, staged=staged, organization_ids=[self.org.pk])
        return staged, operation

    def finish(self, operation):
        return finish_registration(operation.pk)

    def test_registration_recovers_after_publication_and_rollback(self):
        staged, operation = self.prepare()
        destination = self.archive / operation.relative_path
        self.assertFalse(Document.objects.exists())
        self.assertFalse(destination.exists())
        with (
            patch("documents.registration.DocumentEvent.objects.create", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.finish(operation)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(DocumentEvent.objects.exists())
        operation.refresh_from_db()
        self.assertIsNone(operation.document_id)
        self.assertEqual(destination.read_bytes(), b"original")
        self.assertTrue(staged.path.exists())
        document = self.finish(operation)
        self.assertEqual(document.organizations.get(), self.org)
        self.assertEqual(document.sha256, staged.sha256)
        self.assertEqual(document.events.get().kind, DocumentEvent.Kind.REGISTERED)
        self.assertFalse(staged.path.exists())
        self.assertEqual(self.finish(operation).pk, document.pk)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(DocumentEvent.objects.count(), 1)

    def test_resume_after_commit_without_confirmation_keeps_one_original(self):
        staged, operation = self.prepare()
        commit = connection.commit

        def commit_without_reply():
            commit()
            raise OperationalError("Подтверждение COMMIT не получено")

        with patch.object(connection, "commit", commit_without_reply), self.assertRaisesMessage(
            OperationalError, "Подтверждение COMMIT не получено",
        ):
            self.finish(operation)
        operation.refresh_from_db()
        document = operation.document
        self.assertIsNotNone(document)
        destination = self.archive / operation.relative_path
        self.assertTrue(staged.path.samefile(destination))
        output = StringIO()
        call_command("document_registrations", "--resume", str(operation.pk), stdout=output)
        self.assertIn(f"Документ {document.pk} зафиксирован", output.getvalue())
        self.assertFalse(staged.path.exists())
        self.assertEqual(destination.read_bytes(), b"original")
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(DocumentEvent.objects.count(), 1)

    def test_unreadable_publication_can_be_resumed(self):
        staged, operation = self.prepare()
        destination = self.archive / operation.relative_path
        open_file = Path.open

        def open_with_cifs_failure(path, *args, **kwargs):
            if path == destination:
                raise OSError(errno.EINVAL, "CIFS open failed")
            return open_file(path, *args, **kwargs)

        with (
            patch.object(Path, "open", open_with_cifs_failure),
            self.assertRaises(OSError) as failure,
        ):
            self.finish(operation)
        self.assertEqual(failure.exception.errno, errno.EINVAL)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(DocumentEvent.objects.exists())
        self.assertIsNone(DocumentRegistration.objects.get(pk=operation.pk).document_id)
        self.assertTrue(staged.path.samefile(destination))

        document = self.finish(operation)
        self.assertEqual(document.sha256, staged.sha256)
        self.assertEqual(destination.read_bytes(), b"original")
        self.assertFalse(staged.path.exists())

    def test_unrelated_file_with_identical_bytes_is_not_adopted(self):
        staged, operation = self.prepare()
        destination = self.archive / operation.relative_path
        destination.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            self.finish(operation)
        self.assertEqual(destination.read_bytes(), b"original")
        self.assertTrue(staged.path.exists())
        self.assertFalse(Document.objects.exists())
        self.assertIsNone(DocumentRegistration.objects.get(pk=operation.pk).document_id)

    def test_missing_staging_is_not_registered(self):
        staged, operation = self.prepare()
        staged.path.unlink()
        with self.assertRaises(ValueError):
            self.finish(operation)
        self.assertFalse(Document.objects.exists())

    def test_invalid_organization_scope_is_rejected_before_intent(self):
        staged = stage_upload(self.staging, [b"original"])
        document = Document(
            title="Отчёт", document_type=self.kind, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14),
            registered_by=self.actor, original_filename="source.xlsx",
        )
        with self.assertRaises(ValidationError):
            accept_original(actor=self.actor, document=document, staged=staged, organization_ids=[self.org.pk])
        self.assertFalse(DocumentRegistration.objects.exists())

    def test_operator_lists_and_resumes_pending_registration(self):
        staged, operation = self.prepare()
        Direction.objects.filter(pk=self.direction.pk).update(is_active=False)
        DocumentType.objects.filter(pk=self.kind.pk).update(is_active=False)
        Organization.objects.filter(pk=self.org.pk).update(is_active=False)
        output = StringIO()
        call_command("document_registrations", stdout=output)
        self.assertIn(str(operation.pk), output.getvalue())
        call_command("document_registrations", "--resume", str(operation.pk), stdout=output)
        operation.refresh_from_db()
        document = operation.document
        self.assertEqual((document.direction_id, document.document_type_id), (self.direction.pk, self.kind.pk))
        self.assertEqual(document.organizations.get().pk, self.org.pk)
        self.assertEqual(document.events.get().kind, DocumentEvent.Kind.REGISTERED)
        self.assertEqual((self.archive / document.relative_path).read_bytes(), b"original")
        call_command("document_registrations", "--resume", str(operation.pk), stdout=output)
        self.assertEqual(DocumentRegistration.objects.get(pk=operation.pk).document_id, document.pk)
        self.assertEqual(DocumentEvent.objects.count(), 1)
        self.assertFalse(staged.path.exists())
        output = StringIO()
        call_command("document_registrations", stdout=output)
        self.assertNotIn(str(operation.pk), output.getvalue())

    def test_operator_abandon_releases_path_without_removing_intent(self):
        staged, operation = self.prepare()
        parent = (self.archive / operation.relative_path).parent
        command = ("--abandon", str(operation.pk), "--reason", "Утрата")
        with self.assertRaises(CommandError):
            call_command("document_registrations", *command)
        staged.path.unlink()
        parent.rmdir()
        parent.symlink_to(parent.with_name("missing"), target_is_directory=True)
        with self.assertRaisesMessage(CommandError, "Недопустимый каталог оригинала"):
            call_command("document_registrations", *command)
        self.assertTrue(parent.is_symlink())
        parent.unlink()
        lstat = Path.lstat

        def inaccessible_directory(path, *args, **kwargs):
            if path == parent:
                raise PermissionError(errno.EACCES, "Нет доступа к каталогу")
            return lstat(path, *args, **kwargs)

        with (
            patch.object(Path, "lstat", inaccessible_directory),
            self.assertRaisesMessage(CommandError, "Нет доступа к каталогу"),
        ):
            call_command("document_registrations", *command)
        operation.refresh_from_db()
        self.assertIsNone(operation.abandoned_at)
        call_command("document_registrations", *command)
        self.assertFalse(parent.exists())
        with self.assertRaises(CommandError):
            call_command("document_registrations", "--resume", str(operation.pk))
        operation.refresh_from_db()
        self.assertIsNotNone(operation.abandoned_at)
        self.assertIsNone(operation.document_id)
        _, new_operation = self.prepare()
        self.assertEqual(new_operation.relative_path, operation.relative_path)
        self.finish(new_operation)
        self.assertEqual(DocumentRegistration.objects.count(), 2)

    def test_cleanup_keeps_staging_when_registered_original_is_missing(self):
        staged, operation = self.prepare()
        with (
            patch.object(Path, "unlink", side_effect=OSError("cleanup interrupted")),
            self.assertLogs("documents.registration", level="WARNING"),
        ):
            document = self.finish(operation)
        self.assertTrue(staged.path.exists())
        (self.archive / operation.relative_path).unlink()
        with self.assertLogs("documents.registration", level="WARNING"):
            self.assertEqual(self.finish(operation).pk, document.pk)
        self.assertEqual(staged.path.read_bytes(), b"original")

    def test_operator_confirms_original_when_registered_staging_is_absent(self):
        staged, operation = self.prepare()
        document = self.finish(operation)
        self.assertFalse(staged.path.exists())
        destination = self.archive / document.relative_path
        destination.unlink()
        command = ("--resume", str(operation.pk))
        message = (
            f"Документ {document.pk} зарегистрирован, но staging отсутствует, а оригинал не подтверждён"
        )
        for content in (None, b"modified"):
            if content is not None:
                destination.write_bytes(content)
            with self.subTest(content=content), self.assertRaisesMessage(CommandError, message):
                call_command("document_registrations", *command)
        self.assertEqual(destination.read_bytes(), b"modified")
        destination.write_bytes(b"original")
        output = StringIO()
        call_command("document_registrations", *command, stdout=output)
        self.assertIn("Оригинал подтверждён, staging отсутствует", output.getvalue())
        self.assertEqual(DocumentRegistration.objects.get(pk=operation.pk).document_id, document.pk)
        self.assertEqual(DocumentEvent.objects.count(), 1)
