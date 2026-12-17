from django.db.models import Q
from django.http import Http404, QueryDict
from django.urls import reverse


def selected_id(value):
    if not value.isascii() or not value.isdigit() or len(value) > 19 or int(value) >= 2**63:
        raise Http404
    return int(value)


def before_fact(queryset, fact):
    return queryset.filter(
        Q(recorded_at__gt=fact.recorded_at) | Q(recorded_at=fact.recorded_at, pk__gt=fact.pk)
    )


def search_return(request):
    if "search" in request.GET:
        return reverse("search", query=QueryDict(request.GET["search"]))
    return None


def control_return(request):
    if "control" in request.GET:
        return reverse("control_facts", query=QueryDict(request.GET["control"]))
    return None


def request_location(work_id, request_id, *, query=None, contact=None):
    return reverse(
        "work:detail",
        args=[work_id],
        query={**(query or {}), "request": request_id},
        fragment=f"contact-{contact}" if contact else f"request-{request_id}",
    )
