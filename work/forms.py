from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from common.context import ContextFilterForm, ContextFormFields, usable_choices
from common.forms import BootstrapFields
from common.identifiers import IdentifierField

from . import services
from .models import CancellationKind, Work, WorkStatus
from .original_picker import OriginalPickerForm, ResultOriginalField

User = get_user_model()


class WorkForm(ContextFormFields, BootstrapFields, forms.ModelForm):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    identifiers = IdentifierField()

    class Meta:
        model = Work
        fields = (
            "direction",
            "operation",
            "organizations",
            "sites",
            "period_start",
            "period_end",
            "subject",
            "description",
            "assignee",
            "priority",
            "due_on",
        )

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        instance = self.instance
        self.configure_context(instance if instance.pk else None)
        operation = self.fields["operation"]
        operation.queryset = usable_choices(operation.queryset, [instance.operation_id])
        self.fields["assignee"].queryset = User.objects.filter(
            Q(is_active=True) | Q(pk=instance.assignee_id)
        ).order_by("username")
        self.date_widget("due_on")
        self.fields["description"].widget.attrs["rows"] = 3
        if instance.pk:
            self.initial["identifiers"] = "\n".join(
                instance.identifiers.order_by("pk").values_list("value", flat=True)
            )
        else:
            self.initial["assignee"] = actor.pk

    def clean(self):
        data = super().clean()
        if data.get("operation") and data["operation"].code == "other" and not data.get("subject"):
            self.add_error("subject", "Уточните предмет работы.")
        return data

    def payload(self):
        data = self.cleaned_data
        values = self.context_payload()
        values.update(description=data["description"], identifiers=data["identifiers"])
        values["operation_id"] = data["operation"].pk
        # Closed Work deliberately has no editable obligation fields. Its
        # current values are retained only with the checked revision.
        if "assignee" in self.fields:
            values.update(
                assignee_id=data["assignee"].pk if data["assignee"] else None,
                priority=data["priority"],
                due_on=data["due_on"],
            )
        else:
            values.update(
                assignee_id=self.instance.assignee_id,
                priority=self.instance.priority,
                due_on=self.instance.due_on,
            )
        return values


class RegistrationForm(WorkForm):
    already_completed = forms.BooleanField(label="Работа уже выполнена", required=False)
    result = forms.CharField(
        label="Результат", required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    completed_on = forms.DateField(
        label="Дата выполнения",
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        data = super().clean()
        if data.get("already_completed"):
            if "completed_on" in self.errors:
                return data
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

    def clean(self):
        data = super().clean()
        if self.is_bound and data.get("revision") != self.instance.revision:
            self.add_error(None, "Работа была изменена. Откройте её заново перед сохранением.")
        return data


class ActionForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def __init__(self, *args, work, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["revision"] = work.revision


class CompleteForm(OriginalPickerForm, ActionForm):
    text = forms.CharField(
        label="Текст результата", required=False, widget=forms.Textarea(attrs={"rows": 4})
    )
    documents = ResultOriginalField(
        label="Подтверждающие оригиналы",
        queryset=None,
        required=False,
        widget=forms.CheckboxSelectMultiple,
        error_messages={
            "invalid_choice": "Выберите оригиналы этой работы с назначением «Результат»."
        },
    )
    completed_on = forms.DateField(
        label="Дата выполнения",
        initial=timezone.localdate,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def __init__(self, *args, work, **kwargs):
        super().__init__(*args, work=work, **kwargs)
        self.configure_originals(services.result_originals(work))

    def clean_completed_on(self):
        value = self.cleaned_data["completed_on"]
        if value is not None and value > timezone.localdate():
            raise forms.ValidationError("Дата выполнения не может быть будущей.")
        return value


class CancelForm(ActionForm):
    cancellation_kind = forms.ChoiceField(label="Причина", choices=CancellationKind.choices)
    text = forms.CharField(label="Пояснение", widget=forms.Textarea(attrs={"rows": 3}))


class ReopenForm(ActionForm):
    text = forms.CharField(label="Причина возобновления", widget=forms.Textarea(attrs={"rows": 3}))


class CommentForm(ActionForm):
    text = forms.CharField(label="Комментарий", widget=forms.Textarea(attrs={"rows": 2}))


class WorkFilterForm(BootstrapFields, ContextFilterForm):
    status = forms.ChoiceField(
        label="Состояние",
        choices=[("all", "Все состояния"), *WorkStatus.choices],
    )
    scope = forms.ChoiceField(
        label="Ответственность",
        choices=[
            ("all", "Департамент"),
            ("mine", "Моя работа"),
            ("unassigned", "Без ответственного"),
        ],
    )
    identifier = forms.CharField(label="Идентификатор", required=False, max_length=255)
