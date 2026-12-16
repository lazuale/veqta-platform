from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q

from directories.models import Direction, Organization, Site

CONTEXT_CLASSIFIERS = (
    ("direction", Direction),
    ("organizations", Organization),
    ("sites", Site),
)
PERIOD_FIELDS = ("period_start", "period_end")


def classifier_ids(record, name):
    if record is None:
        return []
    if name == "direction":
        return [record.direction_id]
    return [item.pk for item in getattr(record, name).all()]


def usable_choices(queryset, existing):
    return queryset.filter(Q(is_active=True) | Q(pk__in=existing))


def period_is_valid(start, end):
    return (start is None and end is None) or (
        start is not None and end is not None and start <= end
    )


def lock_choices(model, ids, existing=(), *, include_existing=False):
    wanted = set(ids)
    locked = wanted | set(existing) if include_existing else wanted
    items = [
        item for item in model.objects.select_for_update().filter(pk__in=locked).order_by("pk")
        if item.pk in wanted
    ]
    if len(items) != len(wanted) or any(
        not item.is_active and item.pk not in existing for item in items
    ):
        raise ValidationError("Выбранный реквизит справочника больше недоступен.")
    return items


def locked_context(data, current=None, *, include_previous=False):
    if not period_is_valid(data["period_start"], data["period_end"]):
        raise ValidationError("Некорректный период.")
    return {
        name: lock_choices(
            model, [data["direction_id"]] if name == "direction" else data[name],
            classifier_ids(current, name), include_existing=include_previous,
        )
        for name, model in CONTEXT_CLASSIFIERS
    }


class ContextFormFields:
    def configure_context(self, current, *, retained=None):
        for name, _ in CONTEXT_CLASSIFIERS:
            field = self.fields[name]
            choices = classifier_ids(current, name)
            if retained:
                choices += [retained["direction_id"]] if name == "direction" else retained[name]
            field.queryset = usable_choices(field.queryset, choices)
        for name in PERIOD_FIELDS:
            self.date_widget(name)
        for name in ("organizations", "sites"):
            self.fields[name].widget.attrs["size"] = 4

    def date_widget(self, name):
        self.fields[name].widget = forms.DateInput(
            format="%Y-%m-%d", attrs={"type": "date", "class": "form-control"},
        )

    def clean(self):
        data = super().clean()
        if not period_is_valid(data.get("period_start"), data.get("period_end")):
            self.add_error("period_end", "Укажите обе границы периода в правильном порядке.")
        return data

    def context_payload(self):
        data = self.cleaned_data
        return {
            "direction_id": data["direction"].pk,
            "organizations": sorted(item.pk for item in data["organizations"]),
            "sites": sorted(item.pk for item in data["sites"]),
            "period_start": data["period_start"],
            "period_end": data["period_end"],
            "subject": data["subject"],
        }
