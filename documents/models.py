from typing import ClassVar

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone

from .validators import validate_archive_component, validate_archive_path


class OrganizationScope(models.TextChoices):
    ORGANIZATIONS = "organizations", "По организациям"
    COMMON = "common", "Общие"


class ArchivePolicy(models.Model):
    direction = models.OneToOneField(
        "directories.Direction", on_delete=models.PROTECT, verbose_name="Направление"
    )
    folder = models.CharField(
        "Каталог направления", max_length=255, validators=[validate_archive_component]
    )
    monthly = models.BooleanField("Размещать по месяцам")

    class Meta:
        verbose_name = "Правило архивного размещения"
        verbose_name_plural = "Правила архивного размещения"
        default_permissions = ("add", "change", "view")
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(Lower("folder"), name="documents_archive_folder_ci_uq"),
        ]

    def __str__(self):
        return self.folder


class DocumentType(models.Model):
    code = models.CharField("Код", max_length=64, unique=True)
    name = models.CharField("Наименование", max_length=120)
    is_active = models.BooleanField("Активен", default=True)

    class Meta:
        verbose_name = "Вид документа"
        verbose_name_plural = "Виды документов"
        ordering: ClassVar[list[str]] = ["name", "pk"]
        default_permissions = ("add", "change", "view")
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(condition=Q(code__regex=r"^[a-z][a-z0-9_]*$"), name="documents_type_code_ck"),
            models.CheckConstraint(condition=Q(name__regex=r"\S"), name="documents_type_name_ck"),
        ]

    def __str__(self):
        return self.name


class Document(models.Model):
    title = models.CharField("Наименование", max_length=255)
    document_type = models.ForeignKey(
        "documents.DocumentType", on_delete=models.PROTECT, verbose_name="Вид документа"
    )
    direction = models.ForeignKey(
        "directories.Direction", on_delete=models.PROTECT, verbose_name="Направление"
    )
    organization_scope = models.CharField("Принадлежность", max_length=16, choices=OrganizationScope)
    document_date = models.DateField("Дата документа", null=True, blank=True)
    period_start = models.DateField("Период с", null=True, blank=True)
    period_end = models.DateField("Период по", null=True, blank=True)
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", editable=False
    )
    registered_at = models.DateTimeField(default=timezone.now, editable=False)
    original_filename = models.CharField("Исходное имя", max_length=255, editable=False)
    size_bytes = models.PositiveBigIntegerField("Размер, байт", editable=False)
    sha256 = models.CharField("SHA-256", max_length=64, editable=False, db_index=True)
    relative_path = models.CharField(
        "Фактический относительный путь", max_length=512,
        validators=[validate_archive_path], editable=False,
    )
    is_deleted = models.BooleanField(default=False, editable=False)
    replaced_by = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="replaces", editable=False,
    )
    organizations = models.ManyToManyField(
        "directories.Organization", through="DocumentOrganization", related_name="+",
        verbose_name="Организации", blank=True,
    )

    class Meta:
        verbose_name = "Документ"
        verbose_name_plural = "Документы"
        ordering: ClassVar[list[str]] = ["-registered_at", "-pk"]
        default_permissions = ("add", "change", "view")
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["-registered_at", "-id"],
                condition=Q(is_deleted=False),
                name="documents_live_order_idx",
            ),
            models.Index(
                fields=["relative_path"],
                opclasses=["varchar_pattern_ops"],
                condition=Q(is_deleted=False),
                name="documents_live_path_idx",
            ),
        ]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(condition=Q(title__regex=r"\S", original_filename__regex=r"\S"), name="documents_doc_content_ck"),
            models.CheckConstraint(condition=Q(organization_scope__in=OrganizationScope.values), name="documents_doc_scope_ck"),
            models.CheckConstraint(
                condition=Q(period_start__isnull=True, period_end__isnull=True)
                | Q(period_start__isnull=False, period_end__gte=F("period_start"), period_end__isnull=False),
                name="documents_doc_period_ck",
            ),
            models.CheckConstraint(condition=Q(document_date__isnull=False) | Q(period_start__isnull=False), name="documents_doc_date_or_period_ck"),
            models.CheckConstraint(condition=Q(sha256__regex=r"^[0-9a-f]{64}$", size_bytes__gte=0), name="documents_doc_bytes_ck"),
            models.CheckConstraint(
                condition=Q(relative_path__regex=r"^[^/]+(/[^/]+)*$")
                & ~Q(relative_path__regex=r"(^|/)\.{1,2}(/|$)")
                & ~Q(relative_path__regex=r'[\\:*?"<>|]'),
                name="documents_doc_relative_path_ck",
            ),
            models.UniqueConstraint(Lower("relative_path"), name="documents_doc_path_ci_uq"),
            models.CheckConstraint(condition=~Q(replaced_by=F("pk")), name="documents_replacement_not_self_ck"),
        ]

    def __str__(self):
        return self.title

    def pending_movements(self):
        return DocumentMovement.pending_for(self.pk)


