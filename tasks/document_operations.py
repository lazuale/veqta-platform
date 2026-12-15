"""Операции Tasks со связанными оригиналами."""

from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from config.auth import active_actor
from documents.models import Document
from documents.registration import (
    RegistrationConflict,
    abandon_registration,
    accept_original,
    batch_registration_keys,
    finish_registration,
)

from .models import DocumentRole, Task, TaskDocument, TaskDocumentRegistration, TaskEvent
from .services import OPEN_STATUSES, TaskConflict, can_complete


def _record_document_link(*, task, document, actor_id, kind, role, text="", command_key=None, registration_id=None):
    """Изменяет связь и журнал под блокировками вызывающей транзакции."""
    links = TaskDocument.objects.filter(task=task, document=document, role=role)
    if kind == TaskEvent.Kind.DOCUMENT_ATTACHED:
        if links.exists():
            raise TaskConflict("Документ уже прикреплён с этим назначением.")
        TaskDocument.objects.create(task=task, document=document, role=role)
    elif kind == TaskEvent.Kind.DOCUMENT_DETACHED:
        if not links.exists():
            raise TaskConflict("Связь уже отсутствует.")
        links.delete()
    else:
        raise TaskConflict("Недопустимое изменение связи.")
    details = {
        "version": task.version, "document_id": document.pk, "role": role,
        "document_title": document.title, "document_sha256": document.sha256,
    }
    if registration_id is not None:
        details["registration_id"] = str(registration_id)
    task.version += 1
    task.save(update_fields=["version"])
    TaskEvent.objects.create(
        task=task, actor_id=actor_id, kind=kind, text=text, command_key=command_key, details=details,
    )


@transaction.atomic
def change_task_document(
    *, task_id, actor, kind, version, command_key, document_id, role, text="",
):
    """Сквозная транзакция: только связь и история, без файловых операций."""
    task = Task.objects.select_for_update().get(pk=task_id)
    actor = active_actor(actor, "tasks.view_task", "documents.view_document")
    text = text.strip()
    attaching = kind == TaskEvent.Kind.DOCUMENT_ATTACHED
    if (
        kind not in (TaskEvent.Kind.DOCUMENT_ATTACHED, TaskEvent.Kind.DOCUMENT_DETACHED)
        or not command_key or version < 1 or role not in DocumentRole.values
        or (attaching and text) or (not attaching and not text)
    ):
        raise TaskConflict("Недопустимое действие или отсутствует причина исключения.")
    details = {"version": version, "document_id": document_id, "role": role}
    previous = task.events.filter(actor=actor, command_key=command_key).first()
    if previous:
        if previous.kind != kind or previous.text != text or any(
            previous.details.get(key) != value for key, value in details.items()
        ):
            raise TaskConflict("Ключ действия уже использован с другими данными.")
        return task
    if task.deleted_at is not None or task.status not in OPEN_STATUSES:
        raise TaskConflict("Изменить связи можно только по открытой неудалённой задаче.")
    if not attaching and not can_complete(actor, task):
        raise PermissionDenied
    if task.version != version:
        raise TaskConflict("Задача изменилась. Проверьте её актуальное состояние.")
    # Блокируем тот же Document, что и операции архивного жизненного цикла.
    document = Document.objects.select_for_update().get(pk=document_id)
    if attaching and (document.is_deleted or document.pending_movements().exists()):
        raise TaskConflict("Оригинал удалён или его перемещение ещё не завершено.")
    _record_document_link(
        task=task, document=document, actor_id=actor.pk, kind=kind,
        role=role, text=text, command_key=command_key,
    )
    return task


def _batch_keys(context):
    if not context.get("batch_key"):
        return ()
    return batch_registration_keys(UUID(context["batch_key"]))


def register_task_original(*, actor, document, staged, context, organization_ids=(), confirmed_duplicate_ids=()):
    """Принимает оригинал и контекст задачи одной транзакцией, затем публикует."""
    with transaction.atomic(durable=True):
        task = Task.objects.select_for_update().get(pk=context["task_id"])
        actor = active_actor(actor, "tasks.view_task")
        if task.deleted_at is not None or task.status not in OPEN_STATUSES:
            raise RegistrationConflict("Регистрация доступна только по открытой неудалённой задаче.")
        expected_version = context["version"]
        keys = _batch_keys(context)
        if keys:
            if staged.registration_key not in keys:
                raise RegistrationConflict("Оригинал не относится к этой группе.")
            batch_intents = TaskDocumentRegistration.objects.filter(pk__in=keys)
            if batch_intents.exclude(
                task=task, task_version=context["version"], role=context["role"],
                registration__payload__registered_by_id=actor.pk,
            ).exists():
                raise RegistrationConflict("Назначение или контекст группы уже зафиксированы. Откройте новую форму.")
            expected_version += batch_intents.filter(registration__document__isnull=False).count()
        if task.version != expected_version or context["role"] not in DocumentRole.values:
            raise RegistrationConflict("Задача изменилась. Откройте актуальную карточку.")
        registration = accept_original(
            actor=actor, document=document, staged=staged, organization_ids=organization_ids,
            confirmed_duplicate_ids=confirmed_duplicate_ids,
        )
        TaskDocumentRegistration.objects.create(
            registration=registration, task=task, role=context["role"], task_version=context["version"],
        )
    return finish_task_original(registration.pk)


def _task_intent(key):
    try:
        return TaskDocumentRegistration.objects.get(pk=key)
    except TaskDocumentRegistration.DoesNotExist as error:
        raise RegistrationConflict("Идентификатор не относится к регистрации из задачи.") from error


def finish_task_original(key, context=None, *, require_cleanup=False):
    """Подтверждает оригинал, связь, версию и историю задачи одним COMMIT."""
    intent = _task_intent(key)
    if context is not None:
        expected = {"task_id": intent.task_id, "version": intent.task_version, "role": intent.role}
        keys = _batch_keys(context)
        if any(context.get(name) != value for name, value in expected.items()) or (keys and key not in keys):
            raise RegistrationConflict("Идентификатор относится к другой задаче или назначению.")

    with transaction.atomic(durable=True):
        # Закрытие задачи проверяет намерения под той же блокировкой Task.
        task = Task.objects.select_for_update().get(pk=intent.task_id)
        if (task.deleted_at is not None or task.status not in OPEN_STATUSES) and intent.registration.document_id is None:
            raise ValidationError("Нарушен контекст незавершённой регистрации задачи.")

        def attach(document):
            _record_document_link(
                task=task, document=document, actor_id=document.registered_by_id,
                kind=TaskEvent.Kind.DOCUMENT_ATTACHED, role=intent.role, registration_id=key,
            )

        return finish_registration(key, task_id=task.pk, record_link=attach, require_cleanup=require_cleanup)


def abandon_task_original(key, reason):
    """Снимает блокировку задачи, сохраняя историю принятого намерения."""
    intent = _task_intent(key)
    with transaction.atomic(durable=True):
        Task.objects.select_for_update().get(pk=intent.task_id)
        abandon_registration(key, reason, task_id=intent.task_id)
