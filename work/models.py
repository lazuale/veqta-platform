from typing import ClassVar

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


class Priority(models.IntegerChoices):
    NORMAL = 1, "Обычный"
    HIGH = 2, "Высокий"
    CRITICAL = 3, "Критический"


class WorkStatus(models.TextChoices):
    OPEN = "open", "Открыта"
    COMPLETED = "completed", "Завершена"
    CANCELLED = "cancelled", "Отменена"


class CancellationKind(models.TextChoices):
    UNNECESSARY = "unnecessary", "Необходимость отпала"
    ERRONEOUS = "erroneous", "Ошибочная регистрация"


class EventKind(models.TextChoices):
    REGISTERED = "registered", "Работа зарегистрирована"
    EDITED = "edited", "Реквизиты изменены"
    ASSIGNED = "assigned", "Ответственный изменён"
    COMPLETED = "completed", "Работа завершена"
    CANCELLED = "cancelled", "Работа отменена"
    REOPENED = "reopened", "Работа возобновлена"
    COMMENT = "comment", "Комментарий"
    DOCUMENT_ATTACHED = "document_attached", "Документ прикреплён"
    DOCUMENT_DETACHED = "document_detached", "Исправлена документальная связь"
    DOCUMENT_HISTORICAL = "document_historical", "Добавлен исторический материал"

    REQUEST_DUE_CHANGED = "request_due_changed", "Изменён срок ответа"
    REQUEST_CANCELLED = "request_cancelled", "Запрос отменён"
    REQUEST_CORRECTED = "request_corrected", "Исправлены реквизиты запроса"
    REQUEST_REOPENED = "request_reopened", "Контроль запроса возобновлён"
    REMINDER_CREATED = "reminder_created", "Добавлено напоминание"
    REMINDER_CHANGED = "reminder_changed", "Изменено напоминание"
    REMINDER_RESOLVED = "reminder_resolved", "Обработано напоминание"


REQUEST_EVENTS = (
    EventKind.REQUEST_DUE_CHANGED,
    EventKind.REQUEST_CANCELLED,
    EventKind.REQUEST_CORRECTED,
    EventKind.REQUEST_REOPENED,
)

REMINDER_EVENTS = (
    EventKind.REMINDER_CREATED,
    EventKind.REMINDER_CHANGED,
    EventKind.REMINDER_RESOLVED,
)


class ContextFields(models.Model):
    direction = models.ForeignKey(
        "directories.direction",
        on_delete=models.PROTECT,
        verbose_name="Направление",
        related_name="%(app_label)s_%(class)s_records",
    )
    organizations = models.ManyToManyField(
        "directories.organization",
        blank=True,
        verbose_name="Организации",
        related_name="%(app_label)s_%(class)s_records",
    )
    sites = models.ManyToManyField(
        "directories.site",
        blank=True,
        verbose_name="Участки",
        related_name="%(app_label)s_%(class)s_records",
    )
    period_start = models.DateField("Начало периода", null=True, blank=True)
    period_end = models.DateField("Конец периода", null=True, blank=True)

    class Meta:
        abstract = True
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=(
                    Q(period_start__isnull=True, period_end__isnull=True)
                    | Q(
                        period_start__isnull=False,
                        period_end__isnull=False,
                        period_start__lte=F("period_end"),
                    )
                ),
                name="%(app_label)s_%(class)s_period_ck",
            ),
        ]


class Work(ContextFields):
    operation = models.ForeignKey(
        "directories.operation", on_delete=models.PROTECT, verbose_name="Операция"
    )
    subject = models.CharField("Уточнение предмета", max_length=255, blank=True, default="")
    description = models.TextField("Содержание и основание", blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_works"
    )
    created_at = models.DateTimeField(default=timezone.now)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="assigned_works",
        null=True,
        blank=True,
        verbose_name="Ответственный",
    )
    priority = models.PositiveSmallIntegerField("Приоритет", choices=Priority.choices, default=1)
    status = models.CharField(max_length=16, choices=WorkStatus.choices, default="open")
    due_on = models.DateField("Срок исполнения", null=True, blank=True)
    completed_on = models.DateField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="closed_works",
        null=True,
        blank=True,
    )
    cancellation_kind = models.CharField(
        max_length=16, choices=CancellationKind.choices, blank=True, default=""
    )
    revision = models.PositiveIntegerField(default=1)

    class Meta(ContextFields.Meta):
        default_permissions = ()
        permissions = (("manage_work", "Управление работами департамента"),)
        constraints: ClassVar = [
            *ContextFields.Meta.constraints,
            models.CheckConstraint(condition=Q(priority__in=[1, 2, 3]), name="work_priority_ck"),
            models.CheckConstraint(condition=Q(revision__gte=1), name="work_revision_ck"),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="open",
                        completed_on__isnull=True,
                        closed_at__isnull=True,
                        closed_by__isnull=True,
                        cancellation_kind="",
                    )
                    | Q(
                        status="completed",
                        completed_on__isnull=False,
                        closed_at__isnull=False,
                        closed_by__isnull=False,
                        cancellation_kind="",
                    )
                    | Q(
                        status="cancelled",
                        completed_on__isnull=True,
                        closed_at__isnull=False,
                        closed_by__isnull=False,
                        cancellation_kind__in=["unnecessary", "erroneous"],
                    )
                ),
                name="work_closure_ck",
            ),
        ]
        indexes: ClassVar = [
            models.Index(fields=["status", "due_on"], name="work_status_due_idx"),
            models.Index(fields=["assignee", "status"], name="work_assignee_status_idx"),
            models.Index(fields=["-created_at", "-id"], name="work_created_order_idx"),
        ]

    @property
    def title(self):
        parts = [self.operation.name, self.direction.name, self.subject]
        parts.extend(str(item) for item in self.organizations.all())
        parts.extend(str(item) for item in self.sites.all())
        if self.period_start:
            parts.append(f"{self.period_start:%d.%m.%Y}–{self.period_end:%d.%m.%Y}")
        return " · ".join(part for part in parts if part)

    def __str__(self):
        return self.title


