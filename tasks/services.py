"""Атомарные предметные операции Tasks."""

from datetime import UTC

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from directories.models import Department, Direction, Organization

from .models import DocumentRole, Task, TaskEvent, TaskPriority, TaskStatus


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


def can_edit(actor, task):
    return task.deleted_at is None and task.status in OPEN_STATUSES and (
        can_complete(actor, task) or can_coordinate(actor, task)
    )


def can_change_due(actor, task):
    if actor.has_perm("tasks.change_task") or not actor.has_perm("tasks.coordinate_task"):
        return True
    if task.due_at is None:
        return True
    event = task.events.filter(details__has_key="due_set_by_management").first()
    # Для прежних данных без доказанного происхождения не разрешаем ведущему менять срок.
    return event is not None and event.details["due_set_by_management"] is False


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


def primary_completion(task):
    """Актуальный факт первой части, а не второй независимый статус задачи."""
    if task.additional_direction_id is None:
        return None
    event = task.events.filter(
        Q(kind=TaskEvent.Kind.PRIMARY_COMPLETED)
        | Q(kind=TaskEvent.Kind.EDITED, details__differences__has_any_keys=["direction", "additional_direction"])
    ).first()
    if (
        event and event.kind == TaskEvent.Kind.PRIMARY_COMPLETED
        and (event.details.get("direction_id"), event.details.get("additional_direction_id")) == (
            task.direction_id, task.additional_direction_id,
        )
    ):
        return event
    return None


def registration_details(fields, status, organization_ids, result, primary_result=""):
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
    if fields["additional_direction"] is not None:
        details["additional_direction_id"] = fields["additional_direction"].pk
    if primary_result:
        details["primary_result"] = primary_result
    if status == TaskStatus.WAITING:
        details.update(wait_until=instant(fields["wait_until"]), wait_reason=fields["wait_reason"])
    return details


@transaction.atomic
def register_task(
    *, actor, registration_key, status, result, organizations, title, description,
    direction, period_start, period_end, due_at, priority, wait_until=None, wait_reason="",
    additional_direction=None, primary_result="",
):
    actor = active_actor(actor, "tasks.view_task", "tasks.add_task")
    title, description, result = title.strip(), description.strip(), result.strip()
    wait_reason = wait_reason.strip()
    primary_result = primary_result.strip()
    if (
        not registration_key
        or not title or len(title) > 255 or not description
        or (additional_direction is not None and additional_direction.pk == direction.pk)
        or status not in (*OPEN_STATUSES, TaskStatus.COMPLETED)
        or priority not in TaskPriority.values
        or (status == TaskStatus.COMPLETED) != bool(result)
        or bool(primary_result) != (status == TaskStatus.COMPLETED and additional_direction is not None)
        or (status == TaskStatus.WAITING and (not wait_reason or wait_until is None))
        or (status != TaskStatus.WAITING and (wait_reason or wait_until is not None))
        or (wait_until is not None and timezone.is_naive(wait_until))
        or (period_start is None) != (period_end is None)
        or (period_start is not None and period_end < period_start)
    ):
        raise TaskConflict("Проверьте обязательные сведения и результат.")
    fields = {
        "title": title, "description": description, "direction": direction,
        "additional_direction": additional_direction,
        "period_start": period_start, "period_end": period_end, "due_at": due_at,
        "priority": priority, "wait_until": wait_until, "wait_reason": wait_reason,
    }
    organization_ids = sorted({organization.pk for organization in organizations})
    details = registration_details(fields, status, organization_ids, result, primary_result)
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
        if {key: value for key, value in event.details.items() if key != "due_set_by_management"} != details:
            raise TaskConflict("Этот ключ уже использован для другой регистрации. Откройте новую форму.")
        return task

    if wait_until is not None and wait_until <= timezone.now():
        raise TaskConflict("Следующий контроль должен быть в будущем.")

    # Блокируем актуальные значения только для новой классификации.
    direction_ids = {direction.pk}
    if additional_direction is not None:
        direction_ids.add(additional_direction.pk)
    active_directions = set(Direction.objects.select_for_update().filter(
        pk__in=direction_ids, is_active=True,
    ).order_by("pk").values_list("pk", flat=True))
    if active_directions != direction_ids:
        raise TaskConflict("Одно из направлений больше не активно.")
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
        created_at=task.created_at,
        details=details | {"due_set_by_management": actor.has_perm("tasks.change_task")}, text=wait_reason,
        next_assignee=task.assignee,
    )
    if status == TaskStatus.IN_PROGRESS:
        TaskEvent.objects.create(task=task, actor=actor, kind=TaskEvent.Kind.TAKEN)
    if status == TaskStatus.COMPLETED:
        completion_details = {}
        if primary_result:
            first = TaskEvent.objects.create(
                task=task, actor=actor, kind=TaskEvent.Kind.PRIMARY_COMPLETED, text=primary_result,
                details={"direction_id": direction.pk, "additional_direction_id": additional_direction.pk,
                         "retrospective": True},
            )
            completion_details["primary_event_id"] = first.pk
        TaskEvent.objects.create(
            task=task, actor=actor, kind=TaskEvent.Kind.COMPLETED, text=result, details=completion_details,
        )
    return task


