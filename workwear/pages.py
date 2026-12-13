"""Страницы Workwear используют те же выборки и операции, что и API."""

from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.http import Http404, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import json_script
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from django.views.decorators.vary import vary_on_headers

from . import services
from .composition import CompositionJSONEncoder, composition_state
from .eligibility import latest_import
from .employee_queries import find_employees, resolve_employees
from .forms import BulkLookupForm, CreateRequestForm
from .limits import MAX_ITEMS_PER_MEMBER, MAX_REPEAT_PAIRS, MAX_REQUEST_MEMBERS
from .models import RequestStatus
from .queries import (
    find_draft_request,
    find_employee_history,
    find_events,
    find_request_page,
    find_requests,
)
from .reference_queries import find_organizations, find_workwear_catalog

REGISTRY_FILTERS = (
    "q",
    "organization_id",
    "status",
    "date_basis",
    "date_from",
    "date_to",
    "sort",
    "offset",
    "limit",
)
MEMBERS_PER_PAGE = 40


def registry_link(params, **updates):
    values = {name: params[name] for name in REGISTRY_FILTERS if name in params}
    for key, value in updates.items():
        values[key] = value
    return reverse("workwear_page:index", query=values)


def _draft_or_404(request_id):
    try:
        return find_draft_request(request_id)
    except ObjectDoesNotExist as error:
        raise Http404 from error


