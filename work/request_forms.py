from uuid import uuid4

from django import forms
from django.utils import timezone

from common.context import ContextFilterForm
from common.forms import BootstrapFields, date_field

from . import request_services
from .models import CancellationKind, RequestStatus, ResponseKind
from .original_picker import OriginalPickerForm, ResultOriginalField


class RequestCommandForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)


class RequestContactForm(OriginalPickerForm, RequestCommandForm):
    occurred_on = date_field("Фактическая дата контакта", initial=timezone.localdate)
    text = forms.CharField(
        label="Пояснение", required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    documents = ResultOriginalField(
        label="Подтверждающие оригиналы",
        queryset=None,
        required=False,
        widget=forms.CheckboxSelectMultiple,
        error_messages={"invalid_choice": "Выберите зарегистрированные оригиналы этой работы."},
    )

    def __init__(self, *args, work, **kwargs):
        super().__init__(*args, **kwargs)
        self.configure_originals(request_services.originals(work))

    def payload(self):
        data = self.cleaned_data
        return {
            "occurred_on": data["occurred_on"],
            "text": data["text"],
            "document_ids": [document.pk for document in data["documents"]],
        }


class RequestRegisterForm(RequestContactForm):
    subject = forms.CharField(label="Предмет запроса", max_length=255)
    recipient = forms.CharField(label="Адресат", max_length=255)
    due_on = date_field("Срок ответа")
    field_order = (
        "command_key",
        "subject",
        "recipient",
        "occurred_on",
        "due_on",
        "text",
        "documents",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["occurred_on"].label = "Фактическая дата отправки"

    def payload(self):
        data = self.cleaned_data
        return {
            **super().payload(),
            "subject": data["subject"],
            "recipient": data["recipient"],
            "due_on": data["due_on"],
        }


class RequestResponseForm(RequestContactForm):
    response_kind = forms.ChoiceField(label="Достаточность ответа")
    field_order = ("command_key", "occurred_on", "response_kind", "text", "documents")

    def __init__(self, *args, obligation, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["occurred_on"].label = "Фактическая дата получения"
        self.fields["text"].label = "Содержание ответа"
        field = self.fields["response_kind"]
        # Validate known kinds here; the service checks their admissibility under the Work lock.
        field.choices = ResponseKind.choices
        if obligation.status == RequestStatus.WAITING:
            field.widget.choices = [("", "Выберите вид ответа"), *ResponseKind.choices[:2]]
        else:
            field.widget.choices = [(ResponseKind.LATE, ResponseKind.LATE.label)]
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

    def payload(self):
        return {"reason": self.cleaned_data["reason"]}


class RequestDueForm(RequestChangeForm):
    expected_due_on = forms.DateField(widget=forms.HiddenInput)
    due_on = date_field("Новый срок ответа")

    def __init__(self, *args, obligation, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["expected_due_on"] = obligation.due_on.isoformat()

    def payload(self):
        data = self.cleaned_data
        return {
            **super().payload(),
            "expected_due_on": data["expected_due_on"],
            "due_on": data["due_on"],
        }


class RequestCancelForm(RequestChangeForm):
    cancellation_kind = forms.ChoiceField(label="Тип причины", choices=CancellationKind.choices)

    def payload(self):
        return {**super().payload(), "cancellation_kind": self.cleaned_data["cancellation_kind"]}


class RequestCorrectForm(RequestChangeForm):
    expected_subject = forms.CharField(widget=forms.HiddenInput, max_length=255)
    expected_recipient = forms.CharField(widget=forms.HiddenInput, max_length=255)
    subject = forms.CharField(label="Предмет запроса", max_length=255)
    recipient = forms.CharField(label="Адресат", max_length=255)

    def __init__(self, *args, obligation, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial.update(
            subject=obligation.subject,
            recipient=obligation.recipient,
            expected_subject=obligation.subject,
            expected_recipient=obligation.recipient,
        )

    def payload(self):
        data = self.cleaned_data
        return {
            **super().payload(),
            "subject": data["subject"],
            "recipient": data["recipient"],
            "expected_subject": data["expected_subject"],
            "expected_recipient": data["expected_recipient"],
        }


class RequestReopenForm(RequestChangeForm):
    expected_closed_at = forms.DateTimeField(widget=forms.HiddenInput)

    def __init__(self, *args, obligation, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["expected_closed_at"] = (
            obligation.closed_at.isoformat() if obligation.closed_at else None
        )

    def payload(self):
        return {**super().payload(), "expected_closed_at": self.cleaned_data["expected_closed_at"]}


class RequestFilterForm(BootstrapFields, ContextFilterForm):
    status = forms.ChoiceField(
        label="Состояние",
        choices=[*RequestStatus.choices, ("all", "Все состояния")],
        required=False,
    )
    scope = forms.ChoiceField(
        label="Ответственность",
        choices=[("all", "Департамент"), ("mine", "Моя работа")],
        required=False,
    )
    due = forms.ChoiceField(
        label="Срок",
        choices=[("", "Все сроки"), ("overdue", "Просроченные"), ("today", "Срок сегодня")],
        required=False,
    )
    identifier = forms.CharField(label="Идентификатор работы", required=False, max_length=255)