class DocumentOrganization(models.Model):
    document = models.ForeignKey("documents.Document", on_delete=models.PROTECT)
    organization = models.ForeignKey("directories.Organization", on_delete=models.PROTECT)

    class Meta:
        default_permissions = ()
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["document", "organization"], name="documents_doc_org_uq"),
        ]


class DocumentEvent(models.Model):
    class Kind(models.TextChoices):
        REGISTERED = "registered", "Документ зарегистрирован"
        RECLASSIFIED = "reclassified", "Классификация изменена"
        DELETED = "deleted", "Документ удалён"
        RESTORED = "restored", "Документ восстановлен"
        REPLACED = "replaced", "Документ заменён"

    document = models.ForeignKey("documents.Document", on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=20, choices=Kind)
    text = models.TextField(blank=True)
    details = models.JSONField(default=dict, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering: ClassVar[list[str]] = ["-pk"]
        default_permissions = ()
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(condition=Q(kind__in=["registered", "reclassified", "deleted", "restored", "replaced"]), name="documents_event_kind_ck"),
            models.UniqueConstraint(fields=["document"], condition=Q(kind="registered"), name="documents_event_registration_uq"),
        ]


class DocumentRegistration(models.Model):
    """Долговечное намерение; документ появляется только после публикации."""

    id = models.UUIDField(primary_key=True, editable=False)
    relative_path = models.CharField(max_length=512, validators=[validate_archive_path])
    payload = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    abandoned_at = models.DateTimeField(null=True, blank=True, editable=False)
    abandon_reason = models.CharField(max_length=2000, blank=True, editable=False)
    document = models.OneToOneField(
        "documents.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        default_permissions = ()
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                Lower("relative_path"), condition=Q(document__isnull=True, abandoned_at__isnull=True),
                name="documents_pending_path_ci_uq",
            ),
            models.CheckConstraint(
                condition=Q(abandoned_at__isnull=True, abandon_reason="")
                | Q(abandoned_at__isnull=False, document__isnull=True, abandon_reason__regex=r"\S"),
                name="documents_registration_abandon_ck",
            ),
        ]


class DocumentMovement(models.Model):
    """Намерение переместить существующий оригинал без изменения его байтов."""

    class Kind(models.TextChoices):
        RECLASSIFIED = "reclassified", "Изменение классификации"
        DELETED = "deleted", "Удаление"
        RESTORED = "restored", "Восстановление"
        REPLACED = "replaced", "Замена оригинала"

    id = models.UUIDField(primary_key=True, editable=False)
    document = models.ForeignKey(Document, on_delete=models.PROTECT, related_name="+")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=20, choices=Kind, default=Kind.RECLASSIFIED)
    reason = models.TextField(blank=True)
    replacement_registration = models.OneToOneField(
        DocumentRegistration, null=True, blank=True, on_delete=models.PROTECT, related_name="replacement_movement",
    )
    source_path = models.CharField(max_length=512, validators=[validate_archive_path])
    target_path = models.CharField(max_length=512, validators=[validate_archive_path])
    payload = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    applied = models.BooleanField(default=False)
    completed = models.BooleanField(default=False)
    abandoned_at = models.DateTimeField(null=True, blank=True)
    abandon_reason = models.TextField(blank=True)

    @classmethod
    def pending_for(cls, document_id):
        return cls.objects.filter(completed=False).filter(
            Q(document_id=document_id) | Q(replacement_registration__document_id=document_id),
        )

    @property
    def source_deleted(self):
        return self.kind == self.Kind.RESTORED

    @property
    def target_deleted(self):
        return self.kind == self.Kind.DELETED

    class Meta:
        default_permissions = ()
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["document"], condition=Q(completed=False),
                name="documents_reclass_document_uq",
            ),
            models.UniqueConstraint(
                Lower("target_path"), condition=Q(completed=False),
                name="documents_reclass_target_uq",
            ),
            models.CheckConstraint(
                condition=Q(kind="reclassified", reason="")
                | Q(kind__in=["deleted", "restored", "replaced"], reason__regex=r"\S"),
                name="documents_movement_reason_ck",
            ),
            models.CheckConstraint(
                condition=Q(kind="replaced", replacement_registration__isnull=False)
                | (~Q(kind="replaced") & Q(replacement_registration__isnull=True)),
                name="documents_movement_replacement_ck",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(completed=False) | Q(applied=True) | Q(kind="replaced"))
                    & Q(abandoned_at__isnull=True, abandon_reason="")
                ) | (
                    Q(completed=True, applied=False, abandoned_at__isnull=False, abandon_reason__regex=r"\S")
                    & ~Q(kind="replaced")
                ),
                name="documents_reclass_state_ck",
            ),
        ]
