import unicodedata
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from directories.models import Direction
from portal.forms import BootstrapFields

from .models import CancellationKind, Work, WorkStatus

User = get_user_model()


def normalized_identifier(value):
    return unicodedata.normalize("NFC", value.casefold())


class WorkForm(BootstrapFields, forms.ModelForm):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    identifiers = forms.CharField(
        label="Поисковые идентификаторы",
        required=False,
        max_length=250000,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Один номер на строку"}),
    )

    class Meta:
        model = Work
        fields = (
            "direction", "operation", "organizations", "sites", "period_start", "period_end",
            "subject", "description", "assignee", "priority", "due_on",
        )

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        instance = self.instance
        for name in ("direction", "operation", "organizations", "sites"):
            field = self.fields[name]
            existing = []
            if instance.pk:
                if name in ("organizations", "sites"):
                    existing = list(getattr(instance, name).values_list("pk", flat=True))
                else:
                    existing = [getattr(instance, f"{name}_id")]
            field.queryset = field.queryset.filter(Q(is_active=True) | Q(pk__in=existing))
        self.fields["assignee"].queryset = User.objects.filter(
            Q(is_active=True) | Q(pk=instance.assignee_id)
        ).order_by("username")
        for name in ("period_start", "period_end", "due_on"):
            self.fields[name].widget = forms.DateInput(
                format="%Y-%m-%d", attrs={"type": "date", "class": "form-control"}
            )
        self.fields["description"].widget.attrs["rows"] = 3
        for name in ("organizations", "sites"):
            self.fields[name].widget.attrs["size"] = 4
        if instance.pk:
            self.initial["identifiers"] = "\n".join(
                instance.identifiers.order_by("pk").values_list("value", flat=True)
            )
        else:
            self.initial["assignee"] = actor.pk

    def clean_identifiers(self):
        values = list(dict.fromkeys(
            unicodedata.normalize("NFC", line.strip())
            for line in self.cleaned_data["identifiers"].splitlines() if line.strip()
        ))
        if len(values) > 2000 or any(
            len(value) > 255 or len(normalized_identifier(value)) > 512 for value in values
        ):
            raise forms.ValidationError("До 2000 идентификаторов, не более 255 символов каждый.")
        return values

    def clean(self):
        data = super().clean()
        start, end = data.get("period_start"), data.get("period_end")
        if (start is None) != (end is None) or (start and end and start > end):
            self.add_error("period_end", "Укажите обе границы периода в правильном порядке.")
        if data.get("operation") and data["operation"].code == "other" and not data.get("subject"):
            self.add_error("subject", "Уточните предмет работы.")
        return data

    def payload(self):
        data = self.cleaned_data
        values = {
            name: data[name]
            for name in ("subject", "description", "period_start", "period_end", "identifiers")
        }
        for name in ("direction", "operation", "assignee"):
            if name in data:
                values[f"{name}_id"] = data[name].pk if data[name] else None
            else:
                values[f"{name}_id"] = getattr(self.instance, f"{name}_id")
        for name in ("organizations", "sites"):
            values[name] = sorted(item.pk for item in data[name])
        for name in ("priority", "due_on"):
            values[name] = data.get(name, getattr(self.instance, name))
        return values


class RegistrationForm(WorkForm):
    already_completed = forms.BooleanField(label="Работа уже выполнена", required=False)
    result = forms.CharField(label="Результат", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    completed_on = forms.DateField(
        label="Дата выполнения", required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        data = super().clean()
        if data.get("already_completed"):
            if not data.get("result"):
                self.add_error("result", "Зафиксируйте фактический результат.")
            if not data.get("completed_on"):
                data["completed_on"] = timezone.localdate()
            elif data["completed_on"] > timezone.localdate():
                self.add_error("completed_on", "Дата выполнения не может быть будущей.")
        elif data.get("result") or data.get("completed_on"):
            self.add_error("already_completed", "Подтвердите, что работа уже выполнена.")
        return data


class EditForm(WorkForm):
    revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["revision"] = self.instance.revision
        if self.instance.status != WorkStatus.OPEN:
            for name in ("assignee", "priority", "due_on"):
                self.fields.pop(name)


class ActionForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def __init__(self, *args, work, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["revision"] = work.revision


class CompleteForm(ActionForm):
    text = forms.CharField(label="Результат", widget=forms.Textarea(attrs={"rows": 4}))
    completed_on = forms.DateField(
        label="Дата выполнения", initial=timezone.localdate,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean_completed_on(self):
        value = self.cleaned_data["completed_on"]
        if value > timezone.localdate():
            raise forms.ValidationError("Дата выполнения не может быть будущей.")
        return value


class CancelForm(ActionForm):
    cancellation_kind = forms.ChoiceField(label="Причина", choices=CancellationKind.choices)
    text = forms.CharField(label="Пояснение", widget=forms.Textarea(attrs={"rows": 3}))


class ReopenForm(ActionForm):
    text = forms.CharField(label="Причина возобновления", widget=forms.Textarea(attrs={"rows": 3}))


class CommentForm(ActionForm):
    text = forms.CharField(label="Комментарий", widget=forms.Textarea(attrs={"rows": 2}))


class WorkFilterForm(BootstrapFields, forms.Form):
    status = forms.ChoiceField(
        label="Состояние", required=False,
        choices=[("all", "Все состояния"), *WorkStatus.choices],
    )
    scope = forms.ChoiceField(
        label="Ответственность", required=False,
        choices=[("all", "Департамент"), ("mine", "Моя работа"), ("unassigned", "Без ответственного")],
    )
    direction = forms.ModelChoiceField(
        label="Направление", queryset=Direction.objects.all(),
        required=False, empty_label="Все направления",
    )
