from uuid import UUID, uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from common.context import ContextFormFields, usable_choices
from common.identifiers import IdentifierField
from directories.models import Direction
from portal.forms import BootstrapFields

from . import services
from .models import CancellationKind, EventKind, Work, WorkEventDocument, WorkStatus

User = get_user_model()


class WorkForm(ContextFormFields, BootstrapFields, forms.ModelForm):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    identifiers = IdentifierField()

    class Meta:
        model = Work
        fields = (
            "direction", "operation", "organizations", "sites", "period_start", "period_end",
            "subject", "description", "assignee", "priority", "due_on",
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
        for name in ("operation", "assignee"):
            if name in data:
                values[f"{name}_id"] = data[name].pk if data[name] else None
            else:
                values[f"{name}_id"] = getattr(self.instance, f"{name}_id")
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


class ResultOriginalField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, document):
        return f"№{document.pk} · {document.title} · {document.original_filename}"


class CompleteForm(ActionForm):
    text = forms.CharField(label="Текст результата", required=False, widget=forms.Textarea(attrs={"rows": 4}))
    documents = ResultOriginalField(
        label="Подтверждающие оригиналы", queryset=None, required=False, widget=forms.CheckboxSelectMultiple,
        error_messages={"invalid_choice": "Выберите оригиналы этой работы с назначением «Результат»."},
    )
    completed_on = forms.DateField(
        label="Дата выполнения", initial=timezone.localdate,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def __init__(self, *args, work, actor=None, **kwargs):
        super().__init__(*args, work=work, **kwargs)
        originals = services.result_originals(work)
        choices = self.fields["documents"]
        replay_key = None
        if self.is_bound and actor is not None:
            try:
                replay_key = UUID(self.data.get("command_key", ""))
            except ValueError:
                pass
        if replay_key is not None:
            previous = WorkEventDocument.objects.filter(
                event__work=work, event__actor=actor, event__kind=EventKind.COMPLETED,
                event__command_key=replay_key,
            ).values("document_id")
            originals |= originals.model.objects.filter(pk__in=previous)
        choices.queryset = originals.select_related("document_type").order_by("pk")
        choices.widget.attrs["class"] = "form-check-input"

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
