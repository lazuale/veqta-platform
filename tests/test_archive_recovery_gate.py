from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase
from django.utils import timezone

from documents import corrections, services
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

    def test_operator_can_abort_one_failed_publication_without_losing_confirmed_original(self):
        original = self.upload()
        key = uuid4()
        with patch("documents.services.commit_document", side_effect=RuntimeError("DB rollback")), self.assertRaises(RuntimeError):
            self.upload(key, content=b"staged original")
        replacement = self.deactivate_actor()
        with self.assertRaises(PermissionDenied):
            services.recover(key)
        with self.assertRaises(ValidationError):
            self.close(replacement)
        for _ in range(2):
            call_command("reconcile_archive", str(key), abort=True, reason="Автор недоступен", stdout=StringIO())
        operation = ArchiveOperation.objects.get(pk=key)
        self.assertEqual(operation.state, ArchiveState.ABORTED)
        self.assertEqual((self.staging / key.hex).read_bytes(), b"staged original")
        self.assertEqual((self.archive / original.relative_path).read_bytes(), CONTENT)
        self.assertEqual(self.work.document_links.count(), 1)
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.OPEN)
        self.close(replacement)
