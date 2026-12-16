from django.conf import settings
from django.db import migrations, models
from django.db.models import F, Q
from django.utils import timezone


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("directories", "0002_seed_classifiers"),
    ]
    operations = [
        migrations.CreateModel(
            name="Work",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("direction", models.ForeignKey("directories.direction", on_delete=models.PROTECT, verbose_name="Направление", related_name="%(app_label)s_%(class)s_records")),
                ("organizations", models.ManyToManyField("directories.organization", blank=True, verbose_name="Организации", related_name="%(app_label)s_%(class)s_records")),
                ("sites", models.ManyToManyField("directories.site", blank=True, verbose_name="Участки", related_name="%(app_label)s_%(class)s_records")),
                ("period_start", models.DateField("Начало периода", null=True, blank=True)),
                ("period_end", models.DateField("Конец периода", null=True, blank=True)),
                ("operation", models.ForeignKey("directories.operation", on_delete=models.PROTECT, verbose_name="Операция")),
                ("subject", models.CharField("Уточнение предмета", max_length=255, blank=True, default="")),
                ("description", models.TextField("Содержание и основание", blank=True, default="")),
                ("created_by", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_works")),
                ("created_at", models.DateTimeField(default=timezone.now)),
                ("assignee", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="assigned_works", null=True, blank=True, verbose_name="Ответственный")),
                ("priority", models.PositiveSmallIntegerField("Приоритет", choices=[[1,"Обычный"],[2,"Высокий"],[3,"Критический"]], default=1)),
                ("status", models.CharField(max_length=16, choices=[["open","Открыта"],["completed","Завершена"],["cancelled","Отменена"]], default="open")),
                ("due_on", models.DateField("Срок исполнения", null=True, blank=True)),
                ("completed_on", models.DateField(null=True, blank=True)),
                ("closed_at", models.DateTimeField(null=True, blank=True)),
                ("closed_by", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="closed_works", null=True, blank=True)),
                ("cancellation_kind", models.CharField(max_length=16, choices=[["unnecessary","Необходимость отпала"],["erroneous","Ошибочная регистрация"]], blank=True, default="")),
                ("revision", models.PositiveIntegerField(default=1)),
            ],
            options={
                "abstract": False,
                "default_permissions": (),
                "permissions": (("manage_work", "Управление работами департамента"),),
                "constraints": [
                    models.CheckConstraint(condition=(Q(period_start__isnull=True, period_end__isnull=True) | Q(period_start__isnull=False, period_end__isnull=False, period_start__lte=F("period_end"))), name="work_work_period_ck"),
                    models.CheckConstraint(condition=Q(priority__in=[1, 2, 3]), name="work_priority_ck"),
                    models.CheckConstraint(condition=Q(revision__gte=1), name="work_revision_ck"),
                    models.CheckConstraint(condition=(Q(status="open", completed_on__isnull=True, closed_at__isnull=True, closed_by__isnull=True, cancellation_kind="") | Q(status="completed", completed_on__isnull=False, closed_at__isnull=False, closed_by__isnull=False, cancellation_kind="") | Q(status="cancelled", completed_on__isnull=True, closed_at__isnull=False, closed_by__isnull=False, cancellation_kind__in=["unnecessary", "erroneous"])), name="work_closure_ck"),
                ],
                "indexes": [
                    models.Index(fields=["status", "due_on"], name="work_status_due_idx"),
                    models.Index(fields=["assignee", "status"], name="work_assignee_status_idx"),
                    models.Index(fields=["-created_at", "-id"], name="work_created_order_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="WorkIdentifier",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("work", models.ForeignKey("work.work", on_delete=models.PROTECT, related_name="identifiers")),
                ("value", models.CharField(max_length=255)),
                ("normalized", models.CharField(max_length=512, db_index=True)),
            ],
            options={"default_permissions": (), "constraints": [
                models.UniqueConstraint(fields=["work", "value"], name="work_identifier_value_uq"),
                models.CheckConstraint(condition=Q(value__regex=r"\S", normalized__regex=r"\S"), name="work_identifier_text_ck"),
            ]},
        ),
        migrations.CreateModel(
            name="WorkEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("work", models.ForeignKey("work.work", on_delete=models.PROTECT, related_name="events")),
                ("kind", models.CharField(max_length=32, choices=[["registered","Работа зарегистрирована"],["edited","Реквизиты изменены"],["assigned","Ответственный изменён"],["completed","Работа завершена"],["cancelled","Работа отменена"],["reopened","Работа возобновлена"],["comment","Комментарий"]])),
                ("actor", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="work_events")),
                ("recorded_at", models.DateTimeField(default=timezone.now)),
                ("occurred_on", models.DateField(null=True, blank=True)),
                ("text", models.TextField(blank=True, default="")),
                ("details", models.JSONField(default=dict)),
                ("command_key", models.UUIDField(null=True, blank=True, unique=True)),
            ],
            options={"default_permissions": (), "constraints": [
                models.CheckConstraint(condition=Q(kind__in=["registered", "edited", "assigned", "completed", "cancelled", "reopened", "comment"]), name="work_event_kind_ck"),
                models.CheckConstraint(condition=(Q(kind="completed", occurred_on__isnull=False) | (~Q(kind="completed") & Q(occurred_on__isnull=True))), name="work_event_date_ck"),
                models.CheckConstraint(condition=(~Q(kind__in=["completed", "cancelled", "reopened", "comment"]) | Q(text__regex=r"\S")), name="work_event_text_ck"),
                models.UniqueConstraint(fields=["work"], condition=Q(kind="registered"), name="work_registered_once_uq"),
            ], "indexes": [
                models.Index(fields=["work", "recorded_at", "id"], name="work_event_order_idx"),
            ]},
        ),
    ]
