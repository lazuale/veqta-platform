from django.contrib.auth.decorators import login_required
from django.http import QueryDict
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from . import search as search_queries
from .forms import GROUPS, RECORD_TYPES, SEARCH_TABS, SearchForm, WorkspaceFilterForm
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
        request.user, filters, timezone.now(), page_number, current.urlencode(),
    )
    return render(request, "portal/workspace.html", {
        "form": form, "page": page, "params": params.urlencode(), "today": today, "scope": filters["scope"],
        "modes": [(key, label, location(scope=key, unassigned=params.get("unassigned") if key == "department" else ""))
                  for key, label in form.fields["scope"].choices],
        "groups": [{"key": key, "label": label, "count": counts[key], "url": location(group=key)}
                   for key, label in GROUPS.items()],
        "active_group": filters["group"], "all_groups": location(group=""),
        "totals": [(label, totals[key]) for key, label in RECORD_TYPES.items()], "total": sum(totals.values()),
    })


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
            if key != "identifiers" and form.cleaned_data[key]:
                params[key] = data[key]
        current = params.copy()
        if number := data.get("page"):
            current["page"] = number
        return_params = params.urlencode()
        page, report = search_queries.results(
            form.cleaned_data, number, None if batch else current.urlencode(), data.get("batch_only", "") if batch else "",
        )
    tabs = []
    for key, label in SEARCH_TABS.items():
        query = QueryDict(return_params, mutable=True)
        query["tab"] = key
        tabs.append((key, label, reverse("search", query=query)))
    matched = sum(bool(row["work"] or row["document"]) for row in report)
    return render(request, "portal/search.html", {
        "form": form, "page": page, "report": report, "batch": batch, "tab": data.get("tab", ""),
        "tabs": tabs, "params": return_params, "search_path": path, "search_q": form["q"].value(),
        "batch_only": data.get("batch_only", "") if batch else "",
        "matched": matched, "unmatched": len(report) - matched,
    })
