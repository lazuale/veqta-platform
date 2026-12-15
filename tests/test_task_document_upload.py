from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import StringIO
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from directories.models import Direction, Organization
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentMovement,
    DocumentRegistration,
    DocumentType,
)
from documents.reclassification import prepare_lifecycle_movement
from documents.registration import finish_registration
from documents.storage import stage_upload
from tasks.document_operations import register_task_original
from tasks.models import Notification, Task, TaskDocumentRegistration, TaskEvent, TaskStatus
from tasks.notifications import deliver_event
from tasks.services import TaskConflict, TaskStateConflict, apply_command, register_task


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class TaskDocumentUploadTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        (root / "trash").mkdir()
        for module in ("documents.views", "documents.registration",
                       "documents.management.commands.document_reconcile"):
            guard = patch(f"{module}.storage_roots", return_value=(self.archive, self.staging))
            guard.start()
            self.addCleanup(guard.stop)
        self.actor = get_user_model().objects.create_user(username="employee")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "add_document"),
        ), *Permission.objects.filter(
            content_type__app_label="tasks", codename__in=("view_task", "add_task"),
        ))
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        ArchivePolicy.objects.create(direction=self.direction, folder="02. ГСМ", monthly=True)
        self.organization = Organization.objects.create(name="Организация", external_id="org-a")
        self.task = register_task(
            actor=self.actor, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
            result="", organizations=[self.organization], title="Проверка", description="Поручение",
            direction=self.direction, period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31), due_at=None, priority=1,
        )
        self.client.force_login(self.actor)
        self.url = reverse("task_document_register", args=[self.task.pk])

    def ticket(self):
        form = self.client.get(self.url).context["form"]
        self.assertEqual(form["direction"].value(), self.direction.pk)
        self.assertEqual(form["period_start"].value(), self.task.period_start)
        self.assertEqual(form["organization_scope"].value(), "organizations")
        return form["registration_key"].value()

    def post(self, ticket, *, content=b"original", **overrides):
        return self.client.post(self.url, {
            "registration_key": ticket, "document_type": self.kind.pk,
            "title": "Отчёт ГСМ", "direction": self.direction.pk,
            "organization_scope": "organizations", "organizations": [self.organization.pk],
            "period_start": "2026-12-01", "period_end": "2026-12-31", "role": "basis",
            "original": SimpleUploadedFile("source.txt", content), **overrides,
        })

    @override_settings(DOCUMENTS_MAX_ORIGINAL_BYTES=1024**2)
    def test_linked_original_size_contract(self):
        ticket = self.ticket()
        self.assertEqual(self.post(ticket, content=b"x" * (1024**2 + 1)).status_code, 400)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertEqual(self.post(ticket, content=b"x" * 1024**2).status_code, 302)
        self.assertEqual(self.task.document_links.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))

    def test_notification_atomic_file_recovery(self):
        uploader = get_user_model().objects.create_user(username="uploader")
        uploader.user_permissions.add(*self.actor.user_permissions.all())
        self.client.force_login(uploader)
        ticket = self.ticket()

        def fail_after_notice(event):
            deliver_event(event)
            raise OSError("notification transaction interrupted")

        with patch("tasks.notifications.deliver_event", side_effect=fail_after_notice):
            self.assertEqual(self.post(ticket).status_code, 503)
        intent = TaskDocumentRegistration.objects.get()
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(self.task.document_links.exists())
        with patch.object(Path, "unlink", side_effect=OSError("cleanup interrupted")), self.assertRaises(CommandError):
            call_command("task_document_registrations", "--resume", str(intent.pk))
        self.assertEqual(Document.objects.count(), 1)
        notice = Notification.objects.get()
        self.assertEqual(notice.recipient_id, self.actor.pk)
        self.assertEqual(notice.event.actor_id, uploader.pk)
        self.assertEqual(notice.event.kind, TaskEvent.Kind.DOCUMENT_ATTACHED)
        call_command("task_document_registrations", "--resume", str(intent.pk))
        call_command("task_document_registrations", "--resume", str(intent.pk))
        self.assertEqual(self.post(ticket).status_code, 302)
        self.assertEqual(Notification.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))

    def test_context_registration_and_retry(self):
        ticket = self.ticket()
        result = self.post(ticket)
        self.assertRedirects(result, reverse("tasks:detail", args=[self.task.pk]))
        document = Document.objects.get()
        self.assertEqual(self.task.document_links.get().document_id, document.pk)
        self.assertEqual(self.task.document_links.get().role, "basis")
        self.assertEqual((self.archive / document.relative_path).read_bytes(), b"original")
        self.assertEqual(self.post(ticket).status_code, 302)
        self.assertEqual(self.post(ticket, role="result").status_code, 409)
        self.assertEqual(Document.objects.count(), 1)
        event = self.task.events.get(kind="document_attached")
        self.assertEqual(event.actor_id, document.registered_by_id)
        self.assertEqual(event.details, {
            "version": 1, "document_id": document.pk, "role": "basis",
            "document_title": document.title, "document_sha256": document.sha256,
            "registration_id": str(TaskDocumentRegistration.objects.get().pk),
        })
        self.assertFalse(list(self.staging.iterdir()))
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 2)

    def test_duplicate_confirmation_and_stale_task(self):
        self.assertEqual(self.post(self.ticket()).status_code, 302)
        ticket = self.ticket()
        conflict = self.post(ticket)
        self.assertEqual(conflict.status_code, 409)
        confirmation = conflict.context["confirmation"]
        self.assertEqual(self.post(ticket, role="result", confirmation=confirmation).status_code, 400)
        self.assertEqual(self.post(ticket, confirmation=confirmation).status_code, 302)
        ticket = self.ticket()
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.EDITED,
            version=self.task.version, command_key=uuid4(), changes={"title": "Уточнение"},
        )
        self.assertEqual(self.post(ticket, content=b"changed").status_code, 409)
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(Document.objects.count(), 2)

    def test_atomic_recovery_and_guard_against_closing(self):
        ticket = self.ticket()
        with patch.object(TaskEvent.objects, "create", side_effect=OSError("interrupted")):
            self.assertEqual(self.post(ticket).status_code, 503)
        intent = TaskDocumentRegistration.objects.get()
        with transaction.atomic(), self.assertRaisesMessage(TypeError, "unexpected keyword argument 'task_id'"):
            finish_registration(intent.pk, task_id=intent.task_id, record_link=lambda document: None)
        registration = DocumentRegistration.objects.get(pk=intent.pk)
        self.assertIsNone(registration.document_id)
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(DocumentEvent.objects.count(), 0)
        self.assertFalse(self.task.document_links.exists())
        self.assertFalse(self.task.events.filter(kind=TaskEvent.Kind.DOCUMENT_ATTACHED).exists())
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 1)
        self.assertTrue((self.staging / f"{intent.pk.hex}.part").samefile(
            self.archive / registration.relative_path
        ))
        with self.assertRaises(ValidationError):
            finish_registration(intent.pk)
        with self.assertRaisesMessage(CommandError, "Используйте task_document_registrations"):
            call_command("document_registrations", "--abandon", str(intent.pk), "--reason", "Чужой контекст")
        card = self.client.get(reverse("tasks:detail", args=[self.task.pk]))
        self.assertIsNone(card.context["complete"])
        self.assertNotContains(card, reverse("tasks:command", args=[self.task.pk, "cancelled"]))
        self.assertNotContains(card, reverse("tasks:command", args=[self.task.pk, "deleted"]))
        for kind in (TaskEvent.Kind.COMPLETED, TaskEvent.Kind.CANCELLED, TaskEvent.Kind.DELETED):
            with self.assertRaises(TaskConflict):
                apply_command(
                    task_id=self.task.pk, actor=self.actor, kind=kind,
                    version=1, command_key=uuid4(), text="Закрытие",
                )
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMMENT,
            version=1, command_key=uuid4(), text="Уточнение",
        )
        call_command("task_document_registrations", "--resume", str(intent.pk))
        call_command("task_document_registrations", "--resume", str(intent.pk))
        self.assertEqual(self.post(ticket).status_code, 302)
        registration.refresh_from_db()
        self.assertEqual(self.task.document_links.get().document_id, registration.document_id)
        event = self.task.events.get(kind=TaskEvent.Kind.DOCUMENT_ATTACHED)
        self.assertEqual(event.details["registration_id"], str(intent.pk))
        self.assertEqual(event.details["document_id"], registration.document_id)
        self.assertEqual(DocumentEvent.objects.get().document_id, registration.document_id)
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 2)
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True)
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
            version=self.task.version, command_key=uuid4(), text="Готово",
        )

    def test_linked_registration_rejects_revoked_permission(self):
        metadata = Document(
            title="Отчёт ГСМ", document_type=self.kind, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14), original_filename="source.txt",
        )
        staged = stage_upload(self.staging, [b"original"])
        context = {"task_id": self.task.pk, "version": self.task.version, "role": "basis"}
        for app, codename in (("tasks", "view_task"), ("documents", "add_document")):
            permission = Permission.objects.get(content_type__app_label=app, codename=codename)
            self.assertTrue(self.actor.has_perm(f"{app}.{codename}"))
            self.actor.user_permissions.remove(permission)
            with self.subTest(permission=codename), self.assertRaises(PermissionDenied):
                register_task_original(actor=self.actor, document=metadata, staged=staged, context=context)
            self.actor.user_permissions.add(permission)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(TaskDocumentRegistration.objects.exists())
        self.assertFalse(self.task.document_links.exists())
        self.assertEqual(self.task.events.order_by("pk").last().kind, TaskEvent.Kind.TAKEN)
        self.assertTrue(staged.path.is_file())

    def test_operator_abandon_only_missing_files_and_unlock_task(self):
        ticket = self.ticket()
        with patch("documents.registration._publish_registration", side_effect=OSError("interrupted")):
            self.assertEqual(self.post(ticket).status_code, 503)
        intent = TaskDocumentRegistration.objects.get()
        registration = intent.registration
        staged = self.staging / f"{intent.pk.hex}.part"
        destination = self.archive / registration.relative_path
        staged.write_bytes(b"damaged")
        with self.assertRaises(CommandError):
            call_command("task_document_registrations", "--abandon", str(intent.pk), "--reason", "Утрата")
        self.assertEqual(staged.read_bytes(), b"damaged")
        staged.unlink()
        destination.write_bytes(b"other")
        with self.assertRaises(CommandError):
            call_command("task_document_registrations", "--abandon", str(intent.pk), "--reason", "Утрата")
        self.assertEqual(destination.read_bytes(), b"other")
        destination.unlink()
        destination.parent.rmdir()
        with self.assertRaises(TaskConflict):
            apply_command(
                task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
                version=1, command_key=uuid4(), text="Готово",
            )
        command = ("--abandon", str(intent.pk), "--reason", "Утрата")
        call_command("task_document_registrations", *command)
        self.assertFalse(destination.parent.exists())
        registration.refresh_from_db()
        abandoned_at = registration.abandoned_at
        self.assertIsNotNone(abandoned_at)
        self.assertEqual(registration.abandon_reason, "Утрата")
        call_command("task_document_registrations", *command)
        registration.refresh_from_db()
        self.assertEqual(registration.abandoned_at, abandoned_at)
        self.assertIsNone(registration.document_id)
        with self.assertRaises(CommandError):
            call_command("task_document_registrations", "--resume", str(intent.pk))
        self.assertEqual(self.post(ticket).status_code, 409)
        self.assertFalse(list(self.staging.iterdir()))
        output = StringIO()
        call_command("task_document_registrations", stdout=output)
        self.assertNotIn(str(intent.pk), output.getvalue())
        # Новый UUID может зарегистрировать те же байты и занять прежний путь.
        self.assertEqual(self.post(self.ticket()).status_code, 302)
        self.assertEqual(Document.objects.get().relative_path, registration.relative_path)
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
            version=self.task.version, command_key=uuid4(), text="Готово",
        )
        call_command("document_reconcile", hash=True)

    def test_operator_reports_committed_registration_with_failed_cleanup(self):
        with patch.object(Path, "unlink", side_effect=OSError("cleanup interrupted")):
            self.assertEqual(self.post(self.ticket()).status_code, 302)
            intent = TaskDocumentRegistration.objects.get()
            self.assertIsNotNone(intent.registration.document_id)
            with self.assertRaisesMessage(
                CommandError, f"Документ {intent.registration.document_id} зарегистрирован, но staging требует проверки",
            ):
                call_command("task_document_registrations", "--resume", str(intent.pk))
        self.assertTrue((self.staging / f"{intent.pk.hex}.part").exists())
        output = StringIO()
        call_command("task_document_registrations", "--resume", str(intent.pk), stdout=output)
        self.assertIn("Оригинал подтверждён, staging отсутствует", output.getvalue())
        self.assertEqual(self.task.document_links.count(), 1)
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True)

    def batch_ticket(self):
        response = self.client.get(reverse("task_document_register_batch", args=[self.task.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["common"]["direction"].value(), self.direction.pk)
        return response.context["ticket"]

    def batch_post(self, ticket, **overrides):
        return self.client.post(reverse("task_document_register_batch", args=[self.task.pk]), {
            "batch_ticket": ticket, "document_type": self.kind.pk,
            "title": "Общий отчёт", "direction": self.direction.pk,
            "organization_scope": "organizations", "organizations": [self.organization.pk],
            "period_start": "2026-12-01", "period_end": "2026-12-31", "role": "material",
            "form-TOTAL_FORMS": "3", "form-INITIAL_FORMS": "0", **overrides,
        })

    def test_batch_partial_duplicate_and_retry_preserves_task_context(self):
        ticket = self.batch_ticket()
        response = self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"same"),
            "form-1-original": SimpleUploadedFile("second.txt", b"same"),
            "form-2-original": SimpleUploadedFile("third.txt", b"distinct"),
            "form-2-title": "Уточнение",
        })
        self.assertEqual(response.status_code, 409)
        rows = response.context["originals"].forms
        self.assertEqual(rows[0].result["status"], 302)
        self.assertEqual(rows[2].result["status"], 302)
        confirmation = rows[1].result["confirmation"]
        self.assertEqual(self.task.document_links.count(), 2)
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 3)

        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMMENT,
            version=1, command_key=uuid4(), text="Дополнение к работе",
        )
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 3)

        def retry(**overrides):
            return self.batch_post(ticket, **({
                "form-1-original": SimpleUploadedFile("second.txt", b"same"),
                "form-1-confirmation": confirmation,
            } | overrides))

        self.assertEqual(retry(role="result").status_code, 400)
        accepted = retry()
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.context["originals"].forms[0].result["status"], 302)
        self.assertEqual(accepted.context["originals"].forms[2].result["status"], 302)
        self.assertEqual(retry().status_code, 200)
        self.assertEqual(Document.objects.count(), 3)
        self.assertEqual(DocumentRegistration.objects.count(), 3)
        self.assertEqual(self.task.document_links.filter(role="material").count(), 3)
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), 3)
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 4)
        self.assertEqual(Document.objects.get(original_filename="third.txt").title, "Уточнение")
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True)

    def test_batch_cannot_change_role_after_first_intent(self):
        ticket = self.batch_ticket()
        self.assertEqual(self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"first"),
        }).status_code, 200)
        # Второй файл ещё не принят: нет подтверждения дубликата, которое
        # раньше случайно защищало только частный сценарий повтора.
        response = self.batch_post(ticket, role="result", **{
            "form-1-original": SimpleUploadedFile("second.txt", b"second"),
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertEqual(self.task.document_links.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(self.batch_post(ticket, **{
            "form-1-original": SimpleUploadedFile("second.txt", b"second"),
        }).status_code, 200)
        self.assertEqual(DocumentRegistration.objects.count(), 2)
        self.assertEqual(self.task.document_links.filter(role="material").count(), 2)
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), 2)
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 3)
        call_command("document_reconcile", hash=True)

    def test_concurrent_registration_and_completion_accept_only_one(self):
        ticket = self.ticket()
        barrier = Barrier(2)

        def upload():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return self.post(ticket).status_code
            finally:
                connections.close_all()

        def complete():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                apply_command(
                    task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
                    version=1, command_key=uuid4(), text="Готово",
                )
                return True
            except TaskConflict:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            upload_future = pool.submit(upload)
            complete_future = pool.submit(complete)
            uploaded, completed = upload_future.result(timeout=30), complete_future.result(timeout=30)
        self.assertIn((uploaded, completed), [(302, False), (409, True)])
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 2)
        self.assertEqual(self.task.status, TaskStatus.COMPLETED if completed else TaskStatus.IN_PROGRESS)
        self.assertEqual(self.task.events.filter(kind="completed").count(), int(completed))
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), int(not completed))
        self.assertEqual(self.task.document_links.count(), int(not completed))
        self.assertEqual(DocumentRegistration.objects.count(), int(not completed))
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True)

    def test_completed_registration_rechecks_archive_movement_after_lock(self):
        self.assertEqual(self.post(self.ticket()).status_code, 302)
        document = Document.objects.get()
        self.actor.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="change_document",
        ))
        key = uuid4()
        worker_pid = SimpleQueue()

        def register_completed():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    worker_pid.put(cursor.fetchone()[0])
                return register_task(
                    actor=self.actor, registration_key=key, status=TaskStatus.COMPLETED,
                    result="", result_document_ids=[document.pk], organizations=[], title="Выполнено",
                    description="Поручение", direction=self.direction, period_start=None, period_end=None,
                    due_at=None, priority=1,
                )
            finally:
                connections.close_all()

        create_movement = DocumentMovement.objects.create
        with ThreadPoolExecutor(max_workers=1) as pool:
            attempted = None

            def wait_for_registration(**fields):
                nonlocal attempted
                movement = create_movement(**fields)
                attempted = pool.submit(register_completed)
                pid = worker_pid.get(timeout=5)
                deadline = monotonic() + 5
                with connection.cursor() as cursor:
                    while monotonic() < deadline:
                        cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                        if cursor.fetchone()[0]:
                            return movement
                        if attempted.done():
                            break
                        sleep(0.01)
                self.fail("Регистрация результата должна дождаться блокировки оригинала.")

            with (
                patch("documents.reclassification.storage_roots", return_value=(self.archive, self.staging)),
                patch.object(DocumentMovement.objects, "create", side_effect=wait_for_registration),
            ):
                prepare_lifecycle_movement(
                    actor=self.actor, document_id=document.pk, kind=DocumentMovement.Kind.DELETED, reason="Ошибка",
                )
            with self.assertRaisesMessage(TaskStateConflict, "перемещение не завершено"):
                attempted.result(timeout=10)
        self.assertFalse(Task.objects.filter(registration_key=key).exists())

    def test_batch_rejects_external_task_version_change(self):
        ticket = self.batch_ticket()
        self.assertEqual(self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"first"),
        }).status_code, 200)
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.EDITED,
            version=self.task.version, command_key=uuid4(), changes={"title": "Изменился контекст"},
        )
        response = self.batch_post(ticket, **{
            "form-1-original": SimpleUploadedFile("second.txt", b"second"),
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.context["originals"].forms[0].result["status"], 302)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(self.task.document_links.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))

    def test_batch_recovers_failed_position_without_repeating_successes(self):
        uploader = get_user_model().objects.create_user(username="batch-uploader")
        uploader.user_permissions.add(*self.actor.user_permissions.all())
        self.client.force_login(uploader)
        ticket = self.batch_ticket()
        create_event = TaskEvent.objects.create
        failed = False

        def fail_first(**kwargs):
            nonlocal failed
            if kwargs["kind"] == TaskEvent.Kind.DOCUMENT_ATTACHED and not failed:
                failed = True
                raise OSError("interrupted")
            return create_event(**kwargs)

        with patch.object(TaskEvent.objects, "create", side_effect=fail_first):
            response = self.batch_post(ticket, **{
                "form-0-original": SimpleUploadedFile("first.txt", b"first"),
                "form-1-original": SimpleUploadedFile("second.txt", b"second"),
            })
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.context["originals"].forms[1].result["status"], 302)
        self.assertEqual(Notification.objects.filter(recipient=self.actor, event__task=self.task).count(), 1)
        intent = TaskDocumentRegistration.objects.get(registration__document__isnull=True)
        call_command("task_document_registrations", "--resume", str(intent.pk))
        retry = self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"first"),
        })
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(self.task.document_links.count(), 2)
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), 2)
        self.assertEqual(Notification.objects.filter(recipient=self.actor, event__task=self.task).count(), 2)
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True)
