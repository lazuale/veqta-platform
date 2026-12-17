from datetime import datetime
from uuid import uuid4

from django import forms
from django.forms.utils import from_current_timezone
from django.utils import timezone

from portal.forms import BootstrapFields

from .request_forms import date_field


class ReminderActionForm(BootstrapFields, forms.Form):
    command_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    expected_at = forms.DateTimeField(widget=forms.HiddenInput)
    expected_text = forms.CharField(widget=forms.HiddenInput, required=False, max_length=255)

    def __init__(self, *args, reminder=None, **kwargs):
        super().__init__(*args, **kwargs)
        if reminder is None:
            self.fields.pop("expected_at")
            self.fields.pop("expected_text")
        else:
            self.initial.update(
                expected_at=reminder.remind_at.isoformat(), expected_text=reminder.text
            )

    def payload(self):
        return {name: value for name, value in self.cleaned_data.items() if name != "command_key"}


class ReminderScheduleForm(ReminderActionForm):
    control_date = date_field("Дата контроля", initial=timezone.localdate)
    control_time = forms.TimeField(
        label="Время контроля",
        widget=forms.TimeInput(format="%H:%M:%S", attrs={"type": "time", "step": "1"}),
    )
    text = forms.CharField(label="Уточнение контрольного действия", required=False, max_length=255)

    def __init__(self, *args, reminder=None, **kwargs):
        super().__init__(*args, reminder=reminder, **kwargs)
        if reminder is not None:
            moment = timezone.localtime(reminder.remind_at)
            self.initial.update(
                control_date=moment.date(), control_time=moment.time(), text=reminder.text
            )

    def clean(self):
        data = super().clean()
        if "control_date" in data and "control_time" in data:
            try:
                data["remind_at"] = from_current_timezone(
                    datetime.combine(data["control_date"], data["control_time"])
                )
            except forms.ValidationError as exc:
                self.add_error("control_time", exc)
        return data

    def payload(self):
        return {
            name: value
            for name, value in super().payload().items()
            if name not in ("control_date", "control_time")
        }


class ReminderStopForm(ReminderActionForm):
    reason = forms.CharField(label="Причина прекращения", widget=forms.Textarea(attrs={"rows": 3}))
