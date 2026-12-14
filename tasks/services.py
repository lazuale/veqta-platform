"""Изменяем задачу и её хронологию в одной транзакции."""

from django.core.exceptions import PermissionDenied
from django.db import transaction

from .models import Task, TaskEvent, TaskStatus


class TaskConflict(Exception):
    """Форма больше не соответствует состоянию задачи."""


def can_complete(actor, task):
    return actor.pk == task.assignee_id or actor.has_perm("tasks.change_task")


@transaction.atomic
def register_task(*, actor, registration_key, status, result, organizations, **fields):
    task, created = Task.objects.get_or_create(
        created_by=actor,
        registration_key=registration_key,
        defaults={
            **fields,
            "status": status,
            "assignee": None if status == TaskStatus.NEW else actor,
        },
    )
    if not created:
        return task

    task.organizations.set(organizations)
    TaskEvent.objects.create(
        task=task,
        actor=actor,
        kind=TaskEvent.Kind.REGISTERED,
        created_at=task.created_at,
    )
    if status == TaskStatus.IN_PROGRESS:
        TaskEvent.objects.create(task=task, actor=actor, kind=TaskEvent.Kind.TAKEN)
    if status == TaskStatus.COMPLETED:
        TaskEvent.objects.create(task=task, actor=actor, kind=TaskEvent.Kind.COMPLETED, text=result)
    return task


@transaction.atomic
def apply_command(*, task_id, actor, kind, version, command_key, text=""):
    task = Task.objects.select_for_update().get(pk=task_id)
    previous = task.events.filter(actor=actor, command_key=command_key).first()
    if previous:
        if previous.kind != kind:
            raise TaskConflict("Обновите карточку и отправьте действие ещё раз.")
        return task

    if kind == TaskEvent.Kind.COMPLETED and not can_complete(actor, task):
        raise PermissionDenied
    if task.version != version:
        raise TaskConflict("Задача изменилась. Проверьте её актуальное состояние.")
    if kind == TaskEvent.Kind.TAKEN:
        if task.status != TaskStatus.NEW:
            raise TaskConflict("Задача уже принята в работу.")
        task.assignee = actor
        task.status = TaskStatus.IN_PROGRESS
    elif kind == TaskEvent.Kind.COMPLETED:
        if task.status != TaskStatus.IN_PROGRESS:
            raise TaskConflict("Завершить можно задачу в работе.")
        task.status = TaskStatus.COMPLETED

    task.version += 1
    task.save(update_fields=["assignee", "status", "version"])
    TaskEvent.objects.create(task=task, actor=actor, kind=kind, text=text, command_key=command_key)
    return task
