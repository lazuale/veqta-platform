from calendar import monthrange

from django.contrib.auth.decorators import login_required, permission_required
from django.http import Http404, QueryDict
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.http import require_http_methods, require_safe

from directories.models import Direction

from . import control as control_queries
from . import search as search_queries
from .forms import (
    GROUPS,
    RECORD_TYPES,
    SEARCH_TABS,
    ControlDetailForm,
    ControlFilterForm,
    SearchForm,
    WorkspaceFilterForm,
)
from .workspace import workspace_page


@login_required
@require_safe
def home(request):
    data = request.GET.copy()
    data.setdefault("scope", "mine")
    form = WorkspaceFilterForm(data)
    if not form.is_valid():
        return render(request, "portal/workspace.html", {"form": form}, status=400)
    filters = form.cleaned_data
    params = QueryDict(mutable=True)
    for name in ("scope", "group", "kind"):
        if filters[name]:
            params[name] = filters[name]
    if filters["direction"]:
        params["direction"] = filters["direction"].pk
    if filters["scope"] == "department" and filters["unassigned"]:
        params["unassigned"] = "on"

    def location(**changes):
        values = {**params.dict(), **changes}
        return reverse("home", query={key: value for key, value in values.items() if value})

    current = params.copy()
    if page_number := request.GET.get("page"):
        current["page"] = page_number
    page, counts, totals, today = workspace_page(
        request.user,
        filters,
        timezone.now(),
        page_number,
        current.urlencode(),
    )
    return render(
        request,
        "portal/workspace.html",
        {
            "form": form,
            "page": page,
            "params": params.urlencode(),
            "today": today,
            "scope": filters["scope"],
            "modes": [
                (
                    key,
                    label,
                    location(
                        scope=key,
                        unassigned=params.get("unassigned") if key == "department" else "",
                    ),
                )
                for key, label in form.fields["scope"].choices
            ],
            "groups": [
                {"key": key, "label": label, "count": counts[key], "url": location(group=key)}
                for key, label in GROUPS.items()
            ],
            "active_group": filters["group"],
            "all_groups": location(group=""),
            "totals": [(label, totals[key]) for key, label in RECORD_TYPES.items()],
            "total": sum(totals.values()),
        },
    )


@login_required
@require_safe
def account(request):
    return render(request, "portal/home.html")


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def search(request):
    batch = request.method == "POST"
    data = (request.POST if batch else request.GET).copy()
    if not batch:
        data.pop("identifiers", None)
    if batch and "change_tab" in data:
        data["tab"] = data["change_tab"]
    form = SearchForm(data)
    page, report, return_params = None, [], ""
    path = reverse("search")
    valid = form.is_valid()
    if valid and any(value for key, value in form.cleaned_data.items() if key != "tab"):
        params = QueryDict(mutable=True)
        for key in form.fields:
            if key not in ("identifiers", "batch_only") and form.cleaned_data[key]:
                params[key] = data[key]
        current = params.copy()
        if number := data.get("page"):
            current["page"] = number
        return_params = params.urlencode()
        page, report = search_queries.results(
            form.cleaned_data,
            number,
            None if batch else current.urlencode(),
            form.cleaned_data["batch_only"] if batch else "",
        )
    tabs = []
    for key, label in SEARCH_TABS.items():
        query = QueryDict(return_params, mutable=True)
        query["tab"] = key
        tabs.append((key, label, reverse("search", query=query)))
    matched = sum(bool(row["work"] or row["document"]) for row in report)
    return render(
        request,
        "portal/search.html",
        {
            "form": form,
            "page": page,
            "report": report,
            "batch": batch,
            "tab": data.get("tab", ""),
            "tabs": tabs,
            "params": return_params,
            "search_path": path,
            "search_q": form["q"].value(),
            "batch_only": form.cleaned_data.get("batch_only", "") if valid and batch else "",
            "matched": matched,
            "unmatched": len(report) - matched,
        },
        status=200 if valid else 400,
    )


def control_input(request, form_class):
    now = timezone.now()
    zone = timezone.get_default_timezone()
    today = timezone.localdate(now, zone)
    data = request.GET.copy()
    data.setdefault("start", today.replace(day=1).isoformat())
    data.setdefault("end", today.replace(day=monthrange(today.year, today.month)[1]).isoformat())
    return form_class(data), now, today, zone


def control_params(request, form):
    params = {
        name: form[name].value() for name in ControlFilterForm.base_fields if form[name].value()
    }
    if page := request.GET.get("assignees"):
        params["assignees"] = page
    return params


@login_required
@permission_required("work.manage_work", raise_exception=True)
@require_safe
def control(request):
    form, now, today, zone = control_input(request, ControlFilterForm)
    context = {"form": form, "now": now}
    if not form.is_valid():
        return render(request, "portal/control.html", context, status=400)
    params = control_params(request, form)
    context.update(
        control_queries.summary(
            form.cleaned_data,
            now,
            today,
            zone,
            params,
            form.assignees,
            request.GET.get("assignees"),
        )
    )
    context["params"] = urlencode(
        {key: value for key, value in params.items() if key != "assignees"}
    )
    return render(request, "portal/control.html", context)


@login_required
@permission_required("work.manage_work", raise_exception=True)
@require_safe
def control_facts(request):
    metric = request.GET.get("metric")
    if (
        metric not in control_queries.CURRENT_LABELS
        and metric not in control_queries.MOVEMENT_LABELS
    ):
        raise Http404
    form, now, today, zone = control_input(request, ControlDetailForm)
    if not form.is_valid():
        return render(request, "portal/control.html", {"form": form, "now": now}, status=400)
    params = control_params(request, form)
    details = {**params, "metric": metric}
    for key in ("by_direction", "by_assignee"):
        if form.cleaned_data[key] is not None:
            details[key] = form.cleaned_data[key]
    facts_query = urlencode(details)
    current = urlencode({**details, "page": request.GET.get("page", "1")})
    title, kind, page = control_queries.fact_page(
        metric, form.cleaned_data, now, today, zone, request.GET.get("page"), current
    )
    data = form.cleaned_data
    direction = data["direction"]
    if data["by_direction"] is not None:
        direction = (
            Direction.objects.filter(pk=data["by_direction"]).values_list("name", flat=True).first()
        )
    assignee_id = data["by_assignee"] if data["by_assignee"] is not None else data["assignee"]
    assignee = form.assignees.get(int(assignee_id)) if assignee_id != "" else None
    return render(
        request,
        "portal/control_facts.html",
        {
            "form": form,
            "title": title,
            "kind": kind,
            "page": page,
            "scope": "department",
            "summary_url": reverse("control", query=params),
            "params": facts_query,
            "start": data["start"],
            "end": data["end"],
            "direction": direction,
            "organization": data["organization"],
            "site": data["site"],
            "assignee": assignee,
        },
    )
