from typing import ClassVar

from django import forms
from django.conf import settings

from directories.models import Direction, Organization

from .models import ArchivePolicy, Document, DocumentType, OrganizationScope


class DocumentFilterForm(forms.Form):
    q = forms.CharField(
        label="Поиск", max_length=255, required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Название, имя, путь или реквизиты"}),
    )
    direction = forms.ModelChoiceField(
        label="Направление", queryset=Direction.objects.all(), required=False,
        empty_label="Все", widget=forms.Select(attrs={"class": "form-select"}),
    )
    document_type = forms.ModelChoiceField(
        label="Вид документа", queryset=DocumentType.objects.all(), required=False,
        empty_label="Все", widget=forms.Select(attrs={"class": "form-select"}),
    )
    organization = forms.ModelChoiceField(
        label="Организация", queryset=Organization.objects.all(), required=False,
        empty_label="Все", widget=forms.Select(attrs={"class": "form-select"}),
    )
    date_from = forms.DateField(
        label="Период с", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )
    date_to = forms.DateField(
        label="Период по", required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
    )

    task_id = forms.IntegerField(
        label="Номер связанной задачи", min_value=1, max_value=2**63 - 1, required=False,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )

    def __init__(self, *args, can_view_tasks=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.can_view_tasks = can_view_tasks
        if not can_view_tasks:
            del self.fields["task_id"]

    def clean(self):
        data = super().clean()
        if not self.can_view_tasks and self.data.get("task_id"):
            raise forms.ValidationError("Фильтр по задачам недоступен.")
        start, end = data.get("date_from"), data.get("date_to")
        if start and end and start > end:
            self.add_error("date_to", "Конец периода должен быть не раньше начала.")
        return data


class DocumentMetadataForm(forms.ModelForm):
    class Meta:
        model = Document
        fields = (
            "document_type", "title", "direction", "organization_scope", "organizations",
            "period_start", "period_end", "document_date",
        )
        widgets: ClassVar[dict[str, forms.Widget]] = {
            "document_type": forms.Select(attrs={"class": "form-select"}),
            "title": forms.TextInput(attrs={"class": "form-control"}),
            "direction": forms.Select(attrs={"class": "form-select"}),
            "organization_scope": forms.Select(attrs={"class": "form-select"}),
            "organizations": forms.SelectMultiple(attrs={"class": "form-select", "size": 4}),
            "period_start": forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
            "period_end": forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
            "document_date": forms.DateInput(attrs={"class": "form-control", "type": "date"}, format="%Y-%m-%d"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["direction"].queryset = Direction.objects.filter(
            is_active=True, pk__in=ArchivePolicy.objects.values("direction_id"),
        )
        self.fields["document_type"].queryset = DocumentType.objects.filter(is_active=True)
        self.fields["organizations"].queryset = Organization.objects.filter(is_active=True)
        self.fields["title"].label = "Содержание документа"

    def clean(self):
        data = super().clean()
        if (
            "organization_scope" in data and "organizations" in data
            and bool(data["organizations"])
            != (data["organization_scope"] == OrganizationScope.ORGANIZATIONS)
        ):
            self.add_error("organizations", "Укажите организации либо выберите общую принадлежность.")
        start, end = data.get("period_start"), data.get("period_end")
        if bool(start) != bool(end) or (start and end and end < start):
            self.add_error("period_end", "Укажите обе корректные границы периода.")
        elif not start and not data.get("document_date"):
            self.add_error("document_date", "Укажите дату документа или отчётный период.")
        return data


class DocumentReclassificationForm(DocumentMetadataForm):
    version = forms.CharField(widget=forms.HiddenInput)


class DocumentLifecycleForm(forms.Form):
    version = forms.CharField(widget=forms.HiddenInput)
    reason = forms.CharField(
        label="Причина", max_length=2000,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )


class DocumentRegistrationForm(DocumentMetadataForm):
    original = forms.FileField(
        label="Оригинальный файл", max_length=255,
        widget=forms.ClearableFileInput(attrs={"class": "form-control"}),

    )
    registration_key = forms.CharField(widget=forms.HiddenInput)
    confirmation = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        limit = settings.DOCUMENTS_MAX_ORIGINAL_BYTES // 1024**2
        self.fields["original"].help_text = f"Один оригинал, до {limit} МиБ."

    def clean_original(self):
        original = self.cleaned_data["original"]
        if original.size > settings.DOCUMENTS_MAX_ORIGINAL_BYTES:
            raise forms.ValidationError("Превышен допустимый размер оригинала.")
        return original


class DocumentReplacementForm(DocumentRegistrationForm):
    reason = forms.CharField(
        label="Причина замены", max_length=2000,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )


CONTEXT_FIELDS = (
    "direction", "organization_scope", "organizations",
    "period_start", "period_end", "document_date",
)


class BatchOriginalForm(forms.Form):
    original = forms.FileField(
        label="Оригинальный файл", required=False, max_length=255,
        widget=forms.ClearableFileInput(attrs={"class": "form-control"}),
    )
    title = forms.CharField(
        label="Уточнение содержания", required=False, max_length=255,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    document_type = forms.ModelChoiceField(
        label="Вид документа", queryset=DocumentType.objects.filter(is_active=True),
        required=False, empty_label="Как у группы",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    separate_context = forms.BooleanField(
        label="Другой отчётный контекст", required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    confirmation = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        metadata = DocumentMetadataForm()
        for name in CONTEXT_FIELDS:
            field = metadata.fields[name]
            field.required = False
            self.fields[name] = field

    @property
    def context_fields(self):
        return [self[name] for name in CONTEXT_FIELDS]


BatchOriginalFormSet = forms.formset_factory(
    BatchOriginalForm, extra=settings.DOCUMENTS_MAX_BATCH_FILES,
    max_num=settings.DOCUMENTS_MAX_BATCH_FILES,
    absolute_max=settings.DOCUMENTS_MAX_BATCH_FILES, validate_max=True,
)
