"""Страницы Workwear используют те же выборки и операции, что и API."""
from django import forms
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe
from django.views.decorators.vary import vary_on_headers

from . import services
from .eligibility import latest_import
from .models import Organization, RequestStatus
from .queries import find_requests


class CreateRequestForm(forms.Form):
    organization_id = forms.ModelChoiceField(
        label="Организация",
        queryset=Organization.objects.filter(requests_enabled=True),
        widget=forms.Select(attrs={"class": "form-select"}),
        empty_label="Выберите организацию",
    )


def registry_link(params, **updates):
    values = params.copy()
    for key, value in updates.items():
        values[key] = value
    return reverse("workwear_page:index", query=values)


@login_required
@permission_required("workwear.view_request", raise_exception=True)
@require_safe
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
def index(request):
    if request.GET.get("request"):
        return render(request, "workwear/index.html")

    context = {}
    status = 200
    try:
        page = find_requests(request.GET)
    except ValidationError as error:
        context.update(filters=request.GET, registry_error=error.messages[0])
        status = 400
    else:
        offset, limit, count = page["offset"], page["limit"], page["count"]
        end = offset + len(page["results"])
        if offset:
            previous = min(max(0, offset - limit), max(0, (count - 1) // limit * limit))
            page["previous_url"] = registry_link(request.GET, offset=previous)
        if end < count:
            page["next_url"] = registry_link(request.GET, offset=end)
        context.update(page=page, filters=page["filters"], end=end)

    fragment = request.headers.get("HX-Request") == "true" and not request.headers.get("HX-History-Restore-Request")
    if fragment:
        return render(request, "workwear/registry_results.html", context, status=status)
    context.update(
        organizations=Organization.objects.all(),
        statuses=RequestStatus.choices,
        latest_import=latest_import(),
    )
    return render(request, "workwear/registry.html", context, status=status)


@login_required
@permission_required(("workwear.view_request", "workwear.add_request"), raise_exception=True)
@require_http_methods(["GET", "POST"])
@never_cache
def create(request):
    form = CreateRequestForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            draft = services.create_request(organization_id=form.cleaned_data["organization_id"].pk, actor=request.user)
        except ValidationError as error:
            form.add_error("organization_id", error)
        else:
            return redirect(reverse("workwear_page:index", query={"request": draft.pk}))
    return render(request, "workwear/create.html", {"form": form})
