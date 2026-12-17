from datetime import date

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm

from common.context import ContextFilterForm
from common.identifiers import IdentifierField
from directories.models import Direction, DocumentType, Operation
from work.models import RequestStatus, WorkStatus

GROUPS = {
    "attention": "Требует внимания",
    "today": "Сегодня",
    "upcoming": "Предстоит",
    "undated": "Без срока",
}
RECORD_TYPES = {"work": "Работа", "request": "Запрос", "reminder": "Напоминание"}
SEARCH_TABS = {"": "Всё", "work": "Работы", "document": "Документы", "request": "Запросы"}


class BootstrapFields:
    """Use native Django form fields with Bootstrap presentation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if widget.is_hidden:
                continue
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs["class"] = "form-check-input"
            elif isinstance(widget, forms.Select):
                widget.attrs["class"] = "form-select"
            else:
                widget.attrs["class"] = "form-control"


class LoginForm(BootstrapFields, AuthenticationForm):
    pass


class AccountPasswordForm(BootstrapFields, PasswordChangeForm):
    pass


class WorkspaceFilterForm(BootstrapFields, forms.Form):
    scope = forms.ChoiceField(
        choices=[("mine", "Моя работа"), ("department", "Департамент")], widget=forms.HiddenInput
    )
    group = forms.ChoiceField(choices=GROUPS.items(), required=False, widget=forms.HiddenInput)
    kind = forms.ChoiceField(
        label="Тип записи", choices=[("", "Все типы"), *RECORD_TYPES.items()], required=False
    )
    direction = forms.ModelChoiceField(
        label="Направление",
        queryset=Direction.objects.all(),
        empty_label="Все направления",
        required=False,
    )
    unassigned = forms.BooleanField(label="Без ответственного", required=False)


class SearchForm(BootstrapFields, ContextFilterForm):
    q = forms.CharField(
        label="Поисковая строка",
        max_length=255,
        required=False,
        widget=forms.SearchInput(attrs={"placeholder": "Номер, реквизит или фрагмент текста"}),
    )
    identifiers = IdentifierField(max_length=514000)
    tab = forms.ChoiceField(choices=SEARCH_TABS.items(), required=False, widget=forms.HiddenInput)
    operation = forms.ModelChoiceField(
        label="Операция работы", queryset=Operation.objects.all(), required=False
    )
    work_status = forms.ChoiceField(
        label="Состояние работы", choices=[("", "Все"), *WorkStatus.choices], required=False
    )
    assignee = forms.ModelChoiceField(
        label="Ответственный",
        queryset=get_user_model().objects.order_by("username"),
        required=False,
    )
    document_type = forms.ModelChoiceField(
        label="Вид документа", queryset=DocumentType.objects.all(), required=False
    )
    number = forms.CharField(label="Номер документа", max_length=120, required=False)
    request_status = forms.ChoiceField(
        label="Состояние запроса", choices=[("", "Все"), *RequestStatus.choices], required=False
    )
    recipient = forms.CharField(label="Адресат запроса", max_length=255, required=False)


class ControlFilterForm(BootstrapFields, ContextFilterForm):
    period_from = None
    period_to = None
    assignee = forms.ChoiceField(label="Ответственный", required=False)
    start = forms.DateField(
        label="С даты",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    end = forms.DateField(
        label="По дату включительно",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field, label in (
            ("direction", "Все направления"),
            ("organization", "Все организации"),
            ("site", "Все участки"),
        ):
            self.fields[field].empty_label = label
        people = get_user_model().objects.values_list(
            "pk", "first_name", "last_name", "username", "is_active"
        )
        self.assignees = {0: ("Не назначен", True)}
        for pk, first, last, username, active in people:
            self.assignees[pk] = (f"{first} {last}".strip() or username, active)
        self.assignees = dict(
            sorted(
                self.assignees.items(), key=lambda row: (row[0] == 0, row[1][0].casefold(), row[0])
            )
        )
        self.fields["assignee"].choices = [
            ("", "Все сотрудники"),
            *(
                (pk, name if active else f"{name} · неактивен")
                for pk, (name, active) in self.assignees.items()
            ),
        ]

    def clean(self):
        data = super().clean()
        start, end = data.get("start"), data.get("end")
        if start is not None and end is not None and start > end:
            self.add_error("end", "Конец периода должен быть не раньше начала.")
        if start == date.min:
            self.add_error("start", "Выберите более позднюю дату начала.")
        if end == date.max:
            self.add_error("end", "Выберите более раннюю дату окончания.")
        return data


class ControlDetailForm(ControlFilterForm):
    by_direction = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    by_assignee = forms.IntegerField(required=False, min_value=0, max_value=2**63 - 1)
