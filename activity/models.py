"""I03b declarative physical model; no application mutation paths."""

from django.conf import settings
from django.contrib.postgres.indexes import HashIndex
from django.db import models
from django.db.models import F, Q, Value
from django.db.models.functions import Cast, Replace
from django.db.models.lookups import Exact, LessThanOrEqual

PATH_PATTERN = (
    r"^d-[0-9]+/[0-9]{4}(/(0[1-9]|1[0-2]))?/k-[0-9]+/[0-9a-f]{32}(\.[a-z0-9]{1,10})?$"
)
HEX_PATTERN = r"^[0-9a-f]{64}$"


class Direction(models.Model):
    id = models.BigAutoField(primary_key=True)
    label = models.TextField()
    is_active = models.BooleanField()
    code = models.TextField()

    class Meta:
        db_table = "direction"
        constraints = (
            models.UniqueConstraint(fields=("code",), name="direction_code_unique"),
            models.CheckConstraint(
                name="direction_label", condition=Q(label__regex=r"[^[:space:]]")
            ),
            models.CheckConstraint(
                name="direction_code", condition=Q(code__regex="^[A-Za-z0-9_]+$")
            ),
        )


class OperationKind(models.Model):
    id = models.BigAutoField(primary_key=True)
    label = models.TextField()
    is_active = models.BooleanField()
    code = models.TextField()

    class Meta:
        db_table = "operation_kind"
        constraints = (
            models.UniqueConstraint(
                fields=("code",), name="operation_kind_code_unique"
            ),
            models.CheckConstraint(
                name="operation_kind_label", condition=Q(label__regex=r"[^[:space:]]")
            ),
            models.CheckConstraint(
                name="operation_kind_code", condition=Q(code__regex="^[A-Za-z0-9_]+$")
            ),
        )


class DocumentKind(models.Model):
    id = models.BigAutoField(primary_key=True)
    label = models.TextField()
    is_active = models.BooleanField()
    code = models.TextField()

    class Meta:
        db_table = "document_kind"
        constraints = (
            models.UniqueConstraint(fields=("code",), name="document_kind_code_unique"),
            models.CheckConstraint(
                name="document_kind_label", condition=Q(label__regex=r"[^[:space:]]")
            ),
            models.CheckConstraint(
                name="document_kind_code", condition=Q(code__regex="^[A-Za-z0-9_]+$")
            ),
        )


class Organization(models.Model):
    id = models.BigAutoField(primary_key=True)
    label = models.TextField()
    is_active = models.BooleanField()

    class Meta:
        db_table = "organization"
        constraints = (
            models.CheckConstraint(
                name="organization_label", condition=Q(label__regex=r"[^[:space:]]")
            ),
        )


class Site(models.Model):
    id = models.BigAutoField(primary_key=True)
    label = models.TextField()
    is_active = models.BooleanField()

    class Meta:
        db_table = "site"
        constraints = (
            models.CheckConstraint(
                name="site_label", condition=Q(label__regex=r"[^[:space:]]")
            ),
        )


class Work(models.Model):
    id = models.BigAutoField(primary_key=True)
    direction = models.ForeignKey("Direction", on_delete=models.PROTECT)
    operation_kind = models.ForeignKey("OperationKind", on_delete=models.PROTECT)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True
    )
    period_start = models.DateField(null=True)
    period_end = models.DateField(null=True)
    context_note = models.TextField(null=True)
    description = models.TextField(null=True)
    state = models.TextField()
    due_date = models.DateField(null=True)
    priority = models.TextField()

    class Meta:
        db_table = "work"
        permissions = (
            ("participate_activity", "May participate in department activity"),
            ("manage_activity", "May manage activity and delegate assignments"),
            ("correct_archive", "May correct archive metadata"),
            ("manage_catalog", "May manage activity catalogs"),
            ("read_control", "May read management control"),
        )
        constraints = (
            models.CheckConstraint(
                name="work_period",
                condition=(Q(period_start__isnull=True) & Q(period_end__isnull=True))
                | (
                    Q(period_start__isnull=False)
                    & Q(period_end__isnull=False)
                    & Q(period_start__lte=F("period_end"))
                ),
            ),
            models.CheckConstraint(
                name="work_state",
                condition=Q(state__in=("open", "completed", "cancelled")),
            ),
            models.CheckConstraint(
                name="work_priority",
                condition=Q(priority__in=("normal", "high", "critical")),
            ),
        )


