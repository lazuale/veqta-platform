from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q

from directories.models import Direction, Organization, Site

from .forms import date_field

CONTEXT_CLASSIFIERS = (
    ("direction", Direction),
    ("organizations", Organization),
    ("sites", Site),
)
PERIOD_FIELDS = ("period_start", "period_end")


class ContextFilterForm(forms.Form):
    direction = forms.ModelChoiceField(
        label="Направление", queryset=Direction.objects.all(), required=False
    )
    organization = forms.ModelChoiceField(
        label="Организация", queryset=Organization.objects.all(), required=False
    )
    site = forms.ModelChoiceField(label="Участок", queryset=Site.objects.all(), required=False)
    period_from = date_field("Отчётный период с", required=False, input_formats=["%Y-%m-%d"])
    period_to = date_field("Отчётный период по", required=False, input_formats=["%Y-%m-%d"])

    def clean(self):
        data = super().clean()
        if (
            data.get("period_from")
            and data.get("period_to")
            and data["period_from"] > data["period_to"]
        ):
            self.add_error("period_to", "Конец периода должен быть не раньше начала.")
        return data


def filter_context(queryset, data, *, parent=""):
    def prefix(field):
        return f"{parent}__{field}" if parent else field

    if data.get("direction"):
        queryset = queryset.filter(**{prefix("direction"): data["direction"]})
    for field, relation in (("organization", "organizations"), ("site", "sites")):
        if data.get(field):
            model = (
                queryset.model._meta.get_field(parent).related_model if parent else queryset.model
            )
            through = getattr(model, relation).through
            queryset = queryset.filter(
                Exists(
                    through.objects.filter(
                        **{
                            f"{model._meta.model_name}_id": OuterRef(
                                f"{parent}_id" if parent else "pk"
                            ),
                            field: data[field],
                        }
                    )
                )
            )
    if data.get("period_from"):
        queryset = queryset.filter(**{prefix("period_end__gte"): data["period_from"]})
    if data.get("period_to"):
        queryset = queryset.filter(**{prefix("period_start__lte"): data["period_to"]})
    return queryset


def classifier_ids(record, name):
    if record is None:
        return []
    if name == "direction":
        return [record.direction_id]
    return [item.pk for item in getattr(record, name).all()]


def saved_reference(item):
    return {"id": item.pk, "name": str(item)} if item is not None else None


def context_snapshot(record):
    """The same saved context fields belong to Work and independent Documents."""
    return {
        "direction": saved_reference(record.direction),
        "organizations": [saved_reference(item) for item in record.organizations.order_by("pk")],
        "sites": [saved_reference(item) for item in record.sites.order_by("pk")],
        "period_start": record.period_start.isoformat() if record.period_start else None,
        "period_end": record.period_end.isoformat() if record.period_end else None,
        "subject": record.subject,
    }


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
        item
        for item in model.objects.select_for_update().filter(pk__in=locked).order_by("pk")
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
            model,
            [data["direction_id"]] if name == "direction" else data[name],
            classifier_ids(current, name),
            include_existing=include_previous,
        )
        for name, model in CONTEXT_CLASSIFIERS
    }


class ContextFormFields:
    def configure_context(self, current):
        for name, _ in CONTEXT_CLASSIFIERS:
            field = self.fields[name]
            choices = classifier_ids(current, name)
            field.queryset = usable_choices(field.queryset, choices)
        for name in PERIOD_FIELDS:
            self.date_widget(name)
        for name in ("organizations", "sites"):
            self.fields[name].widget.attrs["size"] = 4

    def date_widget(self, name):
        self.fields[name].widget = forms.DateInput(
            format="%Y-%m-%d",
            attrs={"type": "date", "class": "form-control"},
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
