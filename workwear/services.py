"""Изменения заявки и историю записываем одной транзакцией. При изменении состава блокируем импорт до строки заявки."""

from dataclasses import asdict, dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .eligibility import latest_import, require_current
from .ingest_lock import lock_for_membership
from .limits import MAX_ITEMS_PER_MEMBER, MAX_REQUEST_MEMBERS, WRITE_BATCH_SIZE
from .models import (
    Employee,
    Organization,
    Request,
    RequestAssignment,
    RequestEmployee,
    RequestStatus,
    WorkwearEvent,
    WorkwearItem,
)
from .validators import validate_text


class WorkwearConflict(Exception):
    """Конфликт версии заявки."""


@dataclass(frozen=True)
class CompletionResult:
    request_id: int
    version: int
    excluded_members: int
    final_members: int
    final_assignments: int


@dataclass(frozen=True)
class SyncResult:
    request_id: int
    version: int
    changed: bool
    completion: dict | None


def _authorize(actor, permission):
    if (
        actor is None
        or not getattr(actor, "is_authenticated", False)
        or not getattr(actor, "is_active", False)
        or not actor.has_perm(f"workwear.{permission}")
    ):
        raise PermissionDenied("Недостаточно прав для операции со спецодеждой")


def _audit(request_id, actor, event_type, **details):
    return WorkwearEvent.objects.create(
        request_number=request_id,
        actor=actor,
        actor_username=actor.get_username(),
        event_type=event_type,
        details=details,
    )


def _lock_request(request_id, expected_version, *, status, membership_lock):
    # При изменении состава блокируем импорт до блокировки строки заявки.
    if membership_lock:
        lock_for_membership()
    req = Request.objects.select_for_update().get(pk=request_id)
    if type(expected_version) is not int or expected_version < 1:
        raise ValidationError("Требуется текущая версия заявки")
    if req.version != expected_version:
        raise WorkwearConflict(
            f"Заявка изменена: ожидалась версия {expected_version}, текущая версия {req.version}"
        )
    if req.status != status:
        raise ValidationError("Недопустимая операция для текущего статуса заявки")
    return req


def _bump_draft_version(req):
    Request.objects.filter(pk=req.pk).update(version=F("version") + 1)
    req.version += 1


@transaction.atomic
def create_request(*, organization_id, actor):
    """Создание заявки и событие должны сохраняться вместе."""
    _authorize(actor, "add_request")
    if type(organization_id) is not int or not 0 < organization_id <= 9223372036854775807:
        raise ValidationError("Недопустимая организация")
    organization = (
        Organization.objects.select_for_update()
        .filter(pk=organization_id, requests_enabled=True)
        .first()
    )
    if organization is None:
        raise ValidationError("Создание заявок для организации не разрешено")
    req = Request.objects.create(
        organization=organization,
        created_by=actor,
    )
    _audit(
        req.pk,
        actor,
        "created",
        organization_id=organization.pk,
        snapshot_organization_name=organization.name,
    )
    req.refresh_from_db()
    return req


def _complete_locked_draft(req, actor):
    """Завершаем черновик после проверки прав и версии под блокировкой заявки."""
    excluded_people = list(
        RequestEmployee.objects.filter(request_id=req.pk, assignments__isnull=True).values(
            "id", "employee_id", "snapshot_full_name", "snapshot_personnel_number"
        )
    )
    if excluded_people:
        RequestEmployee.objects.filter(pk__in=[member["id"] for member in excluded_people]).delete()

    final_members = RequestEmployee.objects.filter(request_id=req.pk).count()
    final_assignments = RequestAssignment.objects.filter(
        request_employee__request_id=req.pk,
    ).count()
    if not final_members or not final_assignments:
        # Исключение откатывает и ранее выполненные удаления.
        raise ValidationError("Нельзя завершить заявку без сотрудников с назначениями")

    req.status = RequestStatus.CLOSED
    req.version += 1
    req.completed_at = timezone.now()
    req.completed_by = actor
    req.save(update_fields=["status", "version", "completed_at", "completed_by"])
    _audit(
        req.pk,
        actor,
        "completed",
        excluded_members=len(excluded_people),
        final_members=final_members,
        final_assignments=final_assignments,
        excluded_people=excluded_people,
    )
    return CompletionResult(
        request_id=req.pk,
        version=req.version,
        excluded_members=len(excluded_people),
        final_members=final_members,
        final_assignments=final_assignments,
    )