class Document(models.Model):
    id = models.BigAutoField(primary_key=True)
    direction = models.ForeignKey("Direction", on_delete=models.PROTECT)
    document_kind = models.ForeignKey("DocumentKind", on_delete=models.PROTECT)
    period_start = models.DateField(null=True)
    period_end = models.DateField(null=True)
    context_note = models.TextField(null=True)
    number = models.TextField(null=True)
    document_date = models.DateField(null=True)
    original_name = models.TextField()
    size_bytes = models.BigIntegerField()
    sha256 = models.TextField()
    relative_path = models.TextField()

    class Meta:
        db_table = "document"
        constraints = (
            models.UniqueConstraint(
                fields=("relative_path",), name="document_relative_path_unique"
            ),
            models.CheckConstraint(
                name="document_period",
                condition=(Q(period_start__isnull=True) & Q(period_end__isnull=True))
                | (
                    Q(period_start__isnull=False)
                    & Q(period_end__isnull=False)
                    & Q(period_start__lte=F("period_end"))
                ),
            ),
            models.CheckConstraint(
                name="document_original_name",
                condition=Q(original_name__regex=r"[^[:space:]]"),
            ),
            models.CheckConstraint(
                name="document_size", condition=Q(size_bytes__gte=0)
            ),
            models.CheckConstraint(
                name="document_sha256", condition=Q(sha256__regex=HEX_PATTERN)
            ),
            models.CheckConstraint(
                name="document_path",
                condition=Q(relative_path__regex=PATH_PATTERN)
                & LessThanOrEqual(
                    models.Func(
                        F("relative_path"),
                        function="octet_length",
                        output_field=models.IntegerField(),
                    ),
                    Value(240),
                ),
            ),
        )


class Request(models.Model):
    id = models.BigAutoField(primary_key=True)
    work = models.ForeignKey("Work", on_delete=models.PROTECT)
    subject = models.TextField()
    recipient = models.TextField()
    due_date = models.DateField()
    state = models.TextField()

    class Meta:
        db_table = "request"
        constraints = (
            models.CheckConstraint(
                name="request_subject", condition=Q(subject__regex=r"[^[:space:]]")
            ),
            models.CheckConstraint(
                name="request_recipient", condition=Q(recipient__regex=r"[^[:space:]]")
            ),
            models.CheckConstraint(
                name="request_state",
                condition=Q(state__in=("pending", "fulfilled", "cancelled")),
            ),
            models.UniqueConstraint(name="request_id_work", fields=("id", "work")),
        )


class Reminder(models.Model):
    id = models.BigAutoField(primary_key=True)
    work = models.ForeignKey("Work", on_delete=models.PROTECT)
    request = models.ForeignKey("Request", on_delete=models.PROTECT, null=True)
    action_note = models.TextField(null=True)
    attention_at = models.DateTimeField()
    state = models.TextField()

    class Meta:
        db_table = "reminder"
        constraints = (
            models.CheckConstraint(
                name="reminder_state",
                condition=Q(state__in=("active", "handled", "stopped")),
            ),
        )


class WorkOrganization(models.Model):
    id = models.BigAutoField(primary_key=True)
    work = models.ForeignKey("Work", on_delete=models.PROTECT)
    organization = models.ForeignKey("Organization", on_delete=models.PROTECT)

    class Meta:
        db_table = "work_organization"
        constraints = (
            models.UniqueConstraint(
                name="work_organization_pair", fields=("work", "organization")
            ),
        )


class WorkSite(models.Model):
    id = models.BigAutoField(primary_key=True)
    work = models.ForeignKey("Work", on_delete=models.PROTECT)
    site = models.ForeignKey("Site", on_delete=models.PROTECT)

    class Meta:
        db_table = "work_site"
        constraints = (
            models.UniqueConstraint(name="work_site_pair", fields=("work", "site")),
        )


class DocumentOrganization(models.Model):
    id = models.BigAutoField(primary_key=True)
    document = models.ForeignKey("Document", on_delete=models.PROTECT)
    organization = models.ForeignKey("Organization", on_delete=models.PROTECT)

    class Meta:
        db_table = "document_organization"
        constraints = (
            models.UniqueConstraint(
                name="document_organization_pair", fields=("document", "organization")
            ),
        )


class DocumentSite(models.Model):
    id = models.BigAutoField(primary_key=True)
    document = models.ForeignKey("Document", on_delete=models.PROTECT)
    site = models.ForeignKey("Site", on_delete=models.PROTECT)

    class Meta:
        db_table = "document_site"
        constraints = (
            models.UniqueConstraint(
                name="document_site_pair", fields=("document", "site")
            ),
        )


