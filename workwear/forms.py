"""Штатные Django-формы POST-операций Workwear."""

from django import forms

from .limits import MAX_REQUEST_MEMBERS
from .models import Organization


class CreateRequestForm(forms.Form):
    organization_id = forms.ModelChoiceField(
        label="Организация",
        queryset=Organization.objects.filter(requests_enabled=True),
        widget=forms.Select(attrs={"class": "form-select py-2 border-2"}),
        empty_label="Выберите организацию",
    )


class BulkLookupForm(forms.Form):
    lines = forms.CharField(max_length=MAX_REQUEST_MEMBERS * 256)
    present_employee_ids = forms.JSONField(required=False)
