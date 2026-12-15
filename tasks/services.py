"""Атомарные предметные операции Tasks."""

from datetime import UTC

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from config.auth import active_actor
from directories.models import Department, Direction, Organization
from documents.models import Document, DocumentMovement

from .models import DocumentRole, Task, TaskDocument, TaskEvent, TaskPriority, TaskStatus
from .notifications import record_task_event


class TaskConflict(Exception):
    """Данные или состояние изменились, требуется осознанное новое действие."""


class TaskVersionConflict(TaskConflict):
    """Команда относится к прежней версии задачи."""


class TaskStateConflict(TaskConflict):
    """Переход недоступен в фактическом состоянии задачи."""


def can_manage(actor, task):
    return actor.pk == task.assignee_id or actor.has_perm("tasks.change_task")


WORKING_STATUSES = (TaskStatus.IN_PROGRESS, TaskStatus.WAITING)
OPEN_STATUSES = (TaskStatus.NEW, *WORKING_STATUSES)
Kind = TaskEvent.Kind
CARD_COMMANDS = (
    Kind.TAKEN, Kind.CLAIMED, Kind.ASSIGNED, Kind.COMPLETED, Kind.WAITING, Kind.RESUMED, Kind.COMMENT,
    Kind.PRIMARY_COMPLETED, Kind.CANCELLED, Kind.REOPENED, Kind.DELETED, Kind.RESTORED,
)
CLOSING_COMMANDS = {Kind.COMPLETED, Kind.CANCELLED, Kind.DELETED}
TASK_OWNER_COMMANDS = CLOSING_COMMANDS | {
    Kind.WAITING, Kind.RESUMED, Kind.RESTORED, Kind.PRIMARY_COMPLETED, Kind.DOCUMENT_DETACHED,
}


def can_coordinate(actor, task):
    return (
        actor.has_perm("tasks.coordinate_task")
        and actor.department_id is not None
        and actor.department.is_active
        and task.assignee_id is not None
        and task.assignee.department_id == actor.department_id
        and not task.assignee.has_perm("tasks.change_task")
    )


def pending_registrations(task):
    return task.document_registrations.filter(
        registration__document__isnull=True, registration__abandoned_at__isnull=True,
    )


def check_command(actor, task, kind, *, version=None, has_pending=None):
    """Проверки новой команды. Повтор подтверждённой команды проходит отдельно."""
    if not actor.has_perm("tasks.view_task"):
        raise PermissionDenied
    if kind in {Kind.DOCUMENT_ATTACHED, Kind.DOCUMENT_DETACHED} and not actor.has_perm("documents.view_document"):
        raise PermissionDenied
    if kind in TASK_OWNER_COMMANDS and not can_manage(actor, task):
        raise PermissionDenied
    if kind in {Kind.EDITED, Kind.ASSIGNED} and not (can_manage(actor, task) or can_coordinate(actor, task)):
        raise PermissionDenied
    if kind == Kind.REOPENED and not (actor.has_perm("tasks.change_task") or can_coordinate(actor, task)):
        raise PermissionDenied
    if version is not None and kind != Kind.COMMENT and task.version != version:
        raise TaskVersionConflict("Задача изменилась. Проверьте её актуальное состояние.")
    if task.deleted_at is not None and kind != Kind.RESTORED:
        raise TaskStateConflict("Удалённая задача доступна только для чтения и восстановления.")
    if kind == Kind.RESTORED and task.deleted_at is None:
        raise TaskStateConflict("Задача не удалена.")
    if kind == Kind.REOPENED and task.status != TaskStatus.COMPLETED:
        raise TaskStateConflict("Возобновить можно только завершённую задачу.")
    if kind == Kind.TAKEN and (task.status != TaskStatus.NEW or task.assignee_id not in (None, actor.pk)):
        raise TaskStateConflict("Задача уже принята или назначена другому сотруднику.")
    if kind == Kind.CLAIMED and (task.status not in OPEN_STATUSES or task.assignee_id in (None, actor.pk)):
        raise TaskStateConflict("Принять чужую ответственность можно только по открытой задаче.")
    if (
        kind in {Kind.ASSIGNED, Kind.EDITED, Kind.CANCELLED, Kind.DOCUMENT_ATTACHED, Kind.DOCUMENT_DETACHED}
        and task.status not in OPEN_STATUSES
    ):
        raise TaskStateConflict("Действие доступно только по открытой задаче.")
    if kind in {Kind.COMPLETED, Kind.WAITING, Kind.PRIMARY_COMPLETED} and task.status not in WORKING_STATUSES:
        raise TaskStateConflict("Действие доступно для задачи в работе или ожидании.")
    if kind == Kind.PRIMARY_COMPLETED and task.additional_direction_id is None:
        raise TaskStateConflict("Действие доступно только для смешанной задачи.")
    if kind == Kind.RESUMED and task.status != TaskStatus.WAITING:
        raise TaskStateConflict("Задача не находится в ожидании.")
    if kind in CLOSING_COMMANDS and (pending_registrations(task).exists() if has_pending is None else has_pending):
        raise TaskStateConflict("Сначала завершите регистрацию прикрепляемого оригинала.")


