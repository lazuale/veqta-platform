from contextlib import contextmanager
from typing import ClassVar

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime


class TaskStatus(models.TextChoices):
    NEW = "new", "Новая"
    IN_PROGRESS = "in_progress", "В работе"
    WAITING = "waiting", "Ожидание"
    COMPLETED = "completed", "Завершена"
    CANCELLED = "cancelled", "Отменена"


class TaskPriority(models.IntegerChoices):
    NORMAL = 1, "Обычный"
    HIGH = 2, "Высокий"
    CRITICAL = 3, "Критический"


class Task(models.Model):
    title = models.CharField("Наименование", max_length=255)
    description = models.TextField("Содержание и основание")
    direction = models.ForeignKey(
        "directories.Direction", on_delete=models.PROTECT, verbose_name="Направление"
    )
    additional_direction = models.ForeignKey(
        "directories.Direction", on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, verbose_name="Дополнительное направление",
    )
    organizations = models.ManyToManyField(
        "directories.Organization",
        through="TaskOrganization",
        related_name="+",
        verbose_name="Организации",
        blank=True,
    )
    period_start = models.DateField("Период с", null=True, blank=True)
    period_end = models.DateField("Период по", null=True, blank=True)
    due_at = models.DateTimeField("Срок исполнения", null=True, blank=True)
    wait_until = models.DateTimeField("Следующий контроль", null=True, blank=True)
    wait_reason = models.TextField("Причина ожидания", blank=True)
    priority = models.PositiveSmallIntegerField(
        "Приоритет", choices=TaskPriority, default=TaskPriority.NORMAL
    )
    status = models.CharField(
        "Состояние", max_length=20, choices=TaskStatus, default=TaskStatus.NEW
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False)
    registration_key = models.UUIDField(editable=False)
    version = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        verbose_name = "Задача"
        verbose_name_plural = "Задачи"
        default_permissions = ("add", "change", "view")
        permissions = (("coordinate_task", "Координация задач аналитиков своего отдела"),)
        ordering: ClassVar[list[str]] = ["-priority", "-created_at", "-pk"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(title__regex=r"\S", description__regex=r"\S"),
                name="tasks_task_content_present",
            ),
            models.CheckConstraint(
                condition=Q(status=TaskStatus.NEW)
                | Q(status=TaskStatus.IN_PROGRESS)
                | Q(status=TaskStatus.WAITING)
                | Q(status=TaskStatus.COMPLETED)
                | Q(status=TaskStatus.CANCELLED),
                name="tasks_task_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(priority__in=TaskPriority.values), name="tasks_task_priority_valid"
            ),
            models.CheckConstraint(
                condition=Q(status__in=[TaskStatus.NEW, TaskStatus.CANCELLED])
                | (
                    Q(assignee__isnull=False)
                    & Q(status__in=[TaskStatus.IN_PROGRESS, TaskStatus.WAITING, TaskStatus.COMPLETED])
                ),
                name="tasks_task_assignee_by_status",
            ),
            models.CheckConstraint(
                condition=Q(period_start__isnull=True, period_end__isnull=True)
                | Q(
                    period_start__isnull=False,
                    period_end__gte=F("period_start"),
                    period_end__isnull=False,
                ),
                name="tasks_task_period_valid",
            ),
            models.CheckConstraint(
                condition=Q(status=TaskStatus.WAITING, wait_until__isnull=False, wait_reason__regex=r"\S")
                | (~Q(status=TaskStatus.WAITING) & Q(wait_until__isnull=True, wait_reason="")),
                name="tasks_task_wait_valid",
            ),
            models.CheckConstraint(
                condition=Q(additional_direction__isnull=True) | ~Q(additional_direction=F("direction")),
                name="tasks_task_distinct_directions",
            ),
            models.CheckConstraint(condition=Q(version__gte=1), name="tasks_task_version_positive"),
            models.UniqueConstraint(
                fields=["created_by", "registration_key"], name="tasks_task_registration_unique"
            ),
        ]

    def __str__(self):
        return self.title

    def is_overdue(self, now):
        return (
            self.deleted_at is None
            and self.status not in {TaskStatus.COMPLETED, TaskStatus.CANCELLED}
            and self.due_at is not None and self.due_at <= now
        )

    def is_wait_due(self, now):
        return self.deleted_at is None and self.status == TaskStatus.WAITING and self.wait_until <= now


