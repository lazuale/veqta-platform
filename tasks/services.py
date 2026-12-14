"""Атомарные предметные операции первого текстового среза Tasks."""

from datetime import UTC

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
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


OPEN_STATUSES = (TaskStatus.NEW, TaskStatus.IN_PROGRESS, TaskStatus.WAITING)


def can_take(actor, task):
    return task.status == TaskStatus.NEW and task.assignee_id in (None, actor.pk)


def can_claim(actor, task):
    return task.status in OPEN_STATUSES and task.assignee_id not in (None, actor.pk)


def can_coordinate(actor, task):
    return (
        actor.has_perm("tasks.coordinate_task")
        and actor.department_id is not None
        and actor.department.is_active
        and task.assignee_id is not None
        and task.assignee.department_id == actor.department_id
        and not task.assignee.has_perm("tasks.change_task")
    )


def can_assign(actor, task):
    return task.status in OPEN_STATUSES and (
        can_complete(actor, task) or can_coordinate(actor, task)
    )


def can_reopen(actor, task):
    return task.status == TaskStatus.COMPLETED and (
        actor.has_perm("tasks.change_task") or can_coordinate(actor, task)
    )


def eligible_assignees(actor, task):
    users = get_user_model().objects.filter(is_active=True).exclude(pk=task.assignee_id)
    if not can_assign(actor, task):
        return users.none()
    if not can_complete(actor, task):
        management = Permission.objects.filter(content_type__app_label="tasks", codename="change_task")
        users = users.filter(department_id=actor.department_id).exclude(
            Q(is_superuser=True) | Q(user_permissions__in=management) | Q(groups__permissions__in=management)
        )
    return users.filter(
        Q(is_superuser=True)
        | Q(user_permissions__content_type__app_label="tasks",
            user_permissions__codename="view_task")
        | Q(groups__permissions__content_type__app_label="tasks",
            groups__permissions__codename="view_task")
    ).distinct().order_by("last_name", "first_name", "username")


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
        or status not in (*OPEN_STATUSES, TaskStatus.COMPLETED)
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
        next_assignee=task.assignee,
    )
    if status == TaskStatus.IN_PROGRESS:
        TaskEvent.objects.create(task=task, actor=actor, kind=TaskEvent.Kind.TAKEN)
    if status == TaskStatus.COMPLETED:
        TaskEvent.objects.create(task=task, actor=actor, kind=TaskEvent.Kind.COMPLETED, text=result)
    return task


@transaction.atomic
def apply_command(*, task_id, actor, kind, version, command_key, text="", wait_until=None, assignee=None):
    task = Task.objects.select_for_update().get(pk=task_id)
    actor = active_actor(actor, "tasks.view_task")
    text = text.strip()
    if (
        not command_key or version < 1
        or kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.COMPLETED, TaskEvent.Kind.COMMENT,
                        TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED,
                        TaskEvent.Kind.CLAIMED, TaskEvent.Kind.ASSIGNED,
                        TaskEvent.Kind.CANCELLED, TaskEvent.Kind.REOPENED,
                        TaskEvent.Kind.DELETED, TaskEvent.Kind.RESTORED}
        or (kind in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.RESUMED} and text)
        or (kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.RESUMED} and not text)
        or (kind == TaskEvent.Kind.ASSIGNED) != (assignee is not None)
        or (kind == TaskEvent.Kind.WAITING) != (wait_until is not None)
        or (wait_until is not None and timezone.is_naive(wait_until))
    ):
        raise TaskConflict("Недопустимое действие или отсутствует обязательный текст.")
    details = {"version": version}
    if assignee is not None:
        details["assignee_id"] = assignee.pk
    if wait_until is not None:
        details["wait_until"] = instant(wait_until)
    previous = task.events.filter(actor=actor, command_key=command_key).first()
    if previous:
        if previous.kind != kind or previous.text != text or any(previous.details.get(key) != value for key, value in details.items()):
            raise TaskConflict("Ключ действия уже использован с другими данными.")
        return task
    if task.deleted_at is not None and kind != TaskEvent.Kind.RESTORED:
        raise TaskConflict("Удалённая задача доступна только для чтения и восстановления.")
    if kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED,
                TaskEvent.Kind.CANCELLED, TaskEvent.Kind.DELETED, TaskEvent.Kind.RESTORED} and not can_complete(actor, task):
        raise PermissionDenied
    if kind == TaskEvent.Kind.ASSIGNED and not can_assign(actor, task):
        raise PermissionDenied
    if task.version != version:
        raise TaskConflict("Задача изменилась. Проверьте её актуальное состояние.")
    previous_assignee_id = next_assignee_id = None
    if kind == TaskEvent.Kind.TAKEN:
        if not can_take(actor, task):
            raise TaskConflict("Задача уже принята или назначена другому сотруднику.")
        previous_assignee_id, next_assignee_id = task.assignee_id, actor.pk
        task.assignee = actor
        task.status = TaskStatus.IN_PROGRESS
    elif kind in {TaskEvent.Kind.CLAIMED, TaskEvent.Kind.ASSIGNED}:
        if kind == TaskEvent.Kind.CLAIMED:
            if not can_claim(actor, task):
                raise TaskConflict("Принять чужую ответственность можно только по открытой задаче.")
            target = actor
        else:
            target = get_user_model().objects.select_for_update().filter(pk=assignee.pk, is_active=True).first()
            if target is None or not target.has_perm("tasks.view_task"):
                raise TaskConflict("Сотрудник недоступен для назначения.")
            if not can_complete(actor, task) and (
                target.department_id != actor.department_id or target.has_perm("tasks.change_task")
            ):
                raise PermissionDenied
            if target.pk == task.assignee_id:
                raise TaskConflict("Этот сотрудник уже ответственный.")
        previous_assignee_id, next_assignee_id = task.assignee_id, target.pk
        task.assignee = target
        if kind == TaskEvent.Kind.CLAIMED and task.status == TaskStatus.NEW:
            task.status = TaskStatus.IN_PROGRESS
    elif kind == TaskEvent.Kind.CANCELLED:
        if task.status not in OPEN_STATUSES:
            raise TaskConflict("Отменить можно только открытую задачу.")
        details["previous_status"] = task.status
        if task.status == TaskStatus.WAITING:
            details.update(previous_wait_until=instant(task.wait_until), previous_wait_reason=task.wait_reason)
        task.status = TaskStatus.CANCELLED
        task.wait_until, task.wait_reason = None, ""
    elif kind == TaskEvent.Kind.REOPENED:
        if not can_reopen(actor, task):
            raise PermissionDenied
        task.status = TaskStatus.IN_PROGRESS
    elif kind == TaskEvent.Kind.DELETED:
        task.deleted_at = timezone.now()
    elif kind == TaskEvent.Kind.RESTORED:
        if task.deleted_at is None:
            raise TaskConflict("Задача не удалена.")
        details["previous_deleted_at"] = instant(task.deleted_at)
        task.deleted_at = None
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
    task.save(update_fields=["assignee", "status", "version", "wait_until", "wait_reason", "deleted_at"])
    TaskEvent.objects.create(
        task=task, actor=actor, kind=kind, text=text, command_key=command_key,
        details=details, previous_assignee_id=previous_assignee_id, next_assignee_id=next_assignee_id,
    )
    return task
