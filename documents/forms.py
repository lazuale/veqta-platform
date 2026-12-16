from uuid import uuid4

from django import forms
from django.conf import settings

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

    def __init__(self, *args, work=None, retained=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.configure_context(work, retained=retained)
        self.date_widget("document_date")
        document_type = self.fields["document_type"]
        document_type.queryset = usable_choices(
            document_type.queryset, [retained["document_type_id"]] if retained else [],
        )
        if work:
            self.initial.update(
                direction=work.direction_id, organizations=classifier_ids(work, "organizations"),
                sites=classifier_ids(work, "sites"), period_start=work.period_start,
                period_end=work.period_end, subject=work.subject,
            )

    def payload(self):
        data = self.cleaned_data
        return {
            **self.context_payload(), **self.document_payload(),
            "confirm_duplicate": data["confirm_duplicate"],
        }

    def document_payload(self):
        data = self.cleaned_data
        return {
            "document_type_id": data["document_type"].pk,
            **{
                name: data[name] for name in (
                    "number", "document_date", "role", "identifiers",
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


class BatchOriginalForm(OriginalForm):
    own_organizations = forms.BooleanField(label="Уточнить организации", required=False)
    own_sites = forms.BooleanField(label="Уточнить участки", required=False)
    own_period = forms.BooleanField(label="Уточнить отчётный период", required=False)
    own_subject = forms.BooleanField(label="Уточнить предмет", required=False)

    class Meta(OriginalForm.Meta):
        fields = tuple(field for field in OriginalForm.Meta.fields if field != "confirm_duplicate")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields.pop("confirm_duplicate")
        self.fields["direction"].required = False
        self.fields["direction"].empty_label = "Как в работе"

    def has_changed(self):
        return any(name != "command_key" for name in self.changed_data)

    def payload(self):
        data = self.cleaned_data
        values = self.document_payload()
        if data["direction"]:
            values["direction_id"] = data["direction"].pk
        for name in ("organizations", "sites"):
            if data[f"own_{name}"] or data[name]:
                values[name] = sorted(item.pk for item in data[name])
        if data["own_period"] or data["period_start"]:
            values.update(period_start=data["period_start"], period_end=data["period_end"])
        if data["own_subject"] or data["subject"]:
            values["subject"] = data["subject"]
        return values


class BaseBatchFormSet(forms.BaseFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        expected = sum(bool(form.cleaned_data.get("original")) for form in self.forms)
        received = sum(len(self.files.getlist(name)) for name in self.files)
        if expected != received:
            raise forms.ValidationError("Для каждого выбранного файла нужна одна строка регистрации.")


def batch_formset(request):
    limit = settings.ARCHIVE_BATCH_MAX_FILES
    formset_class = forms.formset_factory(
        BatchOriginalForm, formset=BaseBatchFormSet, extra=1,
        max_num=limit, absolute_max=limit, validate_max=True,
    )
    if request.method != "POST":
        return formset_class(prefix="originals")
    data = request.POST
    if "originals-TOTAL_FORMS" not in data and not request.FILES:
        # Keep the existing work-only POST contract usable.
        data = data.copy()
        data.update({"originals-TOTAL_FORMS": "0", "originals-INITIAL_FORMS": "0"})
    return formset_class(data, request.FILES, prefix="originals")


def selected_originals(formset):
    return [
        (form.cleaned_data["command_key"], form.payload(), form.cleaned_data["original"])
        for form in formset if form.has_changed()
    ]


class BatchKeyForm(forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)


class BatchItemForm(BootstrapFields, forms.Form):
    original = forms.FileField(label="Исходный файл", required=False)
    confirm = forms.BooleanField(label="Зарегистрировать как отдельный оригинал", required=False)
    reuse = forms.IntegerField(min_value=1, required=False)
    action = forms.ChoiceField(choices=[(name, name) for name in ("retry", "reuse", "discard")])

    def clean(self):
        data = super().clean()
        if data.get("action") == "reuse" and not data.get("reuse"):
            self.add_error("reuse", "Выберите архивный оригинал.")
        return data