class TaskOrganization(models.Model):
    task = models.ForeignKey(Task, on_delete=models.PROTECT)
    organization = models.ForeignKey("directories.Organization", on_delete=models.PROTECT)

    class Meta:
        default_permissions = ()
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["task", "organization"], name="tasks_task_organization_unique"
            ),
        ]


class DocumentRole(models.TextChoices):
    BASIS = "basis", "Основание"
    MATERIAL = "material", "Материалы"
    RESULT = "result", "Результат"


class TaskDocument(models.Model):
    """Назначение конкретного оригинала в конкретной задаче."""

    task = models.ForeignKey(Task, on_delete=models.PROTECT, related_name="document_links")
    document = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, related_name="task_links",
    )
    role = models.CharField(max_length=16, choices=DocumentRole)

    class Meta:
        default_permissions = ()
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["task", "document", "role"], name="tasks_document_role_uq"),
            models.CheckConstraint(condition=Q(role__in=DocumentRole.values), name="tasks_document_role_ck"),
        ]


class TaskDocumentRegistration(models.Model):
    """Долговечный контекст штатной регистрации оригинала из задачи."""

    registration = models.OneToOneField(
        "documents.DocumentRegistration", primary_key=True, on_delete=models.PROTECT,
        related_name="task_intent",
    )
    task = models.ForeignKey(Task, on_delete=models.PROTECT, related_name="document_registrations")
    role = models.CharField(max_length=16, choices=DocumentRole)
    task_version = models.PositiveIntegerField()

    @contextmanager
    def complete_original(self):
        """Удерживает Task первой и подтверждает связь вместе с оригиналом."""
        from .services import OPEN_STATUSES, record_document_link

        with transaction.atomic(durable=True):
            task = Task.objects.select_for_update().get(pk=self.task_id)
            intent = TaskDocumentRegistration.objects.select_related("registration").select_for_update(
                of=("registration",),
            ).get(pk=self.pk, task=task)
            registration = intent.registration
            pending = registration.document_id is None
            if pending and (task.deleted_at is not None or task.status not in OPEN_STATUSES):
                raise ValidationError("Нарушен контекст незавершённой регистрации задачи.")
            yield registration
            if pending:
                registration.refresh_from_db(fields=["document"])
                document = registration.document
                if document is None:
                    raise ValidationError("Оригинал задачи не зарегистрирован.")
                record_document_link(
                    task=task, document=document, actor_id=document.registered_by_id,
                    kind=TaskEvent.Kind.DOCUMENT_ATTACHED, role=intent.role, registration_id=intent.pk,
                )

    class Meta:
        default_permissions = ()
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(role__in=DocumentRole.values, task_version__gte=1),
                name="tasks_document_registration_context_ck",
            ),
        ]


# Shared predicate for the historical lookup index and anchor query plans.
TASK_EVENT_LOOKUP_KINDS = ("registered", "edited", "reopened", "waiting", "resumed", "completed", "cancelled", "assigned")