EDIT_FIELDS = (
    "title", "description", "direction", "additional_direction",
    "organizations", "period_start", "period_end", "due_at", "priority",
)


def edit_value(field, value):
    if field in {"direction", "additional_direction"}:
        return value.pk if value is not None else None
    if field == "organizations":
        return sorted({obj.pk for obj in value})
    if field == "due_at":
        return instant(value)
    if field in {"period_start", "period_end"}:
        return value.isoformat() if value else None
    return value


def edit_snapshot(field, value):
    if field in {"direction", "additional_direction"}:
        return {"id": value.pk, "name": value.name} if value is not None else None
    if field == "organizations":
        return [{"id": obj.pk, "name": obj.name} for obj in sorted(value, key=lambda obj: obj.pk)]
    return edit_value(field, value)


def apply_edit(actor, task, changes, details):
    if not can_edit(actor, task):
        raise PermissionDenied
    if not can_complete(actor, task) and set(changes) != {"priority"}:
        raise PermissionDenied

    before = {field: getattr(task, field) for field in changes if field != "organizations"}
    if "organizations" in changes:
        before["organizations"] = list(task.organizations.all())
    changed = {
        field: value for field, value in changes.items()
        if edit_value(field, value) != edit_value(field, before[field])
    }
    if not changed:
        raise TaskConflict("Нет изменений для сохранения.")
    if "due_at" in changed and not can_change_due(actor, task):
        raise PermissionDenied

    start = changes.get("period_start", task.period_start)
    end = changes.get("period_end", task.period_end)
    if (start is None) != (end is None) or (start is not None and end < start):
        raise TaskConflict("Проверьте границы периода.")

    direction = changes.get("direction", task.direction)
    additional = changes.get("additional_direction", task.additional_direction)
    if direction is None or (additional is not None and additional.pk == direction.pk):
        raise TaskConflict("Основное и дополнительное направления должны различаться.")
    new_directions = {
        changed[field].pk for field in ("direction", "additional_direction")
        if field in changed and changed[field] is not None
    }
    active = {item.pk: item for item in Direction.objects.select_for_update().filter(
        pk__in=new_directions, is_active=True,
    ).order_by("pk")}
    if active.keys() != new_directions:
        raise TaskConflict("Одно из направлений больше не активно.")
    for field in ("direction", "additional_direction"):
        if field in changed and changed[field] is not None:
            changed[field] = active[changed[field].pk]
    if "organizations" in changed:
        old_ids = {obj.pk for obj in before["organizations"]}
        new_ids = {obj.pk for obj in changed["organizations"]}
        organizations = list(Organization.objects.select_for_update().filter(pk__in=new_ids).order_by("pk"))
        if {obj.pk for obj in organizations} != new_ids or any(
            not obj.is_active and obj.pk not in old_ids for obj in organizations
        ):
            raise TaskConflict("Одна из новых организаций недоступна.")
        changed["organizations"] = organizations

    details["differences"] = {
        field: {"before": edit_snapshot(field, before[field]), "after": edit_snapshot(field, value)}
        for field, value in changed.items()
    }
    if "due_at" in changed:
        details["due_set_by_management"] = actor.has_perm("tasks.change_task")
    if "organizations" in changed:
        task.organizations.set(changed.pop("organizations"))
    for field, value in changed.items():
        setattr(task, field, value)
    return list(changed)