class WorkIdentifier(models.Model):
    id = models.BigAutoField(primary_key=True)
    work = models.ForeignKey("Work", on_delete=models.PROTECT)
    raw_value = models.TextField()
    kind = models.TextField(null=True)

    class Meta:
        db_table = "work_identifier"
        constraints = (
            models.CheckConstraint(
                name="work_identifier_raw",
                condition=Q(raw_value__regex=r"[^[:space:]]"),
            ),
            models.CheckConstraint(
                name="work_identifier_kind",
                condition=Q(
                    kind__in=(
                        "waybill",
                        "memo",
                        "vin",
                        "plate",
                        "garage",
                        "inventory",
                        "serial",
                    )
                ),
            ),
        )
        indexes = (HashIndex(fields=["raw_value"], name="work_identifier_raw_hash"),)


class DocumentIdentifier(models.Model):
    id = models.BigAutoField(primary_key=True)
    document = models.ForeignKey("Document", on_delete=models.PROTECT)
    raw_value = models.TextField()
    kind = models.TextField(null=True)

    class Meta:
        db_table = "document_identifier"
        constraints = (
            models.CheckConstraint(
                name="document_identifier_raw",
                condition=Q(raw_value__regex=r"[^[:space:]]"),
            ),
            models.CheckConstraint(
                name="document_identifier_kind",
                condition=Q(
                    kind__in=(
                        "waybill",
                        "memo",
                        "vin",
                        "plate",
                        "garage",
                        "inventory",
                        "serial",
                    )
                ),
            ),
        )
        indexes = (
            HashIndex(fields=["raw_value"], name="document_identifier_raw_hash"),
        )


class WorkDocument(models.Model):
    id = models.BigAutoField(primary_key=True)
    work = models.ForeignKey("Work", on_delete=models.PROTECT)
    document = models.ForeignKey("Document", on_delete=models.PROTECT)
    purpose = models.TextField()

    class Meta:
        db_table = "work_document"
        constraints = (
            models.CheckConstraint(
                name="work_document_purpose",
                condition=Q(purpose__in=("basis", "material", "result")),
            ),
            models.UniqueConstraint(
                name="work_document_pair_purpose",
                fields=("work", "document", "purpose"),
            ),
        )


