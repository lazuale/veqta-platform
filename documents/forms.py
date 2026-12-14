from typing import ClassVar

from django import forms

from directories.models import Direction, Organization

from .models import ArchivePolicy, Document, DocumentType, OrganizationScope


class DocumentFilterForm(forms.Form):
    q = forms.CharField(
        label="Поиск", max_length=255, required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Название или имя файла"}),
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

    def clean(self):
        data = super().clean()
        start, end = data.get("date_from"), data.get("date_to")
        if start and end and start > end:
            self.add_error("date_to", "Конец периода должен быть не раньше начала.")
        return data


DEV_MAX_ORIGINAL_BYTES = 1024 * 1024


class DocumentRegistrationForm(forms.ModelForm):
    original = forms.FileField(
        label="Оригинальный файл", max_length=255,
        widget=forms.ClearableFileInput(attrs={"class": "form-control"}),
        help_text="Один синтетический файл DEV, до 1 МиБ.",
    )
    registration_key = forms.CharField(widget=forms.HiddenInput)
    confirmation = forms.CharField(required=False, widget=forms.HiddenInput)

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

    def clean_original(self):
        original = self.cleaned_data["original"]
        if original.size > DEV_MAX_ORIGINAL_BYTES:
            raise forms.ValidationError("В DEV допустим файл до 1 МиБ.")
        return original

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