class TaskEvent(models.Model):
    class Kind(models.TextChoices):
        REGISTERED = "registered", "Задача зарегистрирована"
        TAKEN = "taken", "Задача принята в работу"
        COMPLETED = "completed", "Задача завершена"
        COMMENT = "comment", "Комментарий"
        WAITING = "waiting", "Назначен следующий контроль"
        RESUMED = "resumed", "Работа продолжена"
        CLAIMED = "claimed", "Ответственность принята"
        ASSIGNED = "assigned", "Ответственный назначен"
        CANCELLED = "cancelled", "Задача отменена"
        REOPENED = "reopened", "Задача возобновлена"
        DELETED = "deleted", "Задача удалена"
        RESTORED = "restored", "Задача восстановлена"
        EDITED = "edited", "Сведения о задаче изменены"
        DOCUMENT_ATTACHED = "document_attached", "Документ прикреплён"
        DOCUMENT_DETACHED = "document_detached", "Документ исключён"
        PRIMARY_COMPLETED = "primary_completed", "Работа по основному направлению выполнена"

    task = models.ForeignKey(Task, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    previous_assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True, blank=True
    )
    next_assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True, blank=True
    )
    kind = models.CharField(max_length=20, choices=Kind)
    text = models.TextField(blank=True)
    details = models.JSONField(default=dict, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    command_key = models.UUIDField(null=True, editable=False)

    class Meta:
        ordering: ClassVar[list[str]] = ["-pk"]
        default_permissions = ()
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["task", "id"], condition=Q(kind__in=TASK_EVENT_LOOKUP_KINDS),
                         name="tasks_event_anchor_idx"),
        ]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(kind="registered")
                | Q(kind="taken")
                | Q(kind="completed")
                | Q(kind="comment") | Q(kind="waiting") | Q(kind="resumed")
                | Q(kind="claimed") | Q(kind="assigned")
                | Q(kind="cancelled") | Q(kind="reopened") | Q(kind="deleted") | Q(kind="restored")
                | Q(kind="edited") | Q(kind="document_attached") | Q(kind="document_detached")
                | Q(kind="primary_completed"),
                name="tasks_event_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(kind="registered") | Q(kind="taken") | Q(kind="resumed") | Q(kind="edited") | Q(kind="document_attached") | Q(text__regex=r"\S")
                | Q(models.Case(
                    models.When(
                        kind="completed",
                        details__result_documents__0__document_id__regex=r"^[1-9][0-9]*$",
                        details__result_documents__0__title__regex=r"\S",
                        details__result_documents__0__sha256__regex=r"^[0-9a-f]{64}$",
                        then=models.Value(True),
                    ),
                    default=models.Value(False),
                    output_field=models.BooleanField(),
                )),
                name="tasks_event_text_present",
            ),
            models.CheckConstraint(
                condition=~Q(kind__in=["claimed", "assigned"])
                | (Q(next_assignee__isnull=False)
                   & (Q(previous_assignee__isnull=True) | ~Q(previous_assignee=F("next_assignee")))
                   & (~Q(kind="claimed") | Q(previous_assignee__isnull=False, next_assignee=F("actor")))),
                name="tasks_event_transfer_valid",
            ),
            models.UniqueConstraint(
                fields=["task", "actor", "command_key"], name="tasks_event_command_unique"
            ),
            models.UniqueConstraint(
                fields=["task"], condition=Q(kind="registered"), name="tasks_event_registration_unique"
            ),
        ]

    @property
    def document_role_label(self):
        role = self.details.get("role")
        return DocumentRole(role).label if role in DocumentRole.values else ""

    @property
    def control_at(self):
        value = self.details.get("wait_until")
        return parse_datetime(value) if value else None

    @property
    def edit_rows(self):
        def display(field, value):
            if value is None or value == []:
                return "Не указано"
            if field in {"direction", "additional_direction"}:
                return value["name"]
            if field == "organizations":
                return ", ".join(item["name"] for item in value)
            if field == "priority":
                return TaskPriority(value).label
            if field == "due_at":
                return timezone.localtime(parse_datetime(value)).strftime("%d.%m.%Y %H:%M:%S")
            return value

        return [
            {
                "label": Task._meta.get_field(field).verbose_name,
                "before": display(field, values["before"]),
                "after": display(field, values["after"]),
            }
            for field, values in self.details.get("differences", {}).items()
        ]


class Notification(models.Model):
    class Kind(models.TextChoices):
        EVENT = "event", "Событие"
        COMMISSION_COMPLETED = "commission_completed", "Поручение завершено"
        DUE_SOON = "due_soon", "Приближается срок"
        OVERDUE = "overdue", "Просрочка"
        WAIT_DUE = "wait_due", "Истёкшее ожидание"

    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    event = models.ForeignKey(TaskEvent, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=24, choices=Kind)
    management_only = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    read_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        default_permissions = ()
        ordering: ClassVar[list[str]] = ["-created_at", "-pk"]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["recipient", "-created_at", "-id"], name="tasks_notice_order_idx"),
        ]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["recipient", "event", "kind"], name="tasks_notification_semantic_uq"),
            models.CheckConstraint(
                condition=Q(kind="event", management_only=False)
                | Q(kind="due_soon", management_only=False)
                | Q(kind="commission_completed", management_only=True)
                | Q(kind="overdue") | Q(kind="wait_due"),
                name="tasks_notification_kind_ck",
            ),
        ]
