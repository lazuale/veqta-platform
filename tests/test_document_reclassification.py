from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import StringIO
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from directories.models import Direction
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentMovement,
    DocumentRegistration,
    DocumentType,
)
from documents.reclassification import (
    ReclassificationConflict,
    classification_snapshot,
    finish_reclassification,
    prepare_lifecycle_movement,
    prepare_reclassification,
    prepare_replacement,
)
from documents.registration import (
    finish_registration,
    register_employee_original,
)
from documents.storage import stage_upload


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class DocumentMovementTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        self.trash = root / "trash"
        self.trash.mkdir()
        for module in (
            "registration", "reclassification", "management.commands.document_reconcile", "views",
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
        add_document = Permission.objects.get(content_type__app_label="documents", codename="add_document")
        self.actor.user_permissions.add(add_document)
        self.document = register_employee_original(actor=self.actor, document=self.document, staged=staged)
        self.actor.user_permissions.remove(add_document)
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

    def test_revoked_permissions_and_inactive_actor_reject_new_intent(self):
        permissions = Permission.objects.filter(
            content_type__app_label="documents",
            codename__in=("view_document", "add_document", "change_document"),
        )
        self.actor.user_permissions.add(*permissions)
        self.assertTrue(self.actor.has_perms((
            "documents.view_document", "documents.add_document", "documents.change_document",
        )))
        # Старый объект User сохраняет кэш, но операции читают актуальные права.
        self.actor.user_permissions.remove(*permissions)
        self.assertTrue(self.actor.has_perm("documents.change_document"))
        metadata = self.metadata("Новый отчёт")
        metadata.original_filename = "new.txt"
        staged = stage_upload(self.staging, [b"new original"])
        for operation in (
            lambda: register_employee_original(actor=self.actor, document=metadata, staged=staged),
            self.prepare,
            lambda: self.lifecycle(DocumentMovement.Kind.DELETED),
            lambda: prepare_replacement(
                actor=self.actor, document_id=self.document.pk, metadata=metadata,
                staged=staged, reason="Исправление",
            ),
        ):
            with self.assertRaises(PermissionDenied):
                operation()
        self.actor.user_permissions.add(*permissions)
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        self.assertTrue(self.actor.is_active)
        with self.assertRaises(PermissionDenied):
            self.prepare()
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertFalse(DocumentMovement.objects.exists())
        self.assertEqual(self.old.read_bytes(), b"original")
        self.assertEqual(staged.path.read_bytes(), b"new original")

    def test_concurrent_reclassification_accepts_only_one_snapshot(self):
        self.other.user_permissions.add(*self.actor.user_permissions.all())
        snapshot = classification_snapshot(self.document)
        barrier = Barrier(2)

        def change(actor_id):
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=actor_id)
                barrier.wait(timeout=10)
                operation = prepare_reclassification(
                    actor=actor, document_id=self.document.pk,
                    metadata=self.metadata(f"Уточнение {actor_id}"),
                    expected_snapshot=snapshot,
                )
                finish_reclassification(operation.pk)
                return "applied"
            except ReclassificationConflict:
                return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(change, (self.actor.pk, self.other.pk)))
        self.assertCountEqual(outcomes, ["applied", "conflict"])
        self.document.refresh_from_db()
        self.assertEqual(self.document.events.filter(kind="reclassified").count(), 1)
        self.assertEqual(DocumentMovement.objects.count(), 1)
        self.assertEqual((self.archive / self.document.relative_path).read_bytes(), b"original")
        call_command("document_reconcile", hash=True, stdout=StringIO())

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
        self.assertTrue(DocumentMovement.objects.get(pk=operation.pk).completed)

    def test_archive_follows_committed_lifecycle_and_marks_pending(self):
        self.client.force_login(self.actor)
        url = reverse("documents:archive")
        old_folder = self.document.relative_path.rsplit("/", 1)[0]
        self.assertEqual(list(self.client.get(url, {"path": old_folder}).context["page"]), [self.document])
        metadata = self.metadata("Годовой контекст")
        metadata.document_date = date(2027, 1, 14)
        operation = prepare_reclassification(
            actor=self.actor, document_id=self.document.pk, metadata=metadata,
        )
        new_folder = operation.target_path.rsplit("/", 1)[0]
        pending = self.client.get(url, {"path": old_folder})
        self.assertTrue(pending.context["page"][0].movement_pending)
        self.assertContains(pending, "Перемещение не завершено")
        self.assertEqual(self.client.get(url, {"path": new_folder}).status_code, 404)
        with (
            patch("documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted")),
            self.assertRaises(OSError),
        ):
            finish_reclassification(operation.pk)
        self.assertEqual(self.client.get(url, {"path": old_folder}).status_code, 404)
        applied = self.client.get(url, {"path": new_folder})
        self.assertTrue(applied.context["page"][0].movement_pending)
        self.document = finish_reclassification(operation.pk)
        self.assertFalse(self.client.get(url, {"path": new_folder}).context["page"][0].movement_pending)
        old = finish_reclassification(self.replacement().pk)
        new = old.replaced_by
        old_folder = old.relative_path.rsplit("/", 1)[0]
        new_folder = new.relative_path.rsplit("/", 1)[0]
        page = self.client.get(url, {"path": old_folder})
        self.assertContains(page, "Заменён")
        self.assertContains(page, old.relative_path.rsplit("/", 1)[1])
        self.assertContains(page, reverse("documents:detail", args=[old.pk]))
        self.assertIn(new, self.client.get(url, {"path": new_folder}).context["page"])
        deleted = finish_reclassification(self.lifecycle(DocumentMovement.Kind.DELETED).pk)
        self.assertEqual(deleted.pk, old.pk)
        response = self.client.get(url, {"path": old_folder})
        if old_folder == new_folder:
            self.assertEqual(list(response.context["page"]), [new])
        else:
            self.assertEqual(response.status_code, 404)
        self.assertIn(deleted, self.client.get(reverse("documents:trash")).context["page"])
        restored = finish_reclassification(self.lifecycle(DocumentMovement.Kind.RESTORED).pk)
        restored_folder = restored.relative_path.rsplit("/", 1)[0]
        self.assertIn(restored, self.client.get(url, {"path": restored_folder}).context["page"])
        self.assertEqual(restored.pk, old.pk)
        self.assertFalse(restored.is_deleted)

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
        target = self.archive / operation.target_path
        with (
            patch("documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted")),
            self.assertRaises(OSError),
        ):
            finish_reclassification(operation.pk)
        operation.refresh_from_db()
        self.assertTrue(operation.applied)
        self.assertFalse(operation.completed)
        self.assertTrue(self.old.samefile(target))
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("document_reconcile", hash=True, stdout=output)
        self.assertIn("RECLASSIFICATION_PENDING", output.getvalue())
        self.assertNotIn("UNTRACKED_ARCHIVE", output.getvalue())
        target.unlink()
        with self.assertRaisesMessage(CommandError, "зафиксировано"):
            call_command("document_reclassifications", "--resume", str(operation.pk))
        self.assertEqual(self.old.read_bytes(), b"original")
        operation.refresh_from_db()
        self.assertFalse(operation.completed)
        target.hardlink_to(self.old)
        call_command("document_reclassifications", "--resume", str(operation.pk))
        self.assertFalse(self.old.exists())
        self.assertEqual(target.read_bytes(), b"original")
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


    def edit_data(self, title="Новый контекст"):
        url = reverse("documents:reclassify", args=[self.document.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return url, {
            "version": response.context["form"]["version"].value(),
            "title": title, "document_type": self.kind.pk, "direction": self.direction.pk,
            "organization_scope": "common", "document_date": "2026-12-14",
        }

    def test_http_change_and_stale_form(self):
        self.client.force_login(self.actor)
        url, data = self.edit_data()
        self.assertContains(self.client.get(url), self.document.title)
        result = self.client.post(url, data)
        detail = reverse("documents:detail", args=[self.document.pk])
        self.assertRedirects(result, detail)
        self.document.refresh_from_db()
        self.assertEqual(self.document.title, "Новый контекст")
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(DocumentEvent.objects.count(), 2)
        self.assertContains(self.client.get(detail), "Было:")
        self.assertContains(self.client.get(detail), "Стало:")
        self.assertEqual(self.client.post(url, {**data, "title": "Устаревшее изменение"}).status_code, 409)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(DocumentEvent.objects.count(), 2)
        self.assertFalse(self.old.exists())

    def test_http_permissions_csrf_and_signature(self):
        self.client.force_login(self.actor)
        url, data = self.edit_data()
        self.assertEqual(self.client.post(url, {**data, "version": "bad"}).status_code, 400)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.actor)
        self.assertEqual(csrf.post(url, data).status_code, 403)
        self.other.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="view_document",
        ))
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertNotContains(
            self.client.get(reverse("documents:detail", args=[self.document.pk])),
            "Изменить классификацию",
        )
        self.other.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="change_document",
        ))
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertFalse(DocumentMovement.objects.exists())

    def test_http_pending_cleanup_is_visible_and_resumable(self):
        self.client.force_login(self.actor)
        url, data = self.edit_data()
        with patch(
            "documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted"),
        ):
            response = self.client.post(url, data)
        self.assertContains(response, "зафиксировано", status_code=503)
        self.assertContains(response, "Файловая очистка операции", status_code=503)
        operation = DocumentMovement.objects.get()
        self.assertTrue(operation.applied)
        self.assertFalse(operation.completed)
        detail = reverse("documents:detail", args=[self.document.pk])
        self.assertContains(self.client.get(detail), "прежний путь требует очистки")
        self.assertRedirects(self.client.get(url), detail)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        finish_reclassification(operation.pk)
        self.assertNotContains(self.client.get(detail), "Изменение классификации ещё не завершено")
        self.assertEqual(DocumentEvent.objects.count(), 2)


    def lifecycle(self, kind, reason="Ошибка регистрации", **kwargs):
        return prepare_lifecycle_movement(
            actor=self.actor, document_id=self.document.pk, kind=kind, reason=reason, **kwargs,
        )

    def test_delete_restore_and_visibility(self):
        self.client.force_login(self.actor)
        original = self.document
        operation = self.lifecycle(DocumentMovement.Kind.DELETED)
        deleted = finish_reclassification(operation.pk)
        self.assertTrue(deleted.is_deleted)
        self.assertEqual(deleted.pk, original.pk)
        self.assertEqual(deleted.sha256, original.sha256)
        self.assertEqual(deleted.registered_at, original.registered_at)
        self.assertFalse(self.old.exists())
        self.assertEqual((self.trash / deleted.relative_path).read_bytes(), b"original")
        registration = DocumentRegistration.objects.get(document=deleted)
        output = StringIO()
        call_command("document_registrations", "--resume", str(registration.pk), stdout=output)
        self.assertIn("Оригинал подтверждён, staging отсутствует", output.getvalue())
        self.assertNotContains(self.client.get(reverse("documents:index")), original.title)
        self.assertEqual(self.client.get(reverse("documents:download", args=[original.pk])).status_code, 404)
        self.assertContains(self.client.get(reverse("documents:detail", args=[original.pk])), "Ошибка регистрации")
        with self.assertRaises(ValidationError):
            self.prepare()
        call_command("document_reconcile", hash=True, stdout=StringIO())
        # Старое имя может быть занято независимым оригиналом.
        self.old.write_bytes(b"other")
        restored_operation = self.lifecycle(DocumentMovement.Kind.RESTORED, "Восстановить ошибочно удалённый")
        restored = finish_reclassification(restored_operation.pk)
        self.assertFalse(restored.is_deleted)
        self.assertEqual(restored.pk, original.pk)
        self.assertEqual(restored.sha256, original.sha256)
        self.assertNotEqual(restored.relative_path, original.relative_path)
        self.assertEqual(self.old.read_bytes(), b"other")
        self.assertEqual((self.archive / restored.relative_path).read_bytes(), b"original")
        self.assertFalse(list(self.trash.iterdir()))
        self.assertEqual(restored.events.count(), 3)
        self.assertEqual(restored.events.get(kind="restored").text, "Восстановить ошибочно удалённый")
        self.old.unlink()
        call_command("document_reconcile", hash=True, stdout=StringIO())

    def test_lifecycle_rejects_empty_reason_stale_state_and_wrong_permissions(self):
        with self.assertRaises(ValidationError):
            self.lifecycle(DocumentMovement.Kind.DELETED, "   ")
        with self.assertRaises(PermissionDenied):
            prepare_lifecycle_movement(
                actor=self.other, document_id=self.document.pk, kind=DocumentMovement.Kind.DELETED,
                reason="Ошибка",
            )
        snapshot = classification_snapshot(self.document)
        operation = self.lifecycle(DocumentMovement.Kind.DELETED)
        finish_reclassification(operation.pk)
        with self.assertRaises(ValidationError):
            self.lifecycle(DocumentMovement.Kind.RESTORED, expected_snapshot=snapshot)
        restored = self.lifecycle(DocumentMovement.Kind.RESTORED)
        finish_reclassification(restored.pk)
        with self.assertRaises(ValidationError):
            self.lifecycle(DocumentMovement.Kind.DELETED, expected_snapshot=snapshot)

    def test_delete_and_restore_recover_across_storage_roots(self):
        operation = self.lifecycle(DocumentMovement.Kind.DELETED)
        with (
            patch.object(DocumentEvent.objects, "create", side_effect=RuntimeError("interrupted")),
            self.assertRaises(RuntimeError),
        ):
            finish_reclassification(operation.pk)
        target = self.trash / operation.target_path
        self.assertTrue(self.old.samefile(target))
        self.document.refresh_from_db()
        self.assertFalse(self.document.is_deleted)
        finish_reclassification(operation.pk)
        self.assertFalse(self.old.exists())
        restored = self.lifecycle(DocumentMovement.Kind.RESTORED)
        with (
            patch("documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted")),
            self.assertRaises(OSError),
        ):
            finish_reclassification(restored.pk)
        self.assertTrue(target.samefile(self.archive / restored.target_path))
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("document_reconcile", hash=True, stdout=output)
        self.assertIn("MOVEMENT_PENDING", output.getvalue())
        self.assertNotIn("UNTRACKED_", output.getvalue())
        finish_reclassification(restored.pk)
        finish_reclassification(restored.pk)
        self.assertFalse(target.exists())
        self.assertEqual(DocumentEvent.objects.count(), 3)
        call_command("document_reconcile", hash=True, stdout=StringIO())


    def test_http_delete_restore_and_trash(self):
        # Обычный сотрудник может удалить чужой документ.
        self.other.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "change_document")
        ))
        self.client.force_login(self.other)
        pk = self.document.pk
        detail = reverse("documents:detail", args=[pk])
        delete_url = reverse("documents:delete", args=[pk])
        restore_url = reverse("documents:restore", args=[pk])
        trash = reverse("documents:trash")
        self.assertNotContains(self.client.get(trash), self.document.title)

        form = self.client.get(delete_url)
        self.assertEqual(form.status_code, 200)
        data = {"version": form.context["form"]["version"].value(), "reason": "Ошибка регистрации"}
        self.assertFalse(DocumentMovement.objects.exists())
        self.assertEqual(self.client.post(delete_url, {**data, "reason": "  "}).status_code, 400)
        self.assertRedirects(self.client.post(delete_url, data), detail)
        self.assertEqual(self.client.post(delete_url, data).status_code, 409)
        self.document.refresh_from_db()
        self.assertTrue(self.document.is_deleted)
        self.assertEqual(self.document.events.get(kind="deleted").actor, self.other)
        self.assertFalse(self.old.exists())
        self.assertNotContains(self.client.get(reverse("documents:index")), self.document.title)
        self.assertContains(self.client.get(trash), self.document.title)
        self.assertContains(self.client.get(trash, {"q": self.document.title}), self.document.title)
        self.assertNotContains(self.client.get(trash, {"q": "Нет совпадения"}), self.document.title)
        self.assertContains(self.client.get(detail), "Восстановить")
        self.assertNotContains(self.client.get(detail), "Скачать оригинал")
        self.assertContains(self.client.get(detail), "Скачать удалённый оригинал")
        download = reverse("documents:download", args=[pk])
        self.assertEqual(self.client.get(download).status_code, 404)
        response = self.client.get(download, {"historical": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("source.txt", response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), b"original")
        self.assertEqual(self.client.post(restore_url, data).status_code, 400)

        form = self.client.get(restore_url)
        self.assertEqual(form.status_code, 200)
        restore = {"version": form.context["form"]["version"].value(), "reason": "Восстановление"}
        self.assertRedirects(self.client.post(restore_url, restore), detail)
        self.assertEqual(self.client.post(restore_url, restore).status_code, 409)
        self.assertEqual(self.client.post(delete_url, data).status_code, 409)
        self.document.refresh_from_db()
        self.assertFalse(self.document.is_deleted)
        self.assertEqual(self.document.events.get(kind="restored").actor, self.other)
        self.assertNotContains(self.client.get(trash), self.document.title)
        self.assertContains(self.client.get(reverse("documents:index")), self.document.title)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(DocumentEvent.objects.count(), 3)
        self.assertEqual(DocumentMovement.objects.count(), 2)
        self.assertEqual((self.archive / self.document.relative_path).read_bytes(), b"original")

    def test_http_lifecycle_permissions_csrf_and_pending(self):
        pk = self.document.pk
        detail = reverse("documents:detail", args=[pk])
        url = reverse("documents:delete", args=[pk])
        self.client.force_login(self.actor)
        form = self.client.get(url)
        data = {"version": form.context["form"]["version"].value(), "reason": "Ошибка"}
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.actor)
        self.assertEqual(csrf.post(url, data).status_code, 403)

        self.other.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="view_document",
        ))
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertEqual(self.client.get(reverse("documents:trash")).status_code, 200)
        self.assertNotContains(self.client.get(detail), "Удалить")
        self.client.force_login(self.actor)
        with patch(
            "documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted"),
        ):
            self.assertEqual(self.client.post(url, data).status_code, 503)
        self.assertContains(self.client.get(detail), "Перемещение оригинала ещё не завершено")
        self.assertNotContains(self.client.get(detail), "Восстановить")
        self.assertRedirects(self.client.get(reverse("documents:restore", args=[pk])), detail)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        operation = DocumentMovement.objects.get()
        finish_reclassification(operation.pk)
        self.assertContains(self.client.get(detail), "Восстановить")
        self.assertEqual(DocumentEvent.objects.count(), 2)


    def replacement(self, content=b"corrected original"):
        self.actor.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="add_document",
        ))
        actor = get_user_model().objects.get(pk=self.actor.pk)
        metadata = self.metadata("Исправленный отчёт")
        metadata.original_filename = "corrected.txt"
        staged = stage_upload(self.staging, [content])
        return prepare_replacement(
            actor=actor, document_id=self.document.pk, metadata=metadata,
            staged=staged, reason="Исправление оригинала",
        )

    def test_replacement_retains_both_originals_and_history(self):
        movement = self.replacement()
        old = finish_reclassification(movement.pk)
        new = old.replaced_by
        self.assertEqual(old.pk, self.document.pk)
        self.assertEqual(old.sha256, self.document.sha256)
        self.assertTrue((self.archive / old.relative_path).name.startswith("[ЗАМЕНЁН] "))
        self.assertFalse(self.old.exists())
        self.assertEqual((self.archive / old.relative_path).read_bytes(), b"original")
        self.assertEqual((self.archive / new.relative_path).read_bytes(), b"corrected original")
        self.assertNotEqual(old.pk, new.pk)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(DocumentRegistration.objects.count(), 2)
        event = old.events.get(kind="replaced")
        self.assertEqual(event.details["replacement_id"], new.pk)
        self.assertEqual(event.text, "Исправление оригинала")
        self.assertEqual(new.events.count(), 1)
        finish_reclassification(movement.pk)
        self.assertEqual(old.events.count(), 2)
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True, stdout=StringIO())
        reclassification = prepare_reclassification(
            actor=self.actor, document_id=old.pk, metadata=self.metadata("Уточнение старого"),
        )
        old = finish_reclassification(reclassification.pk)
        self.assertTrue((self.archive / old.relative_path).name.startswith("[ЗАМЕНЁН] "))
        self.assertEqual(old.replaced_by_id, new.pk)

    def test_replacement_chain_delete_restore_keeps_exact_originals(self):
        old = finish_reclassification(self.replacement().pk)
        middle = old.replaced_by
        self.document = middle
        middle = finish_reclassification(self.replacement(b"third original").pk)
        newest = middle.replaced_by
        self.client.force_login(self.actor)
        # Все участники цепочки независимо удаляются с сохранением ID.
        for document, payload in (
            (old, b"original"), (middle, b"corrected original"), (newest, b"third original"),
        ):
            with self.subTest(document=document.pk):
                delete = reverse("documents:delete", args=[document.pk])
                form = self.client.get(delete).context["form"]
                self.assertRedirects(self.client.post(delete, {
                    "version": form["version"].value(), "reason": "Ошибка регистрации",
                }), reverse("documents:detail", args=[document.pk]))
                document.refresh_from_db()
                self.assertTrue(document.is_deleted)
                self.assertEqual((self.trash / document.relative_path).read_bytes(), payload)
                download = reverse("documents:download", args=[document.pk])
                self.assertEqual(self.client.get(download).status_code, 404)
                response = self.client.get(download, {"historical": "1"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(b"".join(response.streaming_content), payload)
        self.assertFalse(list(self.client.get(reverse("documents:index")).context["page"]))
        self.assertEqual(set(Document.objects.values_list("pk", "replaced_by_id")), {
            (old.pk, middle.pk), (middle.pk, newest.pk), (newest.pk, None),
        })
        call_command("document_reconcile", hash=True, stdout=StringIO())
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(
            reverse("documents:download", args=[old.pk]), {"historical": "1"},
        ).status_code, 403)
        self.client.force_login(self.actor)
        # Восстановление не зависит от состояния соседних звеньев.
        for document in (middle, newest, old):
            restore = reverse("documents:restore", args=[document.pk])
            form = self.client.get(restore).context["form"]
            self.assertRedirects(self.client.post(restore, {
                "version": form["version"].value(), "reason": "Восстановление",
            }), reverse("documents:detail", args=[document.pk]))
            document.refresh_from_db()
            self.assertFalse(document.is_deleted)
            self.assertEqual(
                (self.archive / document.relative_path).name.startswith("[ЗАМЕНЁН] "),
                document.pk != newest.pk,
            )
        self.assertEqual(set(Document.objects.values_list("pk", "replaced_by_id")), {
            (old.pk, middle.pk), (middle.pk, newest.pk), (newest.pk, None),
        })
        self.assertEqual(Document.objects.count(), 3)
        self.assertFalse(list(self.trash.iterdir()))
        call_command("document_reconcile", hash=True, stdout=StringIO())

    def test_replacement_reserves_long_historical_name_with_existing_original(self):
        add_document = Permission.objects.get(content_type__app_label="documents", codename="add_document")
        self.actor.user_permissions.add(add_document)
        title = "Сверка реестра " + "A" * 230

        def metadata():
            document = self.metadata(title)
            document.original_filename = "source.XLSX"
            return document

        def register(content):
            return register_employee_original(
                actor=self.actor, document=metadata(), staged=stage_upload(self.staging, [content]),
            )

        def replace(document, content):
            return prepare_replacement(
                actor=self.actor, document_id=document.pk, metadata=metadata(),
                staged=stage_upload(self.staging, [content]), reason="Исправление",
            )

        first = register(b"first")
        first_path = first.relative_path
        historical = finish_reclassification(replace(first, b"first corrected").pk)
        second = register(b"second")
        self.assertEqual(second.relative_path, first_path)
        movement = replace(second, b"second corrected")
        historical_path = Path(historical.relative_path)
        target = Path(movement.target_path)
        self.assertEqual(target.parent, historical_path.parent)
        self.assertTrue(target.name.startswith("[ЗАМЕНЁН] 2026-12-14 — Отчёт — Сверка реестра "))
        self.assertTrue(target.name.endswith(f" — {movement.pk.hex}.XLSX"))
        self.assertLessEqual(len(target.name.encode("utf-8")), 255)
        unc = PureWindowsPath(settings.DOCUMENTS_UNC_ROOT).joinpath(*target.parts)
        self.assertLessEqual(len(str(unc).encode("utf-16-le")) // 2, 259)

        # Посторонний файл, появившийся после резервирования, нельзя заменить.
        (self.archive / target).write_bytes(b"foreign")
        with self.assertRaises(FileExistsError):
            finish_reclassification(movement.pk)
        self.assertEqual((self.archive / target).read_bytes(), b"foreign")
        self.assertEqual((self.archive / first_path).read_bytes(), b"second")
        (self.archive / target).unlink()
        call_command("document_reclassifications", "--resume", str(movement.pk), stdout=StringIO())
        self.assertEqual(finish_reclassification(movement.pk).pk, second.pk)
        second.refresh_from_db()
        self.assertEqual(second.relative_path, movement.target_path)
        self.assertEqual((self.archive / target).read_bytes(), b"second")
        self.assertEqual((self.archive / historical_path).read_bytes(), b"first")
        self.assertEqual(second.events.get(kind="replaced").details["replacement_id"], second.replaced_by_id)
        self.assertEqual(second.replaced_by.events.get().kind, DocumentEvent.Kind.REGISTERED)
        call_command("document_reconcile", hash=True, stdout=StringIO())

    def test_replacement_recovers_atomic_commit(self):
        movement = self.replacement()
        registration = movement.replacement_registration
        with self.assertRaises(ValidationError):
            finish_registration(registration.pk)
        create = DocumentEvent.objects.create

        def fail_replacement_event(**kwargs):
            if kwargs["kind"] == DocumentEvent.Kind.REPLACED:
                raise RuntimeError("interrupted")
            return create(**kwargs)

        with (
            patch.object(DocumentEvent.objects, "create", side_effect=fail_replacement_event),
            self.assertRaises(RuntimeError),
        ):
            finish_reclassification(movement.pk)
        self.document.refresh_from_db()
        registration.refresh_from_db()
        self.assertIsNone(self.document.replaced_by_id)
        self.assertIsNone(registration.document_id)
        self.assertEqual(Document.objects.count(), 1)
        self.assertTrue(self.old.samefile(self.archive / movement.target_path))
        self.assertTrue((self.staging / f"{registration.pk.hex}.part").samefile(
            self.archive / registration.relative_path
        ))
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("document_reconcile", hash=True, stdout=output)
        self.assertNotIn("UNTRACKED_", output.getvalue())
        old = finish_reclassification(movement.pk)
        self.assertIsNotNone(old.replaced_by_id)
        self.assertEqual(DocumentEvent.objects.count(), 3)
        call_command("document_reconcile", hash=True, stdout=StringIO())

    def test_abandon_unapplied_movements_preserves_original_and_unlocks_document(self):
        for kind in (DocumentMovement.Kind.RECLASSIFIED, DocumentMovement.Kind.DELETED,
                     DocumentMovement.Kind.RESTORED):
            with self.subTest(kind=kind):
                if kind == DocumentMovement.Kind.RESTORED:
                    self.document = finish_reclassification(self.lifecycle(DocumentMovement.Kind.DELETED).pk)
                operation = self.prepare() if kind == DocumentMovement.Kind.RECLASSIFIED else self.lifecycle(kind)
                source = (self.trash if operation.source_deleted else self.archive) / operation.source_path
                target = (self.trash if operation.target_deleted else self.archive) / operation.target_path
                with (
                    patch.object(DocumentEvent.objects, "create", side_effect=RuntimeError("interrupted")),
                    self.assertRaises(RuntimeError),
                ):
                    finish_reclassification(operation.pk)
                self.assertTrue(source.samefile(target))
                command = ("--abandon", str(operation.pk), "--reason", "Операция больше не нужна")
                before = self.document.events.count()
                call_command("document_reclassifications", *command, stdout=StringIO())
                call_command("document_reclassifications", *command, stdout=StringIO())
                operation.refresh_from_db()
                self.document.refresh_from_db()
                self.assertTrue(operation.completed)
                self.assertFalse(operation.applied)
                self.assertIsNotNone(operation.abandoned_at)
                self.assertEqual(operation.abandon_reason, "Операция больше не нужна")
                self.assertEqual(self.document.relative_path, operation.source_path)
                self.assertEqual(self.document.is_deleted, operation.source_deleted)
                self.assertEqual(source.read_bytes(), b"original")
                self.assertFalse(target.exists())
                self.assertEqual(self.document.events.count(), before)
                self.assertFalse(self.document.pending_movements().exists())
                with self.assertRaises(CommandError):
                    call_command("document_reclassifications", "--resume", str(operation.pk))
                call_command("document_reconcile", hash=True, stdout=StringIO())
        restored = finish_reclassification(self.lifecycle(DocumentMovement.Kind.RESTORED).pk)
        self.assertFalse(restored.is_deleted)

    def test_abandon_requires_intact_source_and_never_removes_foreign_target(self):
        operation = self.prepare()
        target = self.archive / operation.target_path
        command = ("--abandon", str(operation.pk), "--reason", "Не удалось переместить")
        target.write_bytes(b"other")
        with self.assertRaises(CommandError):
            call_command("document_reclassifications", *command)
        self.assertEqual(target.read_bytes(), b"other")
        target.unlink()
        self.old.write_bytes(b"corrupted")
        with self.assertRaises(CommandError):
            call_command("document_reclassifications", *command)
        operation.refresh_from_db()
        self.assertFalse(operation.completed)
        self.assertIsNone(operation.abandoned_at)
        self.old.write_bytes(b"original")
        call_command("document_reclassifications", *command, stdout=StringIO())
        completed = self.prepare()
        finish_reclassification(completed.pk)
        with self.assertRaises(CommandError):
            call_command("document_reclassifications", "--abandon", str(completed.pk), "--reason", "Нельзя")
        call_command("document_reconcile", hash=True, stdout=StringIO())

    def test_abandon_unapplied_change_when_target_directory_disappeared(self):
        metadata = self.metadata("Новый отчёт")
        metadata.document_date = date(2026, 11, 30)
        operation = prepare_reclassification(
            actor=self.actor, document_id=self.document.pk, metadata=metadata,
        )
        parent = (self.archive / operation.target_path).parent
        parent.rmdir()
        command = ("--abandon", str(operation.pk), "--reason", "Каталог отсутствует")
        call_command("document_reclassifications", *command)
        call_command("document_reclassifications", *command)
        operation.refresh_from_db()
        self.document.refresh_from_db()
        self.assertTrue(operation.completed)
        self.assertFalse(operation.applied)
        self.assertEqual(operation.abandon_reason, "Каталог отсутствует")
        self.assertEqual(self.document.relative_path, operation.source_path)
        self.assertEqual(self.old.read_bytes(), b"original")
        self.assertFalse(parent.exists())
        self.assertEqual(self.document.events.count(), 1)
        call_command("document_reconcile", hash=True, stdout=StringIO())

    def test_abandon_unapplied_replacement_preserves_old_original(self):
        movement = self.replacement()
        registration = movement.replacement_registration
        staged = self.staging / f"{registration.pk.hex}.part"
        target = self.archive / movement.target_path
        command = ("--abandon", str(movement.pk), "--reason", "Новый оригинал утрачен")
        # Пока новый файл существует, даже оператор не может прекратить замену.
        with self.assertRaises(CommandError):
            call_command("document_reclassifications", *command)
        self.assertEqual(staged.read_bytes(), b"corrected original")
        staged.unlink()
        # Неудавшаяся публикация старого префикса не должна уничтожить чужой файл.
        target.write_bytes(b"other")
        with self.assertRaises(CommandError):
            call_command("document_reclassifications", *command)
        self.assertEqual(target.read_bytes(), b"other")
        registration.refresh_from_db()
        self.assertIsNone(registration.abandoned_at)
        target.unlink()
        # Воспроизводим промежуточную ссылку, оставшуюся после отката БД.
        target.hardlink_to(self.old)
        self.assertTrue(target.samefile(self.old))
        call_command("document_reclassifications", *command)
        call_command("document_reclassifications", *command)
        movement.refresh_from_db()
        registration.refresh_from_db()
        self.document.refresh_from_db()
        self.assertTrue(movement.completed)
        self.assertFalse(movement.applied)
        self.assertIsNotNone(registration.abandoned_at)
        self.assertIsNone(registration.document_id)
        self.assertIsNone(self.document.replaced_by_id)
        self.assertEqual(self.old.read_bytes(), b"original")
        self.assertFalse(target.exists())
        self.assertEqual(self.document.events.count(), 1)
        with self.assertRaises(CommandError):
            call_command("document_reclassifications", "--resume", str(movement.pk))
        call_command("document_reconcile", hash=True, stdout=StringIO())
        # Старый документ не заблокирован: новая полноценная замена допустима.
        new_movement = self.replacement()
        old = finish_reclassification(new_movement.pk)
        self.assertIsNotNone(old.replaced_by_id)
        call_command("document_reconcile", hash=True, stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("document_reclassifications", "--abandon", str(new_movement.pk), "--reason", "Нельзя")

    def test_replacement_cleanup_failure_is_resumable(self):
        movement = self.replacement()
        with (
            patch("documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted")),
            self.assertRaises(OSError),
        ):
            finish_reclassification(movement.pk)
        movement.refresh_from_db()
        self.assertTrue(movement.applied)
        self.assertFalse(movement.completed)
        self.assertEqual(Document.objects.count(), 2)
        finish_reclassification(movement.pk)
        self.assertEqual(DocumentEvent.objects.count(), 3)
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True, stdout=StringIO())


    def replacement_form(self):
        self.actor.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="add_document",
        ))
        self.client.force_login(self.actor)
        url = reverse("documents:replace", args=[self.document.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"]["title"].value(), self.document.title)
        return url, {
            "registration_key": response.context["form"]["registration_key"].value(),
            "document_type": self.kind.pk, "direction": self.direction.pk,
            "title": self.document.title, "organization_scope": "common",
            "document_date": "2026-12-14", "reason": "Исправление файла",
        }

    def post_replacement(self, url, fields, content=b"corrected"):
        return self.client.post(url, {
            **fields, "original": SimpleUploadedFile("corrected.txt", content),
        })

    @override_settings(DOCUMENTS_MAX_ORIGINAL_BYTES=1024**2)
    def test_replacement_size_contract(self):
        url, fields = self.replacement_form()
        self.assertEqual(self.post_replacement(url, fields, b"x" * (1024**2 + 1)).status_code, 400)
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertFalse(DocumentMovement.objects.exists())
        self.assertEqual(self.post_replacement(url, fields, b"x" * 1024**2).status_code, 302)
        self.assertEqual(DocumentRegistration.objects.count(), 2)
        self.assertFalse(list(self.staging.iterdir()))

    def test_http_replacement_and_retry(self):
        url, fields = self.replacement_form()
        self.assertEqual(self.post_replacement(url, fields, b"original").status_code, 400)
        self.assertEqual(self.post_replacement(url, {**fields, "reason": " "}).status_code, 400)
        response = self.post_replacement(url, fields)
        self.assertEqual(response.status_code, 302)
        self.document.refresh_from_db()
        new = self.document.replaced_by
        self.assertEqual(response.url, reverse("documents:detail", args=[new.pk]))
        self.assertEqual(self.post_replacement(url, fields).url, response.url)
        self.assertEqual(self.post_replacement(url, {**fields, "reason": "Иная"}).status_code, 409)
        self.assertEqual(self.post_replacement(url, fields, b"changed").status_code, 409)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(DocumentEvent.objects.count(), 3)
        self.assertFalse(list(self.staging.iterdir()))
        old_detail = self.client.get(reverse("documents:detail", args=[self.document.pk]))
        self.assertContains(old_detail, "Оригинал заменён")
        self.assertNotContains(old_detail, "Заменить оригинал")
        self.assertContains(old_detail, reverse("documents:delete", args=[self.document.pk]))
        self.assertContains(self.client.get(response.url), "Взамен документа")
        self.assertContains(self.client.get(reverse("documents:index")), "Заменён")
        self.assertRedirects(self.client.get(url), reverse("documents:detail", args=[self.document.pk]))

    def test_http_replacement_duplicate_confirmation_bound_to_action(self):
        url, fields = self.replacement_form()
        other = self.metadata("Другой отчёт")
        other.original_filename = "other.txt"
        other.registered_by = self.actor
        other = register_employee_original(
            actor=self.actor, document=other, staged=stage_upload(self.staging, [b"corrected"]),
        )
        conflict = self.post_replacement(url, fields)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(list(conflict.context["duplicates"]), [other])
        fields["confirmation"] = conflict.context["confirmation"]
        self.assertEqual(self.post_replacement(url, {**fields, "reason": "Иная"}).status_code, 400)
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(self.post_replacement(url, fields).status_code, 302)
        self.assertEqual(Document.objects.count(), 3)
        self.assertFalse(list(self.staging.iterdir()))

    def test_http_replacement_stale_form_and_permissions(self):
        self.client.force_login(self.actor)
        url = reverse("documents:replace", args=[self.document.pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        url, fields = self.replacement_form()
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.actor)
        self.assertEqual(csrf.post(url, fields).status_code, 403)
        self.assertEqual(self.post_replacement(
            reverse("documents:register"), fields,
        ).status_code, 400)
        finish_reclassification(self.prepare().pk)
        self.assertEqual(self.post_replacement(url, fields).status_code, 409)
        self.assertEqual(Document.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))

    def test_http_replacement_retry_after_cleanup_failure(self):
        url, fields = self.replacement_form()
        with patch(
            "documents.reclassification.remove_previous_archive_link", side_effect=OSError("interrupted"),
        ):
            self.assertEqual(self.post_replacement(url, fields).status_code, 503)
        self.document.refresh_from_db()
        new = self.document.replaced_by
        self.assertTrue(new)
        detail = reverse("documents:detail", args=[new.pk])
        self.assertContains(self.client.get(detail), "Перемещение оригинала ещё не завершено")
        self.assertNotContains(self.client.get(detail), "Заменить оригинал")
        self.assertEqual(self.post_replacement(url, fields).url, detail)
        self.assertEqual(DocumentEvent.objects.count(), 3)
        self.assertFalse(list(self.staging.iterdir()))
