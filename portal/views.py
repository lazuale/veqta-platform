from django.contrib.auth.decorators import login_required
from django.http import QueryDict
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from .forms import GROUPS, RECORD_TYPES, WorkspaceFilterForm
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
