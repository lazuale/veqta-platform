from django import forms
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm

from directories.models import Direction

GROUPS = {
    "attention": "Требует внимания", "today": "Сегодня", "upcoming": "Предстоит", "undated": "Без срока",
}
RECORD_TYPES = {"work": "Работа", "request": "Запрос", "reminder": "Напоминание"}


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
    scope = forms.ChoiceField(choices=[("mine", "Моя работа"), ("department", "Департамент")], widget=forms.HiddenInput)
    group = forms.ChoiceField(choices=GROUPS.items(), required=False, widget=forms.HiddenInput)
    kind = forms.ChoiceField(label="Тип записи", choices=[("", "Все типы"), *RECORD_TYPES.items()], required=False)
    direction = forms.ModelChoiceField(label="Направление", queryset=Direction.objects.all(),
                                      empty_label="Все направления", required=False)
    unassigned = forms.BooleanField(label="Без ответственного", required=False)