class HistoryFact(models.Model):
    id = models.BigAutoField(primary_key=True)
    kind = models.TextField()
    work = models.ForeignKey(
        "Work", on_delete=models.PROTECT, null=True, related_name="+"
    )
    document = models.ForeignKey(
        "Document", on_delete=models.PROTECT, null=True, related_name="+"
    )
    request = models.ForeignKey(
        "Request", on_delete=models.PROTECT, null=True, related_name="+"
    )
    reminder = models.ForeignKey(
        "Reminder", on_delete=models.PROTECT, null=True, related_name="+"
    )
    direction = models.ForeignKey(
        "Direction", on_delete=models.PROTECT, null=True, related_name="+"
    )
    operation_kind = models.ForeignKey(
        "OperationKind", on_delete=models.PROTECT, null=True, related_name="+"
    )
    document_kind = models.ForeignKey(
        "DocumentKind", on_delete=models.PROTECT, null=True, related_name="+"
    )
    organization = models.ForeignKey(
        "Organization", on_delete=models.PROTECT, null=True, related_name="+"
    )
    site = models.ForeignKey(
        "Site", on_delete=models.PROTECT, null=True, related_name="+"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    actor_label = models.TextField()
    recorded_at = models.DateTimeField()
    payload = models.JSONField()

    class Meta:
        db_table = "history_fact"
        constraints = (
            models.CheckConstraint(
                name="history_fact_one_subject",
                condition=Exact(
                    models.Func(
                        F("work"),
                        F("document"),
                        F("request"),
                        F("reminder"),
                        F("direction"),
                        F("operation_kind"),
                        F("document_kind"),
                        F("organization"),
                        F("site"),
                        function="num_nonnulls",
                        output_field=models.IntegerField(),
                    ),
                    Value(1),
                ),
            ),
            models.CheckConstraint(
                name="history_fact_kind_subject",
                condition=(
                    Q(
                        kind__in=(
                            "FACT-01",
                            "FACT-02",
                            "FACT-03",
                            "FACT-04",
                            "FACT-05",
                            "FACT-06",
                            "FACT-07",
                            "FACT-10",
                            "FACT-11",
                            "FACT-24",
                        )
                    )
                    & Q(work__isnull=False)
                )
                | (
                    Q(kind__in=("FACT-08", "FACT-09", "FACT-12"))
                    & Q(document__isnull=False)
                )
                | (
                    Q(
                        kind__in=(
                            "FACT-13",
                            "FACT-14",
                            "FACT-15",
                            "FACT-16",
                            "FACT-17",
                            "FACT-18",
                        )
                    )
                    & Q(request__isnull=False)
                )
                | (
                    Q(kind__in=("FACT-19", "FACT-20", "FACT-21", "FACT-22"))
                    & Q(reminder__isnull=False)
                )
                | (
                    Q(kind="FACT-23")
                    & Exact(
                        models.Func(
                            F("direction"),
                            F("operation_kind"),
                            F("document_kind"),
                            F("organization"),
                            F("site"),
                            function="num_nonnulls",
                            output_field=models.IntegerField(),
                        ),
                        Value(1),
                    )
                ),
            ),
            models.CheckConstraint(
                name="history_fact_actor_label",
                condition=Q(actor_label__regex=r"[^[:space:]]"),
            ),
            models.CheckConstraint(
                name="history_fact_payload",
                condition=Exact(
                    models.Func(
                        F("payload"),
                        function="jsonb_typeof",
                        output_field=models.TextField(),
                    ),
                    Value("object"),
                ),
            ),
            models.UniqueConstraint(
                name="history_fact_initial_work",
                fields=("work",),
                condition=Q(kind="FACT-01"),
            ),
            models.UniqueConstraint(
                name="history_fact_initial_document",
                fields=("document",),
                condition=Q(kind="FACT-08"),
            ),
            models.UniqueConstraint(
                name="history_fact_initial_request",
                fields=("request",),
                condition=Q(kind="FACT-13"),
            ),
            models.UniqueConstraint(
                name="history_fact_initial_reminder",
                fields=("reminder",),
                condition=Q(kind="FACT-19"),
            ),
        )


class HistoryDocument(models.Model):
    id = models.BigAutoField(primary_key=True)
    fact = models.ForeignKey("HistoryFact", on_delete=models.PROTECT)
    document = models.ForeignKey("Document", on_delete=models.PROTECT)
    slot = models.TextField()
    snapshot = models.JSONField()

    class Meta:
        db_table = "history_document"
        constraints = (
            models.CheckConstraint(
                name="history_document_slot",
                condition=Q(
                    slot__in=(
                        "completion_original",
                        "comment_original",
                        "assignment_basis",
                        "assignment_material",
                        "assignment_result",
                        "contact_original",
                        "previous_edition",
                    )
                ),
            ),
            models.CheckConstraint(
                name="history_document_snapshot",
                condition=Exact(
                    models.Func(
                        F("snapshot"),
                        function="jsonb_typeof",
                        output_field=models.TextField(),
                    ),
                    Value("object"),
                ),
            ),
            models.UniqueConstraint(
                name="history_document_triple", fields=("fact", "document", "slot")
            ),
            models.UniqueConstraint(
                name="history_document_assignment",
                fields=("fact",),
                condition=Q(
                    slot__in=(
                        "assignment_basis",
                        "assignment_material",
                        "assignment_result",
                    )
                ),
            ),
            models.UniqueConstraint(
                name="history_document_previous",
                fields=("fact",),
                condition=Q(slot="previous_edition"),
            ),
        )


class HistoryReference(models.Model):
    id = models.BigAutoField(primary_key=True)
    fact = models.ForeignKey("HistoryFact", on_delete=models.PROTECT, related_name="+")
    target_fact = models.ForeignKey(
        "HistoryFact", on_delete=models.PROTECT, related_name="+"
    )
    role = models.TextField()

    class Meta:
        db_table = "history_reference"
        constraints = (
            models.CheckConstraint(
                name="history_reference_role",
                condition=Q(
                    role__in=(
                        "previous_closure",
                        "initial_assignment",
                        "corrected_assignment",
                        "replacement_assignment",
                        "parent_cancellation",
                        "corrected_sufficiency",
                        "causal_closure",
                        "corrected_assertion",
                    )
                ),
            ),
            models.CheckConstraint(
                name="history_reference_not_self", condition=~Q(fact=F("target_fact"))
            ),
            models.UniqueConstraint(
                name="history_reference_triple", fields=("fact", "target_fact", "role")
            ),
            models.UniqueConstraint(
                name="history_reference_one",
                fields=("fact", "role"),
                condition=~Q(role="replacement_assignment"),
            ),
            models.UniqueConstraint(
                name="history_reference_correct",
                fields=("target_fact",),
                condition=Q(role="corrected_assignment"),
            ),
        )


class CommandAttempt(models.Model):
    token = models.UUIDField(primary_key=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    operation = models.TextField()
    intent_digest = models.TextField()
    scope = models.JSONField()
    status = models.TextField()
    result = models.JSONField(null=True)
    created_at = models.DateTimeField()
    work = models.ForeignKey(
        "Work", on_delete=models.PROTECT, null=True, related_name="+"
    )
    relative_path = models.TextField(null=True)
    size_bytes = models.BigIntegerField(null=True)
    sha256 = models.TextField(null=True)
    stage_key = models.TextField(null=True)
    stage_identity = models.JSONField(null=True)

    class Meta:
        db_table = "command_attempt"
        constraints = (
            models.UniqueConstraint(
                fields=("relative_path",), name="command_attempt_relative_path_unique"
            ),
            models.UniqueConstraint(
                fields=("stage_key",), name="command_attempt_stage_key_unique"
            ),
            models.CheckConstraint(
                name="command_attempt_operation",
                condition=Q(operation__regex="^OP-(0[1-9]|1[0-9]|2[0-5])$"),
            ),
            models.CheckConstraint(
                name="command_attempt_intent",
                condition=Q(intent_digest__regex=HEX_PATTERN),
            ),
            models.CheckConstraint(
                name="command_attempt_scope",
                condition=Exact(
                    models.Func(
                        F("scope"),
                        function="jsonb_typeof",
                        output_field=models.TextField(),
                    ),
                    Value("object"),
                ),
            ),
            models.CheckConstraint(
                name="command_attempt_status",
                condition=Q(status__in=("pending", "confirmed", "abandoned")),
            ),
            models.CheckConstraint(
                name="command_attempt_result",
                condition=(
                    Q(status="confirmed")
                    & Q(result__isnull=False)
                    & Exact(
                        models.Func(
                            F("result"),
                            function="jsonb_typeof",
                            output_field=models.TextField(),
                        ),
                        Value("object"),
                    )
                )
                | (~Q(status="confirmed") & Q(result__isnull=True)),
            ),
            models.CheckConstraint(
                name="command_attempt_path",
                condition=Q(relative_path__regex=PATH_PATTERN)
                & LessThanOrEqual(
                    models.Func(
                        F("relative_path"),
                        function="octet_length",
                        output_field=models.IntegerField(),
                    ),
                    Value(240),
                )
                & Exact(
                    models.Func(
                        models.Func(
                            F("relative_path"),
                            Value("^.*/"),
                            Value(""),
                            function="regexp_replace",
                        ),
                        Value("."),
                        Value(1),
                        function="split_part",
                        output_field=models.TextField(),
                    ),
                    Replace(
                        Cast(F("token"), models.TextField()), Value("-"), Value("")
                    ),
                ),
            ),
            models.CheckConstraint(
                name="command_attempt_size", condition=Q(size_bytes__gte=0)
            ),
            models.CheckConstraint(
                name="command_attempt_sha256", condition=Q(sha256__regex=HEX_PATTERN)
            ),
            models.CheckConstraint(
                name="command_attempt_stage_key",
                condition=Q(stage_key__regex="^[a-z0-9-]{1,64}$"),
            ),
            models.CheckConstraint(
                name="command_attempt_stage_identity",
                condition=Exact(
                    models.Func(
                        F("stage_identity"),
                        function="jsonb_typeof",
                        output_field=models.TextField(),
                    ),
                    Value("object"),
                ),
            ),
            models.CheckConstraint(
                name="command_attempt_stage_pair",
                condition=(Q(stage_key__isnull=True) & Q(stage_identity__isnull=True))
                | (Q(stage_key__isnull=False) & Q(stage_identity__isnull=False)),
            ),
            models.CheckConstraint(
                name="command_attempt_file_scope",
                condition=(
                    Q(operation__in=("OP-09", "OP-13"))
                    & Q(work__isnull=False)
                    & Q(relative_path__isnull=False)
                    & Q(size_bytes__isnull=False)
                    & Q(sha256__isnull=False)
                )
                | (
                    ~Q(operation__in=("OP-09", "OP-13"))
                    & Q(work__isnull=True)
                    & Q(relative_path__isnull=True)
                    & Q(size_bytes__isnull=True)
                    & Q(sha256__isnull=True)
                    & Q(stage_key__isnull=True)
                    & Q(stage_identity__isnull=True)
                ),
            ),
            models.CheckConstraint(
                name="command_attempt_file_bound",
                condition=(~Q(operation__in=("OP-09", "OP-13")))
                | (~Q(status="confirmed"))
                | (Q(stage_key__isnull=False)),
            ),
        )