@login_required
@permission_required("workwear.view_request", raise_exception=True)
@require_safe
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
def index(request):
    request_number = request.GET.get("request")
    if request_number:
        if not request_number.isascii() or not request_number.isdigit() or len(request_number) > 19:
            raise Http404
        return redirect("workwear_page:detail", request_id=int(request_number))

    context = {}
    status = 200
    canonical_url = None
    fragment = request.headers.get("HX-Request") == "true" and not request.headers.get(
        "HX-History-Restore-Request"
    )
    try:
        page = find_requests(request.GET, clamp_offset=True)
    except ValidationError as error:
        context.update(filters=request.GET, registry_error=error.messages[0])
        status = 400
    else:
        offset, limit, count = page["offset"], page["limit"], page["count"]
        end = offset + len(page["results"])
        if offset != page["requested_offset"]:
            canonical_url = registry_link(request.GET, offset=offset)
            if not fragment:
                return redirect(canonical_url)
        if offset:
            previous = min(max(0, offset - limit), max(0, (count - 1) // limit * limit))
            page["previous_url"] = registry_link(request.GET, offset=previous)
        if end < count:
            page["next_url"] = registry_link(request.GET, offset=end)
        context.update(page=page, filters=page["filters"], end=end)

    context["registry_query"] = (canonical_url or registry_link(request.GET)).partition("?")[2]
    if fragment:
        response = render(request, "workwear/registry_results.html", context, status=status)
        if canonical_url:
            response["HX-Push-Url"] = canonical_url
        return response
    context.update(
        organizations=find_organizations(),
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
            draft = services.create_request(
                organization_id=form.cleaned_data["organization_id"].pk, actor=request.user
            )
        except ValidationError as error:
            form.add_error("organization_id", error)
        else:
            return redirect("workwear_page:detail", request_id=draft.pk)
    return render(
        request,
        "workwear/create.html",
        {
            "form": form,
            "has_organizations": form.fields["organization_id"].queryset.exists(),
        },
    )


@login_required
@permission_required("workwear.view_request", raise_exception=True)
@require_safe
@never_cache
def detail(request, request_id):
    can_change = request.user.has_perm("workwear.change_request")
    try:
        record, page = find_request_page(
            request_id,
            request.GET.get("page"),
            page_size=MEMBERS_PER_PAGE,
            can_change=can_change,
        )
    except ObjectDoesNotExist as error:
        raise Http404 from error
    status = RequestStatus(record["status"])
    editable = status == RequestStatus.DRAFT and can_change
    can_pick = editable and request.user.has_perm("workwear.view_employee")
    can_assign = can_pick and request.user.has_perm("workwear.view_workwearitem")
    catalog = find_workwear_catalog() if can_assign else []
    query = QueryDict(request.GET.get("registry", ""))
    state = {
        **composition_state(record["members"] if editable else page.object_list),
        "version": record["version"],
        "catalog": catalog,
        "limit_members": MAX_REQUEST_MEMBERS,
        "limit_assignments": MAX_ITEMS_PER_MEMBER,
        "limit_repeat_pairs": MAX_REPEAT_PAIRS,
        "page_size": MEMBERS_PER_PAGE,
    }
    context = {
        "record": record,
        "status_label": status.label,
        "editable": editable,
        "can_pick": can_pick,
        "can_assign": can_assign,
        "can_check_repeats": status != RequestStatus.HISTORICAL
        and request.user.has_perm("workwear.view_employee"),
        "catalog": catalog,
        "active_catalog": any(item["is_active"] for item in catalog),
        "page": page,
        "registry_url": registry_link(query),
        "registry_query": query.urlencode(),
        "state_script": json_script(state, "request-state", encoder=CompositionJSONEncoder),
        "latest_import": latest_import() if can_pick else None,
    }
    return render(request, "workwear/detail.html", context)


@login_required
@permission_required(
    ("workwear.view_request", "workwear.change_request", "workwear.view_employee"),
    raise_exception=True,
)
@require_safe
@never_cache
def employees(request, request_id):
    draft = _draft_or_404(request_id)
    params = request.GET
    context = {"q": params.get("q", "").strip()}
    try:
        page = find_employees(params, organization_id=draft.organization_id)
    except ValidationError as error:
        return render(
            request,
            "workwear/employee_results.html",
            context | {"error": error.messages[0]},
            status=400,
        )
    offset, limit = page["offset"], page["limit"]
    url = "workwear_page:employees"
    if offset:
        page["previous_url"] = reverse(
            url,
            args=[request_id],
            query={"q": context["q"], "limit": limit, "offset": max(0, offset - limit)},
        )
    if page["has_more"]:
        page["next_url"] = reverse(
            url,
            args=[request_id],
            query={"q": context["q"], "limit": limit, "offset": offset + limit},
        )
    return render(request, "workwear/employee_results.html", context | {"page": page})


@login_required
@permission_required(
    ("workwear.view_request", "workwear.change_request", "workwear.view_employee"),
    raise_exception=True,
)
@require_POST
@never_cache
def bulk_lookup(request, request_id):
    draft = _draft_or_404(request_id)
    form = BulkLookupForm(request.POST)
    template = "workwear/bulk_results.html"
    if not form.is_valid():
        return render(
            request, template, {"error": "Проверьте длину списка и повторите подбор."}, status=400
        )
    obj = {
        "organization_id": draft.organization_id,
        "request_id": draft.pk,
        "lines": [line.strip() for line in form.cleaned_data["lines"].splitlines() if line.strip()],
    }
    if "present_employee_ids" in request.POST:
        obj["present_employee_ids"] = form.cleaned_data["present_employee_ids"]
    try:
        result = resolve_employees(obj, max_lines=MAX_REQUEST_MEMBERS)
    except ValidationError as error:
        return render(request, template, {"error": error.messages[0]}, status=400)
    return render(request, template, {"rows": result["results"]})


@login_required
@permission_required(("workwear.view_request", "workwear.view_workwearevent"), raise_exception=True)
@require_safe
@never_cache
def events(request, request_id):
    template = "workwear/events.html"
    try:
        page = find_events(request.GET, request_id, default_limit=25)
    except ObjectDoesNotExist as error:
        raise Http404 from error
    except ValidationError as error:
        return render(request, template, {"error": error.messages[0]}, status=400)
    offset, limit = page["offset"], page["limit"]
    url = "workwear_page:events"
    if offset:
        page["previous_url"] = reverse(
            url, args=[request_id], query={"limit": limit, "offset": max(0, offset - limit)}
        )
    if page["has_more"]:
        page["next_url"] = reverse(
            url, args=[request_id], query={"limit": limit, "offset": offset + limit}
        )
    return render(request, template, {"page": page})


@login_required
@permission_required(("workwear.view_request", "workwear.view_workwearevent"), raise_exception=True)
@require_safe
@never_cache
def employee_history(request, request_id, employee_id):
    try:
        rows = find_employee_history(request_id, employee_id)
    except ObjectDoesNotExist as error:
        raise Http404 from error
    return render(request, "workwear/employee_history.html", {"rows": rows})
