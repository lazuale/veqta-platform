from uuid import uuid4

from django import forms
from django.utils import timezone

from common.context import ContextFilterForm
from portal.forms import BootstrapFields

from . import request_services
from .models import CancellationKind, ContactKind, RequestEntryDocument, RequestStatus, ResponseKind
from .original_picker import OriginalPickerForm, ResultOriginalField


def date_field(label, **kwargs):
    return forms.DateField(label=label, widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}), **kwargs)


class RequestCommandForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)


class RequestContactForm(OriginalPickerForm, RequestCommandForm):
    occurred_on = date_field("Фактическая дата контакта", initial=timezone.localdate)
    text = forms.CharField(label="Пояснение", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    documents = ResultOriginalField(
        label="Подтверждающие оригиналы", queryset=None, required=False, widget=forms.CheckboxSelectMultiple,
        error_messages={"invalid_choice": "Выберите зарегистрированные оригиналы этой работы."},
    )

    def __init__(self, *args, work, actor=None, obligation=None, kind=ContactKind.SENT, **kwargs):
        super().__init__(*args, **kwargs)
        previous = None
        if actor is not None and self.replay_key is not None:
            links = RequestEntryDocument.objects.filter(
                entry__request__work=work, entry__actor=actor, entry__kind=kind,
                entry__command_key=self.replay_key,
            )
            if obligation is not None:
                links = links.filter(entry__request=obligation)
            previous = links.values("document_id")
        self.configure_originals(request_services.originals(work), previous)

    def payload(self):
        data = self.cleaned_data
        return {
            "occurred_on": data["occurred_on"], "text": data["text"],
            "document_ids": [document.pk for document in data["documents"]],
        }


class RequestRegisterForm(RequestContactForm):
    subject = forms.CharField(label="Предмет запроса", max_length=255)
    recipient = forms.CharField(label="Адресат", max_length=255)
    due_on = date_field("Срок ответа")
    field_order = ("command_key", "subject", "recipient", "occurred_on", "due_on", "text", "documents")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["occurred_on"].label = "Фактическая дата отправки"

    def payload(self):
        data = self.cleaned_data
        return {**super().payload(), **{name: data[name] for name in ("subject", "recipient", "due_on")}}


class RequestResponseForm(RequestContactForm):
    response_kind = forms.ChoiceField(label="Достаточность ответа")
    field_order = ("command_key", "occurred_on", "response_kind", "text", "documents")

    def __init__(self, *args, obligation, **kwargs):
        super().__init__(*args, obligation=obligation, **kwargs)
        self.fields["occurred_on"].label = "Фактическая дата получения"
        self.fields["text"].label = "Содержание ответа"
        field = self.fields["response_kind"]
        if self.is_bound:
            # Previously submitted choices must reach the idempotency check after a transition.
            field.choices = ResponseKind.choices
        elif obligation.status == RequestStatus.WAITING:
            field.choices = [("", "Выберите вид ответа"), *ResponseKind.choices[:2]]
        else:
            field.choices = [(ResponseKind.LATE, ResponseKind.LATE.label)]
            self.initial["response_kind"] = ResponseKind.LATE

    def clean(self):
        data = super().clean()
        if "documents" in data and not data.get("text") and not data["documents"]:
            self.add_error(None, "Укажите содержание ответа или выберите оригинал.")
        return data

    def payload(self):
        return {**super().payload(), "response_kind": self.cleaned_data["response_kind"]}


class RequestChangeForm(RequestCommandForm):
    reason = forms.CharField(label="Причина", widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, obligation, **kwargs):
        super().__init__(*args, **kwargs)
        for name in self.fields:
            if name.startswith("expected_"):
                value = getattr(obligation, name.removeprefix("expected_"))
                self.initial[name] = value.isoformat() if hasattr(value, "isoformat") else value

    def payload(self):
        return {name: value for name, value in self.cleaned_data.items() if name != "command_key"}


class RequestDueForm(RequestChangeForm):
    expected_due_on = forms.DateField(widget=forms.HiddenInput)
    due_on = date_field("Новый срок ответа")


class RequestCancelForm(RequestChangeForm):
    cancellation_kind = forms.ChoiceField(label="Тип причины", choices=CancellationKind.choices)


class RequestCorrectForm(RequestChangeForm):
    expected_subject = forms.CharField(widget=forms.HiddenInput, max_length=255)
    expected_recipient = forms.CharField(widget=forms.HiddenInput, max_length=255)
    subject = forms.CharField(label="Предмет запроса", max_length=255)
    recipient = forms.CharField(label="Адресат", max_length=255)

    def __init__(self, *args, obligation, **kwargs):
        super().__init__(*args, obligation=obligation, **kwargs)
        self.initial.update(subject=obligation.subject, recipient=obligation.recipient)


class RequestReopenForm(RequestChangeForm):
    expected_closed_at = forms.DateTimeField(widget=forms.HiddenInput)


class RequestFilterForm(BootstrapFields, ContextFilterForm):
    status = forms.ChoiceField(
        label="Состояние", choices=[*RequestStatus.choices, ("all", "Все состояния")], required=False,
    )
    scope = forms.ChoiceField(label="Ответственность", choices=[("all", "Департамент"), ("mine", "Моя работа")], required=False)
    due = forms.ChoiceField(
        label="Срок", choices=[("", "Все сроки"), ("overdue", "Просроченные"), ("today", "Срок сегодня")],
        required=False,
    )
    identifier = forms.CharField(label="Идентификатор работы", required=False, max_length=255)