def command_available(actor, task, kind, *, has_pending=None):
    try:
        check_command(actor, task, kind, has_pending=has_pending)
    except (PermissionDenied, TaskStateConflict):
        return False
    return True


def command_confirmed(task, actor, kind, command_key, text, details):
    event = task.events.filter(actor=actor, command_key=command_key).first()
    if event is None:
        return False
    confirmed = event.details
    if confirmed.get("result_document_ids") and not actor.has_perm("documents.view_document"):
        raise PermissionDenied
    if kind == Kind.EDITED and "due_at" not in details["edit"] and "due_at" not in confirmed.get("differences", {}):
        # Прежняя форма сохраняла неизменённый срок из отключённого поля.
        confirmed = {**confirmed, "edit": {
            name: value for name, value in confirmed.get("edit", {}).items() if name != "due_at"
        }}
    if (
        event.kind != kind or event.text != text
        or confirmed.get("result_document_ids", []) != details.get("result_document_ids", [])
        or any(confirmed.get(name) != value for name, value in details.items())
    ):
        raise TaskConflict("Ключ действия уже использован с другими данными.")
    return True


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
    if not can_manage(actor, task):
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


def available_originals(documents):
    return documents.filter(is_deleted=False).exclude(Exists(DocumentMovement.pending_for(OuterRef("pk"))))


def result_originals(task=None):
    originals = Document.objects.order_by("pk")
    if task is not None:
        originals = originals.filter(task_links__task=task, task_links__role=DocumentRole.RESULT)
    return originals


def _result_details(ids, task=None):
    if not ids:
        return {}
    selected = result_originals(task).filter(pk__in=ids)
    # Состояние движения читаем отдельным запросом после блокировки точных ID.
    locked_ids = list(selected.select_for_update(of=("self",)).values_list("pk", flat=True))
    if locked_ids != ids:
        message = "Выберите зарегистрированные оригиналы." if task is None else (
            "Выберите документы, прикреплённые к задаче как результат."
        )
        raise TaskStateConflict(message)
    snapshots = [
        {"document_id": pk, "title": title, "sha256": sha256}
        for pk, title, sha256 in available_originals(selected).values_list("pk", "title", "sha256")
    ]
    if len(snapshots) != len(ids):
        raise TaskStateConflict("Документ результата удалён или его перемещение не завершено.")
    return {"result_document_ids": ids, "result_documents": snapshots}


def registration_details(fields, status, organization_ids, result, ids):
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
    if status == TaskStatus.WAITING:
        details.update(wait_until=instant(fields["wait_until"]), wait_reason=fields["wait_reason"])
    if ids:
        details["result_document_ids"] = ids
    return details


