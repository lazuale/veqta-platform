from uuid import uuid4

from django import forms

from common.context import ContextFormFields, classifier_ids, usable_choices
from common.identifiers import IdentifierField
from directories.models import Direction, DocumentType
from portal.forms import BootstrapFields
from work.models import DocumentRole

from .models import Document


class OriginalForm(ContextFormFields, BootstrapFields, forms.ModelForm):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    role = forms.ChoiceField(label="Назначение", choices=DocumentRole.choices, initial=DocumentRole.MATERIAL)
    identifiers = IdentifierField()
    original = forms.FileField(label="Файл")
    confirm_duplicate = forms.BooleanField(label="Зарегистрировать как отдельный оригинал", required=False)

    class Meta:
        model = Document
        fields = (
            "direction", "organizations", "sites", "period_start", "period_end",
            "subject", "document_type", "number", "document_date",
            "role", "identifiers", "original", "confirm_duplicate",
        )

    def __init__(self, *args, work, retained=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.configure_context(work, retained=retained)
        self.date_widget("document_date")
        document_type = self.fields["document_type"]
        document_type.queryset = usable_choices(
            document_type.queryset, [retained["document_type_id"]] if retained else [],
        )
        self.initial.update(
            direction=work.direction_id, organizations=classifier_ids(work, "organizations"),
            sites=classifier_ids(work, "sites"), period_start=work.period_start,
            period_end=work.period_end, subject=work.subject,
        )

    def payload(self):
        data = self.cleaned_data
        return {
            **self.context_payload(), "document_type_id": data["document_type"].pk,
            **{
                name: data[name] for name in (
                    "number", "document_date", "role", "identifiers", "confirm_duplicate",
                )
            },
        }


class AttachForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    role = forms.ChoiceField(label="Назначение", choices=DocumentRole.choices, initial=DocumentRole.MATERIAL)


class ArchiveFilterForm(BootstrapFields, forms.Form):
    direction = forms.ModelChoiceField(
        label="Направление", queryset=Direction.objects.all(), required=False,
        empty_label="Все направления",
    )
    document_type = forms.ModelChoiceField(
        label="Вид документа", queryset=DocumentType.objects.all(), required=False,
        empty_label="Все виды",
    )
    number = forms.CharField(label="Номер или идентификатор", required=False, max_length=255)
