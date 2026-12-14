from typing import ClassVar
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model

from directories.models import Direction, Organization

from .models import Task, TaskEvent, TaskStatus


class TaskRegistrationForm(forms.ModelForm):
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

    wait_reason = forms.CharField(
        label="Причина ожидания", required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "list": "wait-reasons"}),
    )
    wait_until = forms.DateTimeField(label="Следующий контроль", required=False,
                                    widget=forms.DateTimeInput(attrs={"class": "form-control", "type": "datetime-local"}, format="%Y-%m-%dT%H:%M"))

    class Meta:
        model = Task
        fields = (
            "title",
            "description",
            "direction",
            "organizations",
            "period_start",
            "period_end",
            "due_at",
            "priority",
        )
        widgets: ClassVar[dict[str, forms.Widget]] = {
            "title": forms.TextInput(attrs={"class": "form-control"}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
            "direction": forms.Select(attrs={"class": "form-select"}),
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
        self.fields["direction"].queryset = Direction.objects.filter(is_active=True)
        self.fields["organizations"].queryset = Organization.objects.filter(is_active=True)

    def clean(self):
        data = super().clean()
        start, end = data.get("period_start"), data.get("period_end")
        if start and end and end < start:
            self.add_error("period_end", "Конец периода должен быть не раньше начала.")
        elif "period_start" in data and "period_end" in data:
            data["period_start"], data["period_end"] = start or end, end or start
        if data.get("status") == TaskStatus.COMPLETED and not data.get("result"):
            self.add_error("result", "Укажите фактический результат работы.")
        elif data.get("status") != TaskStatus.COMPLETED and data.get("result"):
            self.add_error("result", "Для сохранения результата выберите регистрацию выполненной работы.")
        if data.get("status") == TaskStatus.WAITING:
            if not data.get("wait_reason"):
                self.add_error("wait_reason", "Укажите причину ожидания.")
            if not data.get("wait_until"):
                self.add_error("wait_until", "Укажите момент следующего контроля.")
        elif data.get("wait_reason") or data.get("wait_until"):
            self.add_error("wait_reason", "Для сохранения ожидания выберите регистрацию исходящего запроса.")
        return data


class TaskFilterForm(forms.Form):
    q = forms.CharField(
        label="Поиск по названию",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "type": "search"}),
    )
    scope = forms.ChoiceField(
        label="Выборка",
        required=False,
        choices=[("", "Все задачи"), ("mine", "Мои задачи"), ("unassigned", "Без ответственного"), ("attention", "Требует внимания (мои)"), ("deleted", "Удалённые")],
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


class TaskCommandForm(forms.Form):
    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def __init__(self, *, kind, assignees=None, **kwargs):
        super().__init__(**kwargs)
        if kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.RESUMED}:
            label = {
                TaskEvent.Kind.COMPLETED: "Фактический результат",
                TaskEvent.Kind.WAITING: "Причина ожидания / продления",
                TaskEvent.Kind.CLAIMED: "Причина принятия ответственности",
                TaskEvent.Kind.ASSIGNED: "Причина передачи / поручение",
                TaskEvent.Kind.CANCELLED: "Причина отмены",
                TaskEvent.Kind.REOPENED: "Причина возобновления",
                TaskEvent.Kind.DELETED: "Причина удаления",
                TaskEvent.Kind.RESTORED: "Причина восстановления",
            }.get(kind, "Комментарий")
            self.fields["text"] = forms.CharField(
                label=label, widget=forms.Textarea(attrs={"class": "form-control", "rows": 3})
            )

        if kind == TaskEvent.Kind.WAITING:
            self.fields["text"].widget = forms.TextInput(attrs={"class": "form-control", "list": "wait-reasons"})
            self.fields["wait_until"] = forms.DateTimeField(
                label="Следующий контроль", widget=forms.DateTimeInput(
                    attrs={"class": "form-control", "type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
                )
            )

        if kind == TaskEvent.Kind.ASSIGNED:
            self.fields["assignee"] = forms.ModelChoiceField(
                label="Новый ответственный",
                queryset=assignees if assignees is not None else get_user_model().objects.all(),
                widget=forms.Select(attrs={"class": "form-select"}),
            )
