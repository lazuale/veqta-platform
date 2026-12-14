"""Атомарные предметные операции первого текстового среза Tasks."""

from datetime import UTC

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from directories.models import Direction, Organization

from .models import Task, TaskEvent, TaskPriority, TaskStatus


class TaskConflict(Exception):
    """Данные или состояние изменились, требуется осознанное новое действие."""


def active_actor(actor, *permissions):
    if not actor.is_authenticated:
        raise PermissionDenied
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    if current is None or not current.has_perms(permissions):
        raise PermissionDenied
    return current


def can_complete(actor, task):
    return actor.pk == task.assignee_id or actor.has_perm("tasks.change_task")


def instant(value):
    return value.astimezone(UTC).isoformat() if value else None


def registration_details(fields, status, organization_ids, result):
    details = {
        "title": fields["title"],
        "description": fields["description"],
        "direction_id": fields["direction"].pk,
        "organization_ids": organization_ids,
        "period_start": fields["period_start"].isoformat() if fields["period_start"] else None,
        "period_end": fields["period_end"].isoformat() if fields["period_end"] else None,
        "due_at": instant(fields["due_at"]),
        "priority": fields["priority"],
        "status": status,
        "result": result,
    }
    if status == TaskStatus.WAITING:
        details.update(wait_until=instant(fields["wait_until"]), wait_reason=fields["wait_reason"])
    return details


@transaction.atomic
def register_task(
    *, actor, registration_key, status, result, organizations, title, description,
    direction, period_start, period_end, due_at, priority, wait_until=None, wait_reason=""
):
    actor = active_actor(actor, "tasks.view_task", "tasks.add_task")
    title, description, result = title.strip(), description.strip(), result.strip()
    wait_reason = wait_reason.strip()
    if (
        not registration_key
        or not title or len(title) > 255 or not description
        or status not in TaskStatus.values
        or priority not in TaskPriority.values
        or (status == TaskStatus.COMPLETED) != bool(result)
        or (status == TaskStatus.WAITING and (not wait_reason or wait_until is None))
        or (status != TaskStatus.WAITING and (wait_reason or wait_until is not None))
        or (wait_until is not None and timezone.is_naive(wait_until))
        or (period_start is None) != (period_end is None)
        or (period_start is not None and period_end < period_start)
    ):
        raise TaskConflict("Проверьте обязательные сведения и результат.")
    fields = {
        "title": title, "description": description, "direction": direction,
        "period_start": period_start, "period_end": period_end, "due_at": due_at,
        "priority": priority, "wait_until": wait_until, "wait_reason": wait_reason,
    }
    organization_ids = sorted({organization.pk for organization in organizations})
    details = registration_details(fields, status, organization_ids, result)
    task, created = Task.objects.get_or_create(
        created_by=actor, registration_key=registration_key,
        defaults={
            **fields,
            "status": status,
            "assignee": None if status == TaskStatus.NEW else actor,
        },
    )
    if not created:
        event = task.events.get(kind=TaskEvent.Kind.REGISTERED)
        if event.details != details:
            raise TaskConflict("Этот ключ уже использован для другой регистрации. Откройте новую форму.")
        return task

    if wait_until is not None and wait_until <= timezone.now():
        raise TaskConflict("Следующий контроль должен быть в будущем.")

    # Блокируем актуальные значения только для новой классификации.
    if not Direction.objects.select_for_update().filter(pk=direction.pk, is_active=True).exists():
        raise TaskConflict("Направление больше не активно.")
    active_ids = list(
        Organization.objects.select_for_update()
        .filter(pk__in=organization_ids, is_active=True)
        .order_by("pk").values_list("pk", flat=True)
    )
    if active_ids != organization_ids:
        raise TaskConflict("Одна из организаций больше не активна.")
    task.organizations.set(active_ids)
    TaskEvent.objects.create(
        task=task, actor=actor, kind=TaskEvent.Kind.REGISTERED,
        created_at=task.created_at, details=details, text=wait_reason,
    )
    if status == TaskStatus.IN_PROGRESS:
        TaskEvent.objects.create(task=task, actor=actor, kind=TaskEvent.Kind.TAKEN)
    if status == TaskStatus.COMPLETED:
        TaskEvent.objects.create(task=task, actor=actor, kind=TaskEvent.Kind.COMPLETED, text=result)
    return task


@transaction.atomic
def apply_command(*, task_id, actor, kind, version, command_key, text="", wait_until=None):
    actor = active_actor(actor, "tasks.view_task")
    text = text.strip()
    if (
        not command_key or version < 1
        or kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.COMPLETED, TaskEvent.Kind.COMMENT,
                        TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED}
        or (kind in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.RESUMED} and text)
        or (kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.COMMENT, TaskEvent.Kind.WAITING} and not text)
        or (kind == TaskEvent.Kind.WAITING) != (wait_until is not None)
        or (wait_until is not None and timezone.is_naive(wait_until))
    ):
        raise TaskConflict("Недопустимое действие или отсутствует обязательный текст.")
    task = Task.objects.select_for_update().get(pk=task_id)
    details = {"version": version}
    if wait_until is not None:
        details["wait_until"] = instant(wait_until)
    previous = task.events.filter(actor=actor, command_key=command_key).first()
    if previous:
        if previous.kind != kind or previous.text != text or any(previous.details.get(key) != value for key, value in details.items()):
            raise TaskConflict("Ключ действия уже использован с другими данными.")
        return task
    if kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED} and not can_complete(actor, task):
        raise PermissionDenied
    if task.version != version:
        raise TaskConflict("Задача изменилась. Проверьте её актуальное состояние.")
    if kind == TaskEvent.Kind.TAKEN:
        if task.status != TaskStatus.NEW:
            raise TaskConflict("Задача уже принята в работу.")
        task.assignee = actor
        task.status = TaskStatus.IN_PROGRESS
    elif kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED}:
        if task.status not in {TaskStatus.IN_PROGRESS, TaskStatus.WAITING}:
            raise TaskConflict("Действие доступно для задачи в работе или ожидании.")
        if task.status == TaskStatus.WAITING:
            details.update(previous_wait_until=instant(task.wait_until), previous_wait_reason=task.wait_reason)
        if kind == TaskEvent.Kind.WAITING:
            if wait_until <= timezone.now():
                raise TaskConflict("Следующий контроль должен быть в будущем.")
            task.status = TaskStatus.WAITING
            task.wait_until, task.wait_reason = wait_until, text
        else:
            if kind == TaskEvent.Kind.RESUMED and task.status != TaskStatus.WAITING:
                raise TaskConflict("Задача не находится в ожидании.")
            task.status = TaskStatus.COMPLETED if kind == TaskEvent.Kind.COMPLETED else TaskStatus.IN_PROGRESS
            task.wait_until, task.wait_reason = None, ""

    task.version += 1
    task.save(update_fields=["assignee", "status", "version", "wait_until", "wait_reason"])
    TaskEvent.objects.create(
        task=task, actor=actor, kind=kind, text=text, command_key=command_key,
        details=details,
    )
    return task