class WorkIdentifier(models.Model):
    work = models.ForeignKey("work.work", on_delete=models.PROTECT, related_name="identifiers")
    value = models.CharField(max_length=255)
    normalized = models.CharField(max_length=512, db_index=True)

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["work", "value"], name="work_identifier_value_uq"),
            models.CheckConstraint(
                condition=Q(value__regex=r"\S", normalized__regex=r"\S"),
                name="work_identifier_text_ck",
            ),
        ]


class WorkEvent(models.Model):
    work = models.ForeignKey("work.work", on_delete=models.PROTECT, related_name="events")
    request = models.ForeignKey(
        "Request",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="events",
    )
    reminder = models.ForeignKey(
        "Reminder",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="events",
    )
    kind = models.CharField(max_length=32, choices=EventKind.choices)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="work_events"
    )
    recorded_at = models.DateTimeField(default=timezone.now)
    occurred_on = models.DateField(null=True, blank=True)
    text = models.TextField(blank=True, default="")
    details = models.JSONField(default=dict)
    command_key = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=Q(kind__in=EventKind.values), name="work_event_kind_ck"
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind__in=REQUEST_EVENTS, request__isnull=False, reminder__isnull=True)
                    | Q(kind__in=REMINDER_EVENTS, reminder__isnull=False, request__isnull=True)
                    | (
                        ~Q(kind__in=(*REQUEST_EVENTS, *REMINDER_EVENTS))
                        & Q(request__isnull=True, reminder__isnull=True)
                    )
                ),
                name="work_event_scope_ck",
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind="completed", occurred_on__isnull=False)
                    | (~Q(kind="completed") & Q(occurred_on__isnull=True))
                ),
                name="work_event_date_ck",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(
                        kind__in=[
                            "cancelled",
                            "reopened",
                            "comment",
                            "document_detached",
                            "document_historical",
                            *REQUEST_EVENTS,
                        ]
                    )
                    | Q(text__regex=r"\S")
                ),
                name="work_event_text_ck",
            ),
            models.UniqueConstraint(
                fields=["work"], condition=Q(kind="registered"), name="work_registered_once_uq"
            ),
        ]
        indexes: ClassVar = [
            models.Index(fields=["work", "recorded_at", "id"], name="work_event_order_idx"),
        ]

    @property
    def completion_originals(self):
        snapshots = self.details.get("originals") if isinstance(self.details, dict) else None
        originals = []
        for link in self.document_links.all():
            snapshot = snapshots.get(str(link.document_id)) if isinstance(snapshots, dict) else None
            if not isinstance(snapshot, dict) or not all(
                isinstance(snapshot.get(name), str) and snapshot[name].strip()
                for name in ("title", "filename", "context")
            ):
                snapshot = None
            originals.append((link.document_id, snapshot))
        return originals


class DocumentRole(models.TextChoices):
    BASIS = "basis", "Основание"
    MATERIAL = "material", "Материал"
    RESULT = "result", "Результат"


class WorkDocument(models.Model):
    work = models.ForeignKey(Work, on_delete=models.PROTECT, related_name="document_links")
    document = models.ForeignKey(
        "documents.document",
        on_delete=models.PROTECT,
        related_name="work_links",
    )
    role = models.CharField("Назначение", max_length=16, choices=DocumentRole.choices)

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["work", "document", "role"], name="work_document_role_uq"
            ),
            models.CheckConstraint(
                condition=Q(role__in=DocumentRole.values), name="work_document_role_ck"
            ),
        ]


