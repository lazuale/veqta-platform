from typing import ClassVar

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone

from work.models import ContextFields


class Document(ContextFields):
    document_type = models.ForeignKey(
        "directories.documenttype", on_delete=models.PROTECT, verbose_name="Вид документа",
    )
    subject = models.CharField("Уточнение предмета", max_length=255, blank=True, default="")
    number = models.CharField("Номер документа", max_length=120, blank=True, default="")
    document_date = models.DateField("Дата документа", blank=True, null=True)
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="registered_documents",
    )
    registered_at = models.DateTimeField(default=timezone.now)
    original_filename = models.CharField(max_length=255)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64, db_index=True)
    relative_path = models.CharField(max_length=512)
    revision = models.PositiveIntegerField(default=1)

    class Meta(ContextFields.Meta):
        default_permissions = ()
        permissions = (("correct_document", "Исправление архивных реквизитов"),)
        constraints: ClassVar = [
            *ContextFields.Meta.constraints,
            models.UniqueConstraint(Lower("relative_path"), name="documents_path_uq"),
            models.CheckConstraint(
                condition=Q(original_filename__regex=r"\S") & ~Q(original_filename__regex=r"[/\\]"),
                name="documents_filename_ck",
            ),
            models.CheckConstraint(condition=Q(relative_path__regex=r"\S"), name="documents_path_ck"),
            models.CheckConstraint(
                condition=Q(size_bytes__gt=0, sha256__regex=r"^[0-9a-f]{64}$", revision__gte=1),
                name="documents_content_ck",
            ),
        ]
        indexes: ClassVar = [
            models.Index(fields=["-registered_at", "-id"], name="documents_registered_idx"),
        ]

    @property
    def title(self):
        parts = [self.document_type.name, self.subject, self.number]
        if self.document_date:
            parts.append(f"{self.document_date:%d.%m.%Y}")
        return " · ".join(part for part in parts if part)


class DocumentIdentifier(models.Model):
    document = models.ForeignKey(Document, on_delete=models.PROTECT, related_name="identifiers")
    value = models.CharField(max_length=255)
    normalized = models.CharField(max_length=512, db_index=True)

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["document", "value"], name="documents_identifier_value_uq"),
            models.CheckConstraint(
                condition=Q(value__regex=r"\S", normalized__regex=r"\S"),
                name="documents_identifier_text_ck",
            ),
        ]


class DocumentEventKind(models.TextChoices):
    METADATA_CHANGED = "metadata_changed", "Исправлены реквизиты"
    PATH_CHANGED = "path_changed", "Исправлено размещение"


class DocumentEvent(models.Model):
    document = models.ForeignKey(Document, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(default=timezone.now)
    kind = models.CharField(max_length=16, choices=DocumentEventKind.choices)
    details = models.JSONField()
    text = models.TextField()
    command_key = models.UUIDField(unique=True)

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=Q(kind__in=DocumentEventKind.values, text__regex=r"\S"),
                name="documents_event_kind_text_ck",
            ),
        ]
        indexes: ClassVar = [
            models.Index(fields=["document", "-recorded_at", "-id"], name="documents_event_order_idx"),
        ]


class DocumentCorrectionReceipt(models.Model):
    """Reserve a correction key when no document event was warranted."""

    id = models.UUIDField(primary_key=True, editable=False)
    document = models.ForeignKey(Document, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    fingerprint = models.CharField(max_length=64)

    class Meta:
        default_permissions = ()


class ArchiveKind(models.TextChoices):
    PUBLISH = "publish"
    MOVE = "move"


class ArchiveState(models.TextChoices):
    PENDING = "pending"
    COMMITTED = "committed"
    DONE = "done"
    ABORTED = "aborted"


class ArchiveOperation(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    kind = models.CharField(max_length=16, choices=ArchiveKind.choices, default=ArchiveKind.PUBLISH)
    state = models.CharField(max_length=16, choices=ArchiveState.choices, default=ArchiveState.PENDING)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    work = models.ForeignKey("work.work", on_delete=models.PROTECT, null=True, blank=True)
    document = models.ForeignKey(
        Document, on_delete=models.PROTECT, null=True, blank=True, related_name="archive_operations",
    )
    source_path = models.CharField(max_length=512, blank=True, default="")
    target_path = models.CharField(max_length=512)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    payload = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True, default="")

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=(
                    Q(state__in=["pending", "committed"], finished_at__isnull=True, reason="")
                    | Q(state="done", finished_at__isnull=False, reason="")
                    | Q(state="aborted", finished_at__isnull=False, reason__regex=r"\S")
                ),
                name="archive_operation_state_ck",
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind="publish", work__isnull=False, source_path="")
                    & (
                        Q(state__in=["pending", "aborted"], document__isnull=True)
                        | Q(state__in=["committed", "done"], document__isnull=False)
                    )
                    | Q(kind="move", work__isnull=True, document__isnull=False, source_path__regex=r"\S")
                    & ~Q(source_path__iexact=models.F("target_path"))
                ),
                name="archive_operation_kind_ck",
            ),
            models.CheckConstraint(
                condition=Q(size_bytes__gt=0, sha256__regex=r"^[0-9a-f]{64}$", target_path__regex=r"\S"),
                name="archive_operation_content_ck",
            ),
            models.UniqueConstraint(
                Lower("target_path"), condition=Q(state__in=["pending", "committed"]),
                name="archive_operation_path_uq",
            ),
            models.UniqueConstraint(
                fields=["document"], condition=Q(kind="publish", document__isnull=False),
                name="archive_operation_publish_uq",
            ),
            models.UniqueConstraint(
                fields=["document"], condition=Q(kind="move", state__in=["pending", "committed"]),
                name="archive_operation_active_move_uq",
            ),
        ]
        indexes: ClassVar = [
            models.Index(
                Lower("source_path"), condition=Q(kind="move", state__in=["pending", "committed"]),
                name="archive_operation_source_idx",
            ),
            models.Index(fields=["state", "created_at"], name="archive_operation_state_idx"),
        ]


class ArchiveBatch(models.Model):
    """Durable input and decisions for an interrupted multi-file registration."""

    id = models.UUIDField(primary_key=True, editable=False)
    work = models.ForeignKey("work.work", on_delete=models.PROTECT, related_name="archive_batches")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    payload = models.JSONField()
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["work"], condition=Q(active=True), name="archive_batch_active_uq"),
        ]


class AttachmentReceipt(models.Model):
    """Consume an attachment command key even when the requested link already exists."""

    id = models.UUIDField(primary_key=True, editable=False)
    work = models.ForeignKey("work.work", on_delete=models.PROTECT)
    document = models.ForeignKey(Document, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    role = models.CharField(max_length=16)

    class Meta:
        default_permissions = ()
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=Q(role__in=["basis", "material", "result"]),
                name="archive_attachment_role_ck",
            ),
        ]
