"""Изменения заявки и историю записываем одной транзакцией. При изменении состава блокируем импорт до строки заявки."""
from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .ingest_lock import lock_for_membership

from .models import (
    Organization,
    Request,
    RequestAssignment,
    RequestEmployee,
    RequestStatus,
    WorkwearEvent,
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


def _authorize(actor, permission):
    if (
        actor is None
        or not getattr(actor, "is_authenticated", False)
        or not getattr(actor, "is_active", False)
        or not actor.has_perm(f"workwear.{permission}")
    ):
        raise PermissionDenied("Недостаточно прав для операции со спецодеждой")


def _audit_entry(request_id, actor, event_type, **details):
    return WorkwearEvent(
        request_number=request_id,
        actor=actor,
        actor_username=actor.get_username(),
        event_type=event_type,
        details=details,
    )


def _audit(request_id, actor, event_type, **details):
    event = _audit_entry(request_id, actor, event_type, **details)
    event.save(force_insert=True)
    return event


def _lock_request(request_id, expected_version, *, status, membership_lock):
    # При изменении состава блокируем импорт до блокировки строки заявки.
    if membership_lock:
        lock_for_membership()
    req = Request.objects.select_for_update().get(pk=request_id)
    if type(expected_version) is not int or expected_version < 1:
        raise ValidationError("Требуется текущая версия заявки")
    if req.version != expected_version:
        raise WorkwearConflict(
            f"Заявка изменена: ожидалась версия {expected_version}, "
            f"текущая версия {req.version}"
        )
    if req.status != status:
        raise ValidationError("Недопустимая операция для текущего статуса заявки")
    return req


def _bump_draft_version(req, step=1):
    Request.objects.filter(pk=req.pk).update(version=F("version") + step)
    req.version += step


@transaction.atomic
def create_request(*, organization_id, actor):
    """Создание заявки и событие должны сохраняться вместе."""
    _authorize(actor, "add_request")
    if type(organization_id) is not int or not 0 < organization_id <= 9223372036854775807:
        raise ValidationError("Недопустимая организация")
    organization = Organization.objects.select_for_update().filter(
        pk=organization_id, requests_enabled=True).first()
    if organization is None:
        raise ValidationError("Создание заявок для организации не разрешено")
    req = Request.objects.create(
        organization=organization, created_by=actor,
    )
    _audit(req.pk, actor, "created", organization_id=organization.pk, snapshot_organization_name=organization.name)
    req.refresh_from_db()
    return req


def _complete_locked_draft(req, actor):
    """Завершаем черновик после проверки прав и версии под блокировкой заявки."""
    excluded_people = list(RequestEmployee.objects.filter(request_id=req.pk, assignments__isnull=True)
        .values("id", "employee_id", "snapshot_full_name", "snapshot_personnel_number"))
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
        req.pk, actor, "completed", excluded_members=len(excluded_people),
        final_members=final_members, final_assignments=final_assignments,
        excluded_people=excluded_people,
    )
    return CompletionResult(
        request_id=req.pk, version=req.version,
        excluded_members=len(excluded_people), final_members=final_members,
        final_assignments=final_assignments,
    )


@transaction.atomic
def reopen_request(*, request_id, actor, expected_version, reason=""):

    """Возврат требует отдельного права и актуальной версии заявки."""
    _authorize(actor, "reopen_request")
    if not isinstance(reason, str) or len(reason) > 500:
        raise ValidationError("Причина возврата должна содержать не более 500 символов")
    validate_text(reason)
    req = _lock_request(request_id, expected_version, status=RequestStatus.CLOSED, membership_lock=False)
    old_completed_at = req.completed_at.isoformat()
    old_completed_by_id = req.completed_by_id
    req.status = RequestStatus.DRAFT
    req.version += 1
    req.completed_at = None
    req.completed_by = None
    req.save(update_fields=["status", "version", "completed_at", "completed_by"])
    _audit(
        req.pk, actor, "reopened", previous_completed_at=old_completed_at,
        previous_completed_by_id=old_completed_by_id, reason=reason.strip(),
    )
    return req


@transaction.atomic
def delete_draft(*, request_id, actor, expected_version):
    """История удаления сохраняется после самого черновика."""
    _authorize(actor, "delete_request")
    req = _lock_request(request_id, expected_version, status=RequestStatus.DRAFT, membership_lock=False)

    _audit(req.pk, actor, "draft_deleted", version=req.version)
    req.delete()