@transaction.atomic
def apply_command(
    *, task_id, actor, kind, version, command_key, text="", wait_until=None,
    assignee=None, changes=None, result_document_ids=(), continuation_department=None,
):
    task = Task.objects.select_for_update().get(pk=task_id)
    actor = active_actor(actor, "tasks.view_task")
    text = text.strip()
    ids = sorted(set(result_document_ids))
    if ids and not actor.has_perm("documents.view_document"):
        raise PermissionDenied
    if (
        not command_key or version < 1
        or kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.COMPLETED, TaskEvent.Kind.COMMENT,
                        TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED,
                        TaskEvent.Kind.CLAIMED, TaskEvent.Kind.ASSIGNED,
                        TaskEvent.Kind.CANCELLED, TaskEvent.Kind.REOPENED,
                        TaskEvent.Kind.DELETED, TaskEvent.Kind.RESTORED, TaskEvent.Kind.EDITED,
                        TaskEvent.Kind.PRIMARY_COMPLETED}
        or (kind in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.RESUMED} and text)
        or (ids and kind != TaskEvent.Kind.COMPLETED)
        or (kind == TaskEvent.Kind.COMPLETED and not (text or ids))
        or (kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.RESUMED, TaskEvent.Kind.EDITED, TaskEvent.Kind.COMPLETED} and not text)
        or (kind == TaskEvent.Kind.EDITED) != (changes is not None)
        or (kind == TaskEvent.Kind.ASSIGNED) != (assignee is not None)
        or (kind == TaskEvent.Kind.PRIMARY_COMPLETED) != (continuation_department is not None)
        or (kind == TaskEvent.Kind.WAITING) != (wait_until is not None)
        or (wait_until is not None and timezone.is_naive(wait_until))
    ):
        raise TaskConflict("Недопустимое действие или отсутствует обязательный текст.")
    details = {"version": version}
    if changes is not None:
        if not changes or not set(changes).issubset(EDIT_FIELDS):
            raise TaskConflict("Недопустимый состав изменений.")
        changes = dict(changes)
        for field in ("title", "description"):
            if field in changes:
                changes[field] = changes[field].strip()
                if not changes[field] or (field == "title" and len(changes[field]) > 255):
                    raise TaskConflict("Укажите наименование и основание.")
        if "priority" in changes and changes["priority"] not in TaskPriority.values:
            raise TaskConflict("Недопустимый приоритет.")
        if changes.get("due_at") is not None and timezone.is_naive(changes["due_at"]):
            raise TaskConflict("Укажите срок с часовым поясом.")
        if "organizations" in changes:
            changes["organizations"] = list(changes["organizations"])
        details["edit"] = {field: edit_value(field, value) for field, value in changes.items()}
    if assignee is not None:
        details["assignee_id"] = assignee.pk
    if continuation_department is not None:
        details["continuation_department_id"] = continuation_department.pk
    if wait_until is not None:
        details["wait_until"] = instant(wait_until)
    previous = task.events.filter(actor=actor, command_key=command_key).first()
    if previous:
        if (previous.kind != kind or previous.text != text
            or previous.details.get("result_document_ids", []) != ids
            or any(previous.details.get(key) != value for key, value in details.items())):
            raise TaskConflict("Ключ действия уже использован с другими данными.")
        return task
    if task.deleted_at is not None and kind != TaskEvent.Kind.RESTORED:
        raise TaskConflict("Удалённая задача доступна только для чтения и восстановления.")
    if kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED,
                TaskEvent.Kind.CANCELLED, TaskEvent.Kind.DELETED, TaskEvent.Kind.RESTORED,
                TaskEvent.Kind.PRIMARY_COMPLETED} and not can_complete(actor, task):
        raise PermissionDenied
    if kind == TaskEvent.Kind.ASSIGNED and not can_assign(actor, task):
        raise PermissionDenied
    if task.version != version:
        raise TaskConflict("Задача изменилась. Проверьте её актуальное состояние.")
    if kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.CANCELLED, TaskEvent.Kind.DELETED} and (
        task.document_registrations.filter(
             registration__document__isnull=True, registration__abandoned_at__isnull=True,
         ).exists()
    ):
        raise TaskConflict("Сначала завершите регистрацию прикрепляемого оригинала.")
    if kind == TaskEvent.Kind.COMPLETED and task.additional_direction_id is not None:
        first = primary_completion(task)
        if first is None:
            raise TaskConflict("Сначала зафиксируйте результат по основному направлению.")
        department_id = first.details.get("continuation_department_id")
        if department_id is not None and (
            task.assignee_id is None or task.assignee.department_id != department_id
        ):
            raise TaskConflict("Передайте ответственность сотруднику указанного отдела продолжения.")
        details["primary_event_id"] = first.pk
    if kind == TaskEvent.Kind.COMPLETED and ids:
        # Task уже заблокирована; блокируем оригиналы в стабильном порядке.
        links = list(task.document_links.filter(
            role=DocumentRole.RESULT, document_id__in=ids,
        ).select_related("document").select_for_update(of=("document",)).order_by("document_id"))
        if [link.document_id for link in links] != ids:
            raise TaskConflict("Выберите документы, прикреплённые к задаче как результат.")
        snapshots = []
        for link in links:
            document = link.document
            if document.is_deleted or document.pending_movements().exists():
                raise TaskConflict("Документ результата удалён или его перемещение не завершено.")
            snapshots.append({
                "document_id": document.pk, "title": document.title, "sha256": document.sha256,
            })
        details.update(result_document_ids=ids, result_documents=snapshots)
    previous_assignee_id = next_assignee_id = None
    edited_fields = []
    if kind == TaskEvent.Kind.EDITED:
        edited_fields = apply_edit(actor, task, changes, details)
    elif kind == TaskEvent.Kind.PRIMARY_COMPLETED:
        if task.additional_direction_id is None or task.status not in {TaskStatus.IN_PROGRESS, TaskStatus.WAITING}:
            raise TaskConflict("Действие доступно для смешанной задачи в работе или ожидании.")
        department = Department.objects.select_for_update().filter(
            pk=continuation_department.pk, is_active=True,
        ).first()
        if department is None:
            raise TaskConflict("Отдел продолжения недоступен.")
        details.update(
            direction_id=task.direction_id, additional_direction_id=task.additional_direction_id,
            continuation_department_name=department.name,
        )
    elif kind == TaskEvent.Kind.TAKEN:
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
    task.save(update_fields=["assignee", "status", "version", "wait_until", "wait_reason", "deleted_at", *edited_fields])
    TaskEvent.objects.create(
        task=task, actor=actor, kind=kind, text=text, command_key=command_key,
        details=details, previous_assignee_id=previous_assignee_id, next_assignee_id=next_assignee_id,
    )
    return task