def _validate_draft_members(members):
    if not isinstance(members, list) or len(members) > MAX_REQUEST_MEMBERS:
        raise ValidationError("Некорректный состав заявки")
    desired = {}
    for entry in members:
        if not isinstance(entry, dict) or set(entry) != {"employee_id", "item_ids"}:
            raise ValidationError("Некорректная запись сотрудника")
        employee_id, item_ids = entry["employee_id"], entry["item_ids"]
        if type(employee_id) is not int or employee_id <= 0 or employee_id in desired:
            raise ValidationError("Дубликат или неверный идентификатор сотрудника")
        if (
            not isinstance(item_ids, list)
            or len(item_ids) > MAX_ITEMS_PER_MEMBER
            or any(type(item_id) is not int or item_id <= 0 for item_id in item_ids)
            or len(item_ids) != len(set(item_ids))
        ):
            raise ValidationError("Некорректный список позиций")
        desired[employee_id] = set(item_ids)
    return desired


@transaction.atomic
def save_draft(*, request_id, actor, expected_version, members, finish=False):
    """Сохраняем состав, историю и завершение под одной блокировкой заявки."""
    _authorize(actor, "change_request")
    if type(finish) is not bool:
        raise ValidationError("Некорректный признак завершения")
    desired = _validate_draft_members(members)
    request_record = _lock_request(
        request_id,
        expected_version,
        status=RequestStatus.DRAFT,
        membership_lock=True,
    )
    item_ids = {item_id for requested in desired.values() for item_id in requested}
    items = dict(
        WorkwearItem.objects.filter(pk__in=item_ids).order_by().values_list("pk", "is_active")
    )
    if set(items) != item_ids:
        raise ValidationError("Неизвестная позиция спецодежды")

    existing_members = RequestEmployee.objects.filter(request_id=request_id).prefetch_related(
        "assignments"
    )
    members_by_employee = {member.employee_id: member for member in existing_members}
    current_items = {
        employee_id: {assignment.item_id: assignment.pk for assignment in member.assignments.all()}
        for employee_id, member in members_by_employee.items()
    }
    new_employee_ids = sorted(desired.keys() - members_by_employee.keys())
    removed_employee_ids = sorted(members_by_employee.keys() - desired.keys())
    added_items = {
        employee_id: requested - current_items.get(employee_id, {}).keys()
        for employee_id, requested in desired.items()
    }
    removed_items = {
        employee_id: assignments.keys() - desired.get(employee_id, set())
        for employee_id, assignments in current_items.items()
    }
    # Неактивную позицию можно оставить в составе, пока она уже назначена.
    if any(not items[item_id] for added in added_items.values() for item_id in added):
        raise ValidationError("Нельзя назначить неактивную позицию")
    employees = Employee.objects.select_related("organization").in_bulk(new_employee_ids)
    if len(employees) != len(new_employee_ids):
        raise ValidationError("Некоторые сотрудники отсутствуют в справочнике")
    if employees:
        latest = latest_import()
        for employee_id in new_employee_ids:
            require_current(
                employees[employee_id],
                organization_id=request_record.organization_id,
                latest=latest,
            )

    if removed_employee_ids:
        RequestEmployee.objects.filter(
            pk__in=[members_by_employee[employee_id].pk for employee_id in removed_employee_ids],
        ).delete()
    new_members = [
        RequestEmployee(
            request=request_record,
            employee=employees[employee_id],
            organization_id=request_record.organization_id,
        )
        for employee_id in desired
        if employee_id in employees
    ]
    if new_members:
        RequestEmployee.objects.bulk_create(new_members, batch_size=WRITE_BATCH_SIZE)
        members_by_employee.update((member.employee_id, member) for member in new_members)
    assignment_ids_to_remove = [
        current_items[employee_id][item_id]
        for employee_id, items_to_remove in removed_items.items()
        if employee_id in desired
        for item_id in items_to_remove
    ]
    if assignment_ids_to_remove:
        RequestAssignment.objects.filter(pk__in=assignment_ids_to_remove).delete()
    new_assignments = [
        RequestAssignment(request_employee_id=members_by_employee[employee_id].pk, item_id=item_id)
        for employee_id, items_to_add in added_items.items()
        for item_id in sorted(items_to_add)
    ]
    if new_assignments:
        RequestAssignment.objects.bulk_create(new_assignments, batch_size=WRITE_BATCH_SIZE)

    changed = bool(
        removed_employee_ids or new_members or assignment_ids_to_remove or new_assignments
    )
    if changed:
        _bump_draft_version(request_record)
        _audit(
            request_id,
            actor,
            "draft_synced",
            members=len(desired),
            assignments=sum(map(len, desired.values())),
            changes={
                "members_added": [
                    {
                        "employee_id": employee_id,
                        "full_name": employees[employee_id].full_name,
                        "personnel_number": employees[employee_id].personnel_number,
                        "snapshot_organization_name": employees[employee_id].organization.name,
                    }
                    for employee_id in new_employee_ids
                ],
                "members_removed": [
                    {
                        "employee_id": employee_id,
                        "full_name": members_by_employee[employee_id].snapshot_full_name,
                        "personnel_number": members_by_employee[
                            employee_id
                        ].snapshot_personnel_number,
                        "snapshot_organization_name": members_by_employee[
                            employee_id
                        ].snapshot_organization_name,
                        "item_ids": sorted(current_items[employee_id]),
                    }
                    for employee_id in removed_employee_ids
                ],
                "assignments_added": [
                    {"employee_id": employee_id, "item_id": item_id}
                    for employee_id in sorted(added_items)
                    for item_id in sorted(added_items[employee_id])
                ],
                "assignments_removed": [
                    {"employee_id": employee_id, "item_id": item_id}
                    for employee_id in sorted(removed_items)
                    for item_id in sorted(removed_items[employee_id])
                ],
            },
        )
    completion = asdict(_complete_locked_draft(request_record, actor)) if finish else None
    return SyncResult(request_id, request_record.version, changed, completion)