class WorkEventDocument(models.Model):
    event = models.ForeignKey(WorkEvent, on_delete=models.PROTECT, related_name="document_links")
    document = models.ForeignKey(
        "documents.document",
        on_delete=models.PROTECT,
        related_name="work_event_links",
    )

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["event", "document"], name="work_event_document_uq"),
        ]


class RequestStatus(models.TextChoices):
    WAITING = "waiting", "Ожидаем ответа"
    FULFILLED = "fulfilled", "Исполнен"
    CANCELLED = "cancelled", "Отменён"


class Request(models.Model):
    work = models.ForeignKey(Work, on_delete=models.PROTECT, related_name="requests")
    subject = models.CharField("Предмет запроса", max_length=255)
    recipient = models.CharField("Адресат", max_length=255)
    initial_due_on = models.DateField()
    due_on = models.DateField("Срок ответа")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_requests"
    )
    created_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(
        max_length=16, choices=RequestStatus.choices, default=RequestStatus.WAITING
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="closed_requests",
    )
    cancellation_kind = models.CharField(
        max_length=16, choices=CancellationKind.choices, blank=True, default=""
    )

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=Q(subject__regex=r"\S", recipient__regex=r"\S"),
                name="work_request_text_ck",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="waiting",
                        closed_at__isnull=True,
                        closed_by__isnull=True,
                        cancellation_kind="",
                    )
                    | Q(
                        status="fulfilled",
                        closed_at__isnull=False,
                        closed_by__isnull=False,
                        cancellation_kind="",
                    )
                    | Q(
                        status="cancelled",
                        closed_at__isnull=False,
                        closed_by__isnull=False,
                        cancellation_kind__in=CancellationKind.values,
                    )
                ),
                name="work_request_closure_ck",
            ),
        ]
        indexes: ClassVar = [
            models.Index(fields=["status", "due_on", "id"], name="work_request_status_due_idx"),
        ]


class ContactKind(models.TextChoices):
    SENT = "sent", "Запрос направлен"
    REPEATED = "repeated", "Повторное обращение"
    RESPONSE = "response", "Получен ответ"


class ResponseKind(models.TextChoices):
    PARTIAL = "partial", "Частичный"
    SUFFICIENT = "sufficient", "Достаточный"
    LATE = "late", "Поздний"


class RequestEntry(models.Model):
    request = models.ForeignKey(Request, on_delete=models.PROTECT, related_name="entries")
    kind = models.CharField(max_length=16, choices=ContactKind.choices)
    response_kind = models.CharField(
        max_length=16, choices=ResponseKind.choices, blank=True, default=""
    )
    occurred_on = models.DateField("Фактическая дата")
    recorded_at = models.DateTimeField(default=timezone.now)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    text = models.TextField(blank=True, default="")
    command_key = models.UUIDField(unique=True)
    documents = models.ManyToManyField("documents.Document", through="RequestEntryDocument")

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["request"], condition=Q(kind="sent"), name="work_request_sent_once_uq"
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind=ContactKind.RESPONSE, response_kind__in=ResponseKind.values)
                    | Q(kind__in=[ContactKind.SENT, ContactKind.REPEATED], response_kind="")
                ),
                name="work_request_entry_kind_ck",
            ),
        ]
        indexes: ClassVar = [
            models.Index(
                fields=["request", "-recorded_at", "-id"], name="work_request_entry_order_idx"
            ),
        ]


class RequestEntryDocument(models.Model):
    entry = models.ForeignKey(RequestEntry, on_delete=models.PROTECT, related_name="document_links")
    document = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, related_name="request_entry_links"
    )

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["entry", "document"], name="work_request_entry_document_uq"
            ),
        ]


class ReminderResolution(models.TextChoices):
    DONE = "done", "Выполнено"
    CANCELLED = "cancelled", "Прекращено"


class Reminder(models.Model):
    work = models.ForeignKey(Work, on_delete=models.PROTECT, related_name="reminders")
    request = models.ForeignKey(
        Request,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reminders",
    )
    text = models.CharField("Контрольное действие", max_length=255, blank=True, default="")
    remind_at = models.DateTimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_reminders",
    )
    created_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="resolved_reminders",
    )
    resolution = models.CharField(
        max_length=16, choices=ReminderResolution.choices, blank=True, default=""
    )

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=(
                    Q(resolution="", resolved_at__isnull=True, resolved_by__isnull=True)
                    | Q(
                        resolution__in=ReminderResolution.values,
                        resolved_at__isnull=False,
                        resolved_by__isnull=False,
                    )
                ),
                name="work_reminder_resolution_ck",
            ),
        ]
        indexes: ClassVar = [
            models.Index(
                fields=["remind_at"],
                condition=Q(resolved_at__isnull=True),
                name="work_reminder_active_at_idx",
            ),
        ]