def record_document_link(*, task, document, actor_id, kind, role, text="", command_key=None, registration_id=None):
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
    record_task_event(
        task=task, actor_id=actor_id, kind=kind, text=text, command_key=command_key, details=details,
    )


@transaction.atomic
def register_task(
    *, actor, registration_key, status, result, organizations, title, description,
    direction, period_start, period_end, due_at, priority, wait_until=None, wait_reason="",
    additional_direction=None, result_document_ids=(), basis_document_id=None, basis_revision=None,
):
    actor = active_actor(actor, "tasks.view_task")
    title, description, result = title.strip(), description.strip(), result.strip()
    wait_reason = wait_reason.strip()
    ids = sorted(set(result_document_ids))
    if (ids or basis_document_id is not None) and not actor.has_perm("documents.view_document"):
        raise PermissionDenied
    if (
        not registration_key
        or (basis_document_id is None) != (basis_revision is None)
        or (basis_revision is not None and basis_revision < 0)
        or not title or len(title) > 255 or not description
        or (additional_direction is not None and additional_direction.pk == direction.pk)
        or status not in (*OPEN_STATUSES, TaskStatus.COMPLETED)
        or priority not in TaskPriority.values
        or (status == TaskStatus.COMPLETED) != bool(result or ids)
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
    details = registration_details(fields, status, organization_ids, result, ids)
    if basis_document_id is not None:
        details.update(basis_document_id=basis_document_id, basis_revision=basis_revision)
    tasks = Task.objects.select_for_update()
    key = {"created_by": actor, "registration_key": registration_key}
    if actor.has_perm("tasks.add_task"):
        task, created = tasks.get_or_create(defaults={
            **fields, "status": status, "assignee": None if status == TaskStatus.NEW else actor,
        }, **key)
    else:
        task, created = tasks.filter(**key).first(), False
        if task is None:
            raise PermissionDenied
    if not created:
        actor = active_actor(actor, "tasks.view_task")
        event = task.events.get(kind=TaskEvent.Kind.REGISTERED)
        if (ids or event.details.get("result_document_ids") or event.details.get("basis_document_id")) and not actor.has_perm("documents.view_document"):
            raise PermissionDenied
        if {key: value for key, value in event.details.items() if key != "due_set_by_management"} != details:
            raise TaskConflict("Этот ключ уже использован для другой регистрации. Откройте новую форму.")
        return task

    if wait_until is not None and wait_until <= task.created_at:
        raise TaskConflict("Следующий контроль должен быть в будущем.")

    # Жизненный цикл оригинала блокирует Document до классификатора.
    basis = None
    if basis_document_id is not None:
        # Сначала все оригиналы в порядке ID, в том числе при регистрации результата.
        originals = Document.objects.select_for_update().filter(
            pk__in={basis_document_id, *ids},
        ).order_by("pk")
        basis = {document.pk: document for document in originals}.get(basis_document_id)
        if basis is None or not available_originals(Document.objects.filter(pk=basis_document_id)).exists():
            raise TaskStateConflict("Оригинал основания удалён или его перемещение не завершено.")
        revision = basis.events.order_by("-pk").values_list("pk", flat=True).first() or 0
        if revision != basis_revision:
            raise TaskStateConflict("Документ основания изменился. Откройте актуальную карточку.")
    completion = _result_details(ids)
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
    if ids:
        TaskDocument.objects.bulk_create([
            TaskDocument(task=task, document_id=pk, role=DocumentRole.RESULT) for pk in ids
        ])
    record_task_event(
        task=task, actor=actor, kind=TaskEvent.Kind.REGISTERED,
        created_at=task.created_at,
        details=details | {"due_set_by_management": actor.has_perm("tasks.change_task")}, text=wait_reason,
        next_assignee=task.assignee,
    )
    if status == TaskStatus.IN_PROGRESS:
        record_task_event(task=task, actor=actor, kind=TaskEvent.Kind.TAKEN, created_at=task.created_at)
    if basis is not None:
        record_document_link(
            task=task, document=basis, actor_id=actor.pk,
            kind=TaskEvent.Kind.DOCUMENT_ATTACHED, role=DocumentRole.BASIS,
        )
    if status == TaskStatus.COMPLETED:
        record_task_event(
            task=task, actor=actor, kind=TaskEvent.Kind.COMPLETED, created_at=task.created_at,
            text=result, details=completion,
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
    if not can_manage(actor, task) and set(changes) != {"priority"}:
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
        or kind not in (*CARD_COMMANDS, TaskEvent.Kind.EDITED)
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
    if ids:
        details["result_document_ids"] = ids
    if command_confirmed(task, actor, kind, command_key, text, details):
        return task
    check_command(actor, task, kind, version=version)
    if kind == TaskEvent.Kind.COMPLETED:
        details.update(_result_details(ids, task))
    now = timezone.now()
    previous_assignee_id = next_assignee_id = None
    edited_fields = []
    if kind == TaskEvent.Kind.EDITED:
        edited_fields = apply_edit(actor, task, changes, details)
    elif kind == TaskEvent.Kind.PRIMARY_COMPLETED:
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
        previous_assignee_id, next_assignee_id = task.assignee_id, actor.pk
        task.assignee = actor
        task.status = TaskStatus.IN_PROGRESS
    elif kind in {TaskEvent.Kind.CLAIMED, TaskEvent.Kind.ASSIGNED}:
        if kind == TaskEvent.Kind.CLAIMED:
            target = actor
        else:
            target = get_user_model().objects.select_for_update().filter(pk=assignee.pk, is_active=True).first()
            if target is None or not target.has_perm("tasks.view_task"):
                raise TaskConflict("Сотрудник недоступен для назначения.")
            if target.pk == task.assignee_id:
                raise TaskStateConflict("Этот сотрудник уже ответственный.")
            if not eligible_assignees(actor, task).filter(pk=target.pk).exists():
                raise PermissionDenied
        previous_assignee_id, next_assignee_id = task.assignee_id, target.pk
        task.assignee = target
        if kind == TaskEvent.Kind.CLAIMED and task.status == TaskStatus.NEW:
            task.status = TaskStatus.IN_PROGRESS
    elif kind == TaskEvent.Kind.CANCELLED:
        details["previous_status"] = task.status
        if task.status == TaskStatus.WAITING:
            details.update(previous_wait_until=instant(task.wait_until), previous_wait_reason=task.wait_reason)
        task.status = TaskStatus.CANCELLED
        task.wait_until, task.wait_reason = None, ""
    elif kind == TaskEvent.Kind.REOPENED:
        task.status = TaskStatus.IN_PROGRESS
    elif kind == TaskEvent.Kind.DELETED:
        task.deleted_at = now
    elif kind == TaskEvent.Kind.RESTORED:
        details["previous_deleted_at"] = instant(task.deleted_at)
        task.deleted_at = None
    elif kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED}:
        if task.status == TaskStatus.WAITING:
            details.update(previous_wait_until=instant(task.wait_until), previous_wait_reason=task.wait_reason)
        if kind == TaskEvent.Kind.WAITING:
            if wait_until <= now:
                raise TaskConflict("Следующий контроль должен быть в будущем.")
            task.status = TaskStatus.WAITING
            task.wait_until, task.wait_reason = wait_until, text
        else:
            task.status = TaskStatus.COMPLETED if kind == TaskEvent.Kind.COMPLETED else TaskStatus.IN_PROGRESS
            task.wait_until, task.wait_reason = None, ""

    if kind != TaskEvent.Kind.COMMENT:
        task.version += 1
        task.save(update_fields=["assignee", "status", "version", "wait_until", "wait_reason", "deleted_at", *edited_fields])
    record_task_event(
        task=task, actor=actor, kind=kind, text=text, command_key=command_key, created_at=now,
        details=details, previous_assignee_id=previous_assignee_id, next_assignee_id=next_assignee_id,
    )
    return task

