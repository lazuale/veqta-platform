from datetime import date
from typing import ClassVar
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q

from directories.models import Department, Direction, Organization

from .models import Task, TaskEvent, TaskPriority, TaskStatus
from .services import EDIT_FIELDS


class DocumentNumbersInput(forms.TextInput):
    def value_from_datadict(self, data, files, name):
        values = data.getlist(name) if hasattr(data, "getlist") else data.get(name)
        return ", ".join(map(str, values)) if isinstance(values, (list, tuple)) else values


class ResultDocumentIDs(forms.Field):
    """Разбирает ID. Доступность оригинала проверяет предметная команда."""

    def to_python(self, value):
        if isinstance(value, str):
            value = value.strip()
        if not value:
            return []
        numbers = value.split(",") if isinstance(value, str) else value
        number = forms.IntegerField(min_value=1, max_value=2**63 - 1)
        return [number.clean(item) for item in numbers]


class TaskFieldsForm(forms.ModelForm):
    class Meta:
        model = Task
        fields = EDIT_FIELDS
        widgets: ClassVar[dict[str, forms.Widget]] = {
            "title": forms.TextInput(attrs={"class": "form-control"}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
            "direction": forms.Select(attrs={"class": "form-select"}),
            "additional_direction": forms.Select(attrs={"class": "form-select"}),
            "organizations": forms.SelectMultiple(attrs={"class": "form-select", "size": 4}),
            "period_start": forms.DateInput(
                attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"
            ),
            "period_end": forms.DateInput(
                attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"
            ),
            "due_at": forms.DateTimeInput(
                attrs={"class": "form-control", "type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            ),
            "priority": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        active = {} if self.is_bound else {"is_active": True}
        self.fields["direction"].queryset = Direction.objects.filter(**active)
        self.fields["additional_direction"].queryset = Direction.objects.filter(**active)
        self.fields["organizations"].queryset = Organization.objects.filter(**active)

    def clean(self):
        data = super().clean()
        if data.get("additional_direction") is not None and data["additional_direction"] == data.get("direction"):
            self.add_error("additional_direction", "Дополнительное направление должно отличаться от основного.")
        start, end = data.get("period_start"), data.get("period_end")
        if start and end and end < start:
            self.add_error("period_end", "Конец периода должен быть не раньше начала.")
        elif "period_start" in data and "period_end" in data:
            data["period_start"], data["period_end"] = start or end, end or start
        return data


class TaskRegistrationForm(TaskFieldsForm):
    registration_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    status = forms.ChoiceField(
        choices=[(status.value, status.label) for status in TaskStatus if status != TaskStatus.CANCELLED],
        widget=forms.HiddenInput,
    )
    result = forms.CharField(
        label="Фактический результат",
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
    result_document_ids = ResultDocumentIDs(
        label="Номера документов результата", required=False,
        help_text="Укажите через запятую номера с карточек документов в архиве.",
        widget=DocumentNumbersInput(attrs={"class": "form-control"}),
    )

    wait_reason = forms.CharField(
        label="Причина ожидания", required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "list": "wait-reasons"}),
    )
    wait_until = forms.DateTimeField(label="Следующий контроль", required=False,
                                    widget=forms.DateTimeInput(attrs={"class": "form-control", "type": "datetime-local"}, format="%Y-%m-%dT%H:%M"))

    def __init__(self, *args, basis_revision=None, **kwargs):
        super().__init__(*args, **kwargs)
        if basis_revision is not None:
            self.fields["basis_revision"] = forms.IntegerField(
                min_value=0, initial=basis_revision, widget=forms.HiddenInput,
            )

    def clean(self):
        data = super().clean()
        has_result = data.get("result") or data.get("result_document_ids")
        if data.get("status") == TaskStatus.COMPLETED and not has_result and "result_document_ids" in data:
            self.add_error("result", "Укажите фактический результат текстом или номерами документов.")
        elif data.get("status") != TaskStatus.COMPLETED and has_result:
            self.add_error("result", "Для сохранения результата выберите регистрацию выполненной работы.")
        if data.get("status") == TaskStatus.WAITING:
            if not data.get("wait_reason"):
                self.add_error("wait_reason", "Укажите причину ожидания.")
            if not data.get("wait_until"):
                self.add_error("wait_until", "Укажите момент следующего контроля.")
        elif data.get("wait_reason") or data.get("wait_until"):
            self.add_error("wait_reason", "Для сохранения ожидания выберите регистрацию исходящего запроса.")
        return data


class TaskEditForm(TaskFieldsForm):
    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    text = forms.CharField(label="Комментарий к изменениям", required=False,
                           widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}))

    def __init__(self, *args, priority_only=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["version"] = self.instance.version
        if self.is_bound:
            priority_only = not any(name in self.data for name in self.Meta.fields if name != "priority")
        if priority_only:
            for field in tuple(self.fields):
                if field not in {"priority", "version", "command_key", "text"}:
                    del self.fields[field]
        else:
            if not self.is_bound:
                self.fields["direction"].queryset = Direction.objects.filter(
                    Q(is_active=True) | Q(pk=self.instance.direction_id)
                )
                self.fields["additional_direction"].queryset = Direction.objects.filter(
                    Q(is_active=True) | Q(pk=self.instance.additional_direction_id)
                )
                self.fields["organizations"].queryset = Organization.objects.filter(
                    Q(is_active=True) | Q(pk__in=self.instance.organizations.values("pk"))
                )
            elif "additional_direction" not in self.data:
                del self.fields["additional_direction"]
            self.fields["due_at"].widget = forms.DateTimeInput(
                attrs={"class": "form-control", "type": "datetime-local", "step": "1"},
                format="%Y-%m-%dT%H:%M:%S",
            )

    def show_protected_due(self, due_at):
        self.initial["due_at"] = due_at
        field = self["due_at"]
        field.field.disabled = True
        field.help_text = "Срок руководства или его происхождение не подтверждено."

    def command_data(self):
        return {
            "version": self.cleaned_data["version"],
            "command_key": self.cleaned_data["command_key"],
            "text": self.cleaned_data["text"],
            "changes": {field: self.cleaned_data[field] for field in self.Meta.fields
                        if field in self.cleaned_data and (field != "due_at" or field in self.data)},
        }


def validate_movement_period(form, start_name, end_name):
    start, end = form.cleaned_data.get(start_name), form.cleaned_data.get(end_name)
    if start == date.min:
        form.add_error(start_name, "Дата выходит за допустимые календарные границы.")
    if end == date.max:
        form.add_error(end_name, "Дата выходит за допустимые календарные границы.")
    if bool(start) != bool(end):
        form.add_error(end_name if start else start_name, "Укажите обе границы периода.")
    elif start and end and start > end:
        form.add_error(end_name, "Конец периода должен быть не раньше начала.")


class SummaryPeriodForm(forms.Form):
    date_from = forms.DateField(
        label="Движение с",
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )
    date_to = forms.DateField(
        label="Движение по",
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )

    def clean(self):
        data = super().clean()
        validate_movement_period(self, "date_from", "date_to")
        return data


class TaskFilterForm(forms.Form):
    q = forms.CharField(
        label="Поиск по названию и содержанию",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "type": "search"}),
    )
    scope = forms.ChoiceField(
        label="Выборка",
        required=False,
        choices=[
            ("", "Все задачи"), ("mine", "Мои задачи"), ("mine_open", "Мои открытые"),
            ("flow", "Все открытые"), ("unassigned", "Без ответственного"),
            ("attention", "Требует внимания (мои)"), ("check", "Истекло ожидание (мои)"),
            ("overdue", "Просроченные (мои)"), ("deleted", "Удалённые"),
        ],
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    state = forms.ChoiceField(
        label="Состояние",
        required=False,
        choices=[("", "Все состояния"), *TaskStatus.choices],
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    direction = forms.ModelChoiceField(
        label="Направление",
        queryset=Direction.objects.all(),
        required=False,
        empty_label="Все направления",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    organization = forms.ModelChoiceField(
        label="Организация", queryset=Organization.objects.all(), required=False,
        empty_label="Все организации", widget=forms.Select(attrs={"class": "form-select"}),
    )
    assignee = forms.ModelChoiceField(
        label="Ответственный", queryset=get_user_model().objects.filter(
            pk__in=Task.objects.exclude(assignee__isnull=True).values("assignee_id"),
        ).order_by("username", "pk"), required=False,
        empty_label="Все сотрудники", widget=forms.Select(attrs={"class": "form-select"}),
    )
    priority = forms.TypedChoiceField(
        label="Приоритет", choices=[("", "Все приоритеты"), *TaskPriority.choices],
        coerce=int, empty_value=None, required=False, widget=forms.Select(attrs={"class": "form-select"}),
    )
    date_from = forms.DateField(
        label="Отчётный период с", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )
    date_to = forms.DateField(
        label="Отчётный период по", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )
    overdue = forms.TypedChoiceField(
        label="Просрочка", choices=[("", "Все"), ("1", "Да"), ("0", "Нет")],
        coerce=int, empty_value=None, required=False, widget=forms.Select(attrs={"class": "form-select"}),
    )
    wait_due = forms.TypedChoiceField(
        label="Истекло ожидание", choices=[("", "Все"), ("1", "Да"), ("0", "Нет")],
        coerce=int, empty_value=None, required=False, widget=forms.Select(attrs={"class": "form-select"}),
    )
    unassigned = forms.TypedChoiceField(
        label="Без ответственного", choices=[("", "Все"), ("1", "Да"), ("0", "Нет")],
        coerce=int, empty_value=None, required=False, widget=forms.Select(attrs={"class": "form-select"}),
    )

    registered_from = forms.DateField(
        label="Регистрация с", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )
    registered_to = forms.DateField(
        label="Регистрация по", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )
    completed_from = forms.DateField(
        label="Завершалось с", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )
    completed_to = forms.DateField(
        label="Завершалось по", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )

    def clean(self):
        data = super().clean()
        start, end = data.get("date_from"), data.get("date_to")
        if start and end and start > end:
            self.add_error("date_to", "Конец периода должен быть не раньше начала.")
        for name in ("registered", "completed"):
            validate_movement_period(self, f"{name}_from", f"{name}_to")
        return data


class TaskCommandForm(forms.Form):
    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def __init__(self, *, kind, **kwargs):
        super().__init__(**kwargs)
        self.kind = kind
        if kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.RESUMED}:
            label = {
                TaskEvent.Kind.COMPLETED: "Фактический результат",
                TaskEvent.Kind.PRIMARY_COMPLETED: "Что выполнено по основному направлению и что осталось",
                TaskEvent.Kind.WAITING: "Причина ожидания / продления",
                TaskEvent.Kind.CLAIMED: "Причина принятия ответственности",
                TaskEvent.Kind.ASSIGNED: "Причина передачи / поручение",
                TaskEvent.Kind.CANCELLED: "Причина отмены",
                TaskEvent.Kind.REOPENED: "Причина возобновления",
                TaskEvent.Kind.DELETED: "Причина удаления",
                TaskEvent.Kind.RESTORED: "Причина восстановления",
            }.get(kind, "Комментарий")
            self.fields["text"] = forms.CharField(
                label=label, required=kind != TaskEvent.Kind.COMPLETED,
                widget=forms.Textarea(attrs={"class": "form-control", "rows": 3})
            )

        if kind == TaskEvent.Kind.COMPLETED:
            self.fields["result_document_ids"] = ResultDocumentIDs(
                label="Документы результата (номера)", required=False,
                help_text="Добавляйте оригиналы из списка или указывайте точные номера через запятую. Удалите номер, чтобы исключить документ из результата.",
                widget=DocumentNumbersInput(attrs={"class": "form-control"}),
            )
        if kind == TaskEvent.Kind.WAITING:
            self.fields["text"].widget = forms.TextInput(attrs={"class": "form-control", "list": "wait-reasons"})
            self.fields["wait_until"] = forms.DateTimeField(
                label="Следующий контроль", widget=forms.DateTimeInput(
                    attrs={"class": "form-control", "type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
                )
            )

        if kind == TaskEvent.Kind.PRIMARY_COMPLETED:
            self.fields["continuation_department"] = forms.ModelChoiceField(
                label="Отдел продолжения", queryset=Department.objects.all(),
                widget=forms.Select(attrs={"class": "form-select"}),
            )
        if kind == TaskEvent.Kind.ASSIGNED:
            self.fields["assignee"] = forms.ModelChoiceField(
                label="Новый ответственный",
                queryset=get_user_model().objects.all(),
                widget=forms.Select(attrs={"class": "form-select"}),
            )
    def clean(self):
        data = super().clean()
        if self.kind == TaskEvent.Kind.COMPLETED and "result_document_ids" in data and not (
            data.get("text") or data.get("result_document_ids")
        ):
            self.add_error("text", "Укажите фактический результат текстом или выберите документ.")
        return data
