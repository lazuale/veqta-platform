"""Write request facts under the parent Work lock shared with completion and document links."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import reminder_services, services
from .models import (
    CancellationKind,
    ContactKind,
    EventKind,
    Request,
    RequestEntry,
    RequestEntryDocument,
    RequestStatus,
    ResponseKind,
    Work,
    WorkStatus,
)


def originals(work):
    from documents.models import Document

    return Document.objects.filter(pk__in=work.document_links.values("document_id"))


def lock_originals(work, document_ids):
    documents = list(originals(work).filter(pk__in=document_ids).order_by("pk").select_for_update())
    if len(documents) != len(document_ids):
        raise ValidationError("Выберите зарегистрированные оригиналы этой работы.")
    return documents


def lock_context(actor, work_id, request_id=None):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = services.locked_actor(actor)
    request = None
    if request_id is not None:
        request = Request.objects.select_for_update().get(pk=request_id, work=work)
    return work, actor, request


def check_date(occurred_on, now, first_sent=None):
    if occurred_on is None or occurred_on > timezone.localdate(now):
        raise ValidationError("Укажите фактическую дату контакта, которая уже наступила.")
    if first_sent is not None and occurred_on < first_sent:
        raise ValidationError("Дата контакта не может быть раньше первичной отправки.")


def closure_date(request, first_sent):
    closed_on = timezone.localdate(request.closed_at, timezone.get_default_timezone())
    if request.status == RequestStatus.CANCELLED:
        return closed_on
    # A sufficient contact and its closure are recorded together with the same timestamp and actor.
    matches = list(request.entries.filter(
        kind=ContactKind.RESPONSE, response_kind=ResponseKind.SUFFICIENT, recorded_at=request.closed_at,
    ).values_list("actor_id", "occurred_on")[:2])
    if len(matches) == 1:
        actor_id, occurred_on = matches[0]
        if actor_id == request.closed_by_id and first_sent <= occurred_on <= closed_on:
            return occurred_on
    raise ValidationError("Не удалось подтвердить дату исполнения запроса по истории ответов.")


def identity(subject, recipient):
    subject, recipient = subject.strip(), recipient.strip()
    if not subject or not recipient or max(len(subject), len(recipient)) > 255:
        raise ValidationError("Укажите предмет и адресата, до 255 символов в каждом поле.")
    return subject, recipient


def contact_replay(actor, work, request, key, digest):
    entry = RequestEntry.objects.select_related("request").filter(command_key=key).first()
    if entry is not None and (
        entry.actor_id != actor.pk or entry.request.work_id != work.pk
        or (request is not None and entry.request_id != request.pk) or entry.fingerprint != digest
    ):
        raise ValidationError("Ключ контакта уже использован для другого запроса.")
    return entry


def write_contact(request, actor, key, digest, kind, response_kind, occurred_on, now, text, documents):
    try:
        with transaction.atomic():
            entry = RequestEntry.objects.create(
                request=request, actor=actor, kind=kind, response_kind=response_kind, occurred_on=occurred_on,
                recorded_at=now, text=text, command_key=key, fingerprint=digest,
            )
    except IntegrityError as exc:
        if services.is_unique_violation(exc, "work_requestentry_command_key_key"):
            raise ValidationError("Ключ контакта уже использован.") from None
        raise
    RequestEntryDocument.objects.bulk_create([
        RequestEntryDocument(entry=entry, document=document) for document in documents
    ])
    return entry


@transaction.atomic
def register(actor, work_id, key, *, subject, recipient, occurred_on, due_on, text="", document_ids=()):
    work, actor, _ = lock_context(actor, work_id)
    subject, recipient = identity(subject, recipient)
    text, document_ids = text.strip(), sorted(set(document_ids))
    digest = services.fingerprint({
        "kind": ContactKind.SENT, "subject": subject, "recipient": recipient, "occurred_on": occurred_on,
        "due_on": due_on, "text": text, "documents": document_ids,
    })
    previous = contact_replay(actor, work, None, key, digest)
    if previous:
        return previous.request
    if work.status != WorkStatus.OPEN:
        raise ValidationError("Зарегистрировать запрос можно в открытой работе.")
    now = timezone.now()
    check_date(occurred_on, now)
    if due_on is None:
        raise ValidationError("Укажите срок ответа.")
    documents = lock_originals(work, document_ids)
    request = Request.objects.create(
        work=work, created_by=actor, created_at=now, subject=subject, recipient=recipient,
        initial_due_on=due_on, due_on=due_on,
    )
    write_contact(request, actor, key, digest, ContactKind.SENT, "", occurred_on, now, text, documents)
    return request


@transaction.atomic
def contact(actor, work_id, request_id, key, *, kind, occurred_on, response_kind="", text="", document_ids=()):
    work, actor, request = lock_context(actor, work_id, request_id)
    text, document_ids = text.strip(), sorted(set(document_ids))
    digest = services.fingerprint({
        "kind": kind, "occurred_on": occurred_on, "response_kind": response_kind,
        "text": text, "documents": document_ids,
    })
    previous = contact_replay(actor, work, request, key, digest)
    if previous:
        return previous
    waiting = work.status == WorkStatus.OPEN and request.status == RequestStatus.WAITING
    if kind == ContactKind.REPEATED:
        if not waiting or response_kind:
            raise ValidationError("Повторное обращение можно зафиксировать, пока ожидается ответ.")
    elif kind == ContactKind.RESPONSE:
        allowed = (ResponseKind.PARTIAL, ResponseKind.SUFFICIENT) if waiting else (ResponseKind.LATE,)
        if response_kind not in allowed or (request.status == RequestStatus.WAITING and not waiting):
            raise ValidationError("Состояние запроса изменилось. Откройте актуальную форму ответа.")
        if not text and not document_ids:
            raise ValidationError("Укажите содержание ответа или выберите оригинал.")
    else:
        raise ValidationError("Неизвестный вид контакта.")
    now = timezone.now()
    first_sent = request.entries.get(kind=ContactKind.SENT).occurred_on
    check_date(occurred_on, now, first_sent)
    if response_kind == ResponseKind.LATE and occurred_on < closure_date(request, first_sent):
        raise ValidationError("Дата позднего ответа не может быть раньше даты закрытия запроса.")
    documents = lock_originals(work, document_ids)
    entry = write_contact(request, actor, key, digest, kind, response_kind, occurred_on, now, text, documents)
    if response_kind == ResponseKind.SUFFICIENT:
        close_request(request, actor, now, RequestStatus.FULFILLED)
        reminder_services.stop_active(work, actor, now, "Запрос исполнен.", request=request)
    return entry


def close_request(request, actor, now, status, cancellation_kind=""):
    request.status, request.closed_at, request.closed_by = status, now, actor if now is not None else None
    request.cancellation_kind = cancellation_kind
    request.save(update_fields=["status", "closed_at", "closed_by", "cancellation_kind"])


def cancel(work, request, actor, now, cancellation_kind, reason, *, key=None, digest=None, via_work=False):
    if cancellation_kind not in CancellationKind.values:
        raise ValidationError("Укажите тип причины отмены.")
    close_request(request, actor, now, RequestStatus.CANCELLED, cancellation_kind)
    reminder_services.stop_active(work, actor, now, "Запрос отменён.", request=request)
    services.event(
        work, actor, EventKind.REQUEST_CANCELLED, request=request, key=key, digest=digest, text=reason,
        details={"cancellation_kind": cancellation_kind, "via_work": via_work},
    )


def cancel_waiting(work, actor, cancellation_kind, reason, now):
    for request in work.requests.select_for_update().filter(status=RequestStatus.WAITING).order_by("pk"):
        cancel(work, request, actor, now, cancellation_kind, reason, via_work=True)


@transaction.atomic
def change(actor, work_id, request_id, key, kind, *, reason, **data):
    work, actor, request = lock_context(actor, work_id, request_id)
    reason = reason.strip()
    digest = services.fingerprint({"request": request_id, "reason": reason, "data": data})
    if services.replay(actor, key, kind, digest, work_id):
        return request
    if not services.can_manage(actor, work):
        raise PermissionDenied
    if not reason:
        raise ValidationError("Укажите содержательную причину.")
    try:
        with transaction.atomic():
            apply_change(work, request, actor, key, digest, kind, reason, data)
    except IntegrityError as exc:
        if services.is_unique_violation(exc, "work_workevent_command_key_key"):
            raise ValidationError("Ключ операции уже использован.") from None
        raise
    return request


def apply_change(work, request, actor, key, digest, kind, reason, data):
    if kind in (EventKind.REQUEST_DUE_CHANGED, EventKind.REQUEST_CANCELLED) and (
        request.status != RequestStatus.WAITING or work.status != WorkStatus.OPEN
    ):
        raise ValidationError("Этим действием можно управлять только ожидаемым ответом.")
    details = {}
    if kind == EventKind.REQUEST_CANCELLED:
        cancel(work, request, actor, timezone.now(), data["cancellation_kind"], reason, key=key, digest=digest)
        return
    if kind == EventKind.REQUEST_DUE_CHANGED:
        if request.due_on != data["expected_due_on"]:
            raise ValidationError("Срок уже изменён. Откройте форму заново.")
        new_due = data["due_on"]
        if new_due is None or new_due == request.due_on:
            raise ValidationError("Укажите новый срок ответа.")
        details["changes"] = {"Срок ответа": {"old": request.due_on.isoformat(), "new": new_due.isoformat()}}
        request.due_on = new_due
        request.save(update_fields=["due_on"])
    elif kind == EventKind.REQUEST_CORRECTED:
        new_subject, new_recipient = identity(data["subject"], data["recipient"])
        if (request.subject, request.recipient) != (data["expected_subject"], data["expected_recipient"]):
            raise ValidationError("Реквизиты уже изменены. Откройте форму заново.")
        changes = {
            label: {"old": old, "new": new} for label, old, new in (
                ("Предмет", request.subject, new_subject), ("Адресат", request.recipient, new_recipient),
            ) if old != new
        }
        if not changes:
            raise ValidationError("Предмет и адресат не изменились.")
        details["changes"] = changes
        request.subject, request.recipient = new_subject, new_recipient
        request.save(update_fields=["subject", "recipient"])
    elif kind == EventKind.REQUEST_REOPENED:
        if work.status != WorkStatus.OPEN or request.status != RequestStatus.FULFILLED:
            raise ValidationError("Возобновить ошибочно исполненный запрос можно в открытой работе.")
        if request.closed_at != data["expected_closed_at"]:
            raise ValidationError("Запрос был закрыт повторно. Откройте форму заново.")
        close_request(request, actor, None, RequestStatus.WAITING)
    else:
        raise ValidationError("Неизвестное действие с запросом.")
    services.event(work, actor, kind, request=request, key=key, digest=digest, text=reason, details=details)
