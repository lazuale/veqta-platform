from uuid import uuid4

from django import forms
from django.conf import settings

from common.context import ContextFilterForm, ContextFormFields, classifier_ids, usable_choices
from common.identifiers import IdentifierField
from directories.models import DocumentType
from portal.forms import BootstrapFields
from work.models import DocumentRole

from .models import Document


def submitted_classifiers(data):
    # Used only for replay; the service verifies the original command fingerprint.
    def key(value):
        try:
            number = int(value)
        except (ValueError, TypeError):
            return None
        return number if 0 < number < 2**63 else None

    return {
        "direction_id": key(data.get("direction")),
        "document_type_id": key(data.get("document_type")),
        **{
            name: [item for value in data.getlist(name) if (item := key(value)) is not None]
            for name in ("organizations", "sites")
        },
    }


class DocumentMetadataForm(ContextFormFields, BootstrapFields, forms.ModelForm):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    identifiers = IdentifierField()

    class Meta:
        model = Document
        fields = (
            "direction", "organizations", "sites", "period_start", "period_end",
            "subject", "document_type", "number", "document_date", "identifiers",
        )

    def __init__(self, *args, work=None, retained=None, **kwargs):
        super().__init__(*args, **kwargs)
        current = self.instance if self.instance.pk else work
        self.configure_context(current, retained=retained)
        self.date_widget("document_date")
        document_type = self.fields["document_type"]
        current_type = getattr(current, "document_type_id", None)
        types = [current_type] if current_type else []
        if retained:
            types.append(retained["document_type_id"])
        document_type.queryset = usable_choices(document_type.queryset, types)
        if work:
            self.initial.update(
                direction=work.direction_id, organizations=classifier_ids(work, "organizations"),
                sites=classifier_ids(work, "sites"), period_start=work.period_start,
                period_end=work.period_end, subject=work.subject,
            )

    def document_payload(self):
        data = self.cleaned_data
        return {
            "document_type_id": data["document_type"].pk,
            **{name: data[name] for name in ("number", "document_date", "identifiers")},
        }


class OriginalForm(DocumentMetadataForm):
    role = forms.ChoiceField(label="Назначение", choices=DocumentRole.choices, initial=DocumentRole.MATERIAL)
    original = forms.FileField(label="Файл")
    confirm_duplicate = forms.BooleanField(label="Зарегистрировать как отдельный оригинал", required=False)

    class Meta(DocumentMetadataForm.Meta):
        fields = (*DocumentMetadataForm.Meta.fields, "role", "original", "confirm_duplicate")

    def payload(self):
        return {
            **self.context_payload(), **self.document_payload(),
            "confirm_duplicate": self.cleaned_data["confirm_duplicate"],
        }

    def document_payload(self):
        return {**super().document_payload(), "role": self.cleaned_data["role"]}


def reason_field(label):
    return forms.CharField(label=label, max_length=2000, widget=forms.Textarea(attrs={"rows": 3}))


class HistoricalOriginalForm(OriginalForm):
    note = reason_field("Пояснение к историческому дополнению")
    role = forms.ChoiceField(choices=[(DocumentRole.MATERIAL, DocumentRole.MATERIAL.label)],
                             initial=DocumentRole.MATERIAL, widget=forms.HiddenInput, required=False)

    def document_payload(self):
        return {**super().document_payload(), "role": DocumentRole.MATERIAL}


class CorrectionForm(DocumentMetadataForm):
    revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    reason = reason_field("Причина исправления")
    target_path = forms.CharField(max_length=512, required=False, widget=forms.HiddenInput)

    def __init__(self, *args, document, **kwargs):
        # Use initial values instead of a bound ModelForm instance, which Django mutates on validation.
        super().__init__(*args, work=document, **kwargs)
        self.initial.update(
            document_type=document.document_type_id, number=document.number,
            document_date=document.document_date, revision=document.revision,
            identifiers="\n".join(document.identifiers.order_by("value").values_list("value", flat=True)),
        )

    def payload(self):
        return {**self.context_payload(), **self.document_payload()}


class HistoricalAttachForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    note = reason_field("Пояснение к историческому дополнению")


class LinkCorrectionForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    target = forms.IntegerField(label="Номер работы", min_value=1)
    role = forms.ChoiceField(label="Назначение", choices=DocumentRole.choices)
    reason = reason_field("Причина исправления")


class AttachForm(BootstrapFields, forms.Form):
    revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    role = forms.ChoiceField(label="Назначение", choices=DocumentRole.choices, initial=DocumentRole.MATERIAL)


class ArchiveFilterForm(BootstrapFields, ContextFilterForm):
    document_type = forms.ModelChoiceField(
        label="Вид документа", queryset=DocumentType.objects.all(), required=False,
        empty_label="Все виды",
    )
    number = forms.CharField(label="Номер или идентификатор", required=False, max_length=255)


class OriginalRowForm(OriginalForm):

    own_organizations = forms.BooleanField(label="Уточнить организации", required=False)
    own_sites = forms.BooleanField(label="Уточнить участки", required=False)
    own_period = forms.BooleanField(label="Уточнить отчётный период", required=False)
    own_subject = forms.BooleanField(label="Уточнить предмет", required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["direction"].required = False
        self.fields["direction"].empty_label = "Как в работе"

    def has_changed(self):
        return any(name != "command_key" for name in self.changed_data)

    def payload(self):
        data = self.cleaned_data
        values = self.document_payload()
        values["confirm_duplicate"] = data["confirm_duplicate"]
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


class OriginalFormSet(forms.BaseFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        rows = [form.cleaned_data for form in self.forms if form.has_changed()]
        expected = sum(bool(row.get("original")) for row in rows)
        received = sum(len(self.files.getlist(name)) for name in self.files)
        if expected != received:
            raise forms.ValidationError("Для каждого выбранного файла нужна одна строка регистрации.")
        keys = [row["command_key"] for row in rows]
        if len(set(keys)) != len(keys):
            raise forms.ValidationError("Две строки используют один ключ регистрации.")
        sizes = [row["original"].size for row in rows]
        if any(size <= 0 or size > settings.ARCHIVE_MAX_UPLOAD_BYTES for size in sizes):
            raise forms.ValidationError("Недопустимый размер файла.")
        if sum(sizes) > settings.ARCHIVE_BATCH_MAX_BYTES:
            raise forms.ValidationError("Суммарный размер оригиналов превышает 250 МиБ.")


def original_formset(request):
    limit = settings.ARCHIVE_BATCH_MAX_FILES
    formset_class = forms.formset_factory(
        OriginalRowForm, formset=OriginalFormSet, extra=1,
        max_num=limit, absolute_max=limit, validate_max=True,
    )
    if request.method != "POST":
        return formset_class(prefix="originals")
    data = request.POST
    if "originals-TOTAL_FORMS" not in data and not request.FILES:
        data = data.copy()
        data.update({"originals-TOTAL_FORMS": "0", "originals-INITIAL_FORMS": "0"})
    return formset_class(data, request.FILES, prefix="originals")


def selected_originals(formset):
    return [
        (form.cleaned_data["command_key"], form.payload(), form.cleaned_data["original"])
        for form in formset if form.has_changed()
    ]