@transaction.atomic
def reopen_request(*, request_id, actor, expected_version, reason=""):
    """Возврат требует отдельного права и актуальной версии заявки."""
    _authorize(actor, "reopen_request")
    if not isinstance(reason, str) or len(reason) > 500:
        raise ValidationError("Причина возврата должна содержать не более 500 символов")
    validate_text(reason)
    req = _lock_request(
        request_id, expected_version, status=RequestStatus.CLOSED, membership_lock=False
    )
    old_completed_at = req.completed_at.isoformat()
    old_completed_by_id = req.completed_by_id
    req.status = RequestStatus.DRAFT
    req.version += 1
    req.completed_at = None
    req.completed_by = None
    req.save(update_fields=["status", "version", "completed_at", "completed_by"])
    _audit(
        req.pk,
        actor,
        "reopened",
        previous_completed_at=old_completed_at,
        previous_completed_by_id=old_completed_by_id,
        reason=reason.strip(),
    )
    return req


@transaction.atomic
def delete_draft(*, request_id, actor, expected_version):
    """История удаления сохраняется после самого черновика."""
    _authorize(actor, "delete_request")
    req = _lock_request(
        request_id, expected_version, status=RequestStatus.DRAFT, membership_lock=False
    )

    _audit(req.pk, actor, "draft_deleted", version=req.version)
    req.delete()
