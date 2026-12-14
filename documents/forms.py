from django import forms

from directories.models import Direction, Organization

from .models import DocumentType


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
