from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase
from django.utils import timezone

from documents import batch, corrections, services
from documents.models import ArchiveOperation, ArchiveState, Document
from tests.test_documents import CONTENT, ArchiveFixture
from work import services as work_services
from work.models import EventKind, WorkStatus


class ArchiveRecoveryGateTests(ArchiveFixture, TransactionTestCase):
    def deactivate_actor(self):
        coworker = get_user_model().objects.create_user(username="current-assignee")
        self.work.assignee = coworker
        self.work.save(update_fields=["assignee"])
        self.actor.is_active = False
        self.actor.save(update_fields=["is_active"])
        return coworker

    def close(self, actor):
        work_services.act(
            actor, self.work.pk, uuid4(), self.work.revision, EventKind.COMPLETED,
            text="Работа завершена", completed_on=timezone.localdate(),
        )

    def test_operator_can_withdraw_an_uncommitted_publication_after_author_deactivation(self):
        key = uuid4()
        operation = self.interrupted(key)
        replacement = self.deactivate_actor()
        with self.assertRaises(PermissionDenied):
            services.recover(key)
        with self.assertRaises(ValidationError):
            self.close(replacement)
        target = self.archive / operation.target_path
        staged = self.staging / key.hex
        self.assertTrue(target.samefile(staged))

        for _ in range(2):
            call_command("reconcile_archive", str(key), abort=True, reason="Автор недоступен", stdout=StringIO())
        operation.refresh_from_db()
        self.assertEqual(operation.state, ArchiveState.ABORTED)
        self.assertEqual(operation.reason, "Автор недоступен")
        self.assertFalse(target.exists())
        self.assertEqual(staged.read_bytes(), CONTENT)
        self.assertFalse(Document.objects.exists())
        self.close(replacement)

    def test_operator_can_withdraw_an_uncommitted_move_but_preserves_a_foreign_target(self):
        document = self.upload()
        key = uuid4()
        data = {**corrections.current_values(document), "organizations": []}
        target_path = corrections.proposed_path(document, key, data, corrections.classifiers(data))
        with (
            patch("documents.corrections.commit_move", side_effect=RuntimeError("DB rollback")),
            self.assertRaisesMessage(RuntimeError, "DB rollback"),
        ):
            corrections.correct(self.actor, document.pk, key, document.revision, data, "Перемещение", target=target_path)
        self.deactivate_actor()
        with self.assertRaises(PermissionDenied):
            services.recover(key)
        source = self.archive / document.relative_path
        target = self.archive / target_path
        self.assertTrue(target.samefile(source))
        target.unlink()
        target.write_bytes(CONTENT)
        with self.assertRaises(CommandError):
            call_command("reconcile_archive", str(key), abort=True, reason="Автор недоступен", stderr=StringIO())
        self.assertEqual(target.read_bytes(), CONTENT)
        self.assertEqual(source.read_bytes(), CONTENT)
        self.assertEqual(ArchiveOperation.objects.get(pk=key).state, ArchiveState.PENDING)
        target.unlink()
        target.hardlink_to(source)
        call_command("reconcile_archive", str(key), abort=True, reason="Автор недоступен", stdout=StringIO())
        document.refresh_from_db()
        self.assertEqual(ArchiveOperation.objects.get(pk=key).state, ArchiveState.ABORTED)
        self.assertFalse(target.exists())
        self.assertEqual((self.archive / document.relative_path).read_bytes(), CONTENT)
        self.assertEqual(document.revision, 1)
        self.assertFalse(document.events.exists())

    def test_operator_can_release_group_owned_by_deactivated_actor_and_keep_registered_original(self):
        confirmed = uuid4()
        interrupted = uuid4()
        key = uuid4()
        publish = services.storage.published_original

        def fail_second(archive, staging, operation):
            if operation.payload["data"]["original_filename"] == "interrupted.pdf":
                raise OSError("Перерыв")
            return publish(archive, staging, operation)

        with patch("documents.storage.published_original", side_effect=fail_second), self.assertLogs("documents.batch"):
            registration, _ = batch.submit(
                self.actor, key, [
                    (confirmed, self.data(), SimpleUploadedFile("confirmed.pdf", CONTENT)),
                    (interrupted, self.data(), SimpleUploadedFile("interrupted.pdf", b"staged original")),
                ], work_id=self.work.pk,
            )
        replacement = self.deactivate_actor()
        with self.assertRaises(PermissionDenied):
            batch.resume(self.actor, key)
        with self.assertRaises(ValidationError):
            self.close(replacement)
        original = self.work.document_links.get().document
        with self.assertRaises(CommandError):
            call_command(
                "reconcile_archive", str(original.archive_operations.get().pk),
                abort=True, reason="Уже зарегистрировано", stderr=StringIO(),
            )

        for _ in range(2):
            call_command("reconcile_archive", str(key), abort_batch=True, reason="Автор недоступен", stdout=StringIO())
        registration.refresh_from_db()
        self.assertFalse(registration.active)
        self.assertEqual([item["state"] for item in batch.item_states(registration)], ["registered", "discarded"])
        operation = ArchiveOperation.objects.get(work=self.work, state=ArchiveState.ABORTED)
        self.assertEqual((self.staging / operation.pk.hex).read_bytes(), b"staged original")
        self.assertEqual((self.archive / original.relative_path).read_bytes(), CONTENT)
        self.assertEqual(self.work.document_links.count(), 1)
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.OPEN)
        self.close(replacement)
