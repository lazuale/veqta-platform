"""Конечные маршруты базового HTTP-контракта заявок Workwear."""

from django.http import JsonResponse
from django.middleware.csrf import get_token

from . import services
from .composition import CompositionJSONEncoder, composition_state
from .http import endpoint, payload, positive_int, require_permission, respond, version
from .queries import find_request, find_request_composition


def as_request(req):
    return {
        "id": req.pk,
        "organization_id": req.organization_id,
        "snapshot_organization_name": req.snapshot_organization_name,
        "status": req.status,
        "version": req.version,
        "created_at": req.created_at.isoformat(),
        "historical_date": req.historical_date.isoformat() if req.historical_date else None,
        "completed_at": req.completed_at.isoformat() if req.completed_at else None,
        "created_by_id": req.created_by_id,
        "completed_by_id": req.completed_by_id,
    }


@endpoint("GET")
def session(request):
    return respond({"csrf_token": get_token(request), "username": request.user.get_username()})


@endpoint("POST")
def request_collection(request):
    obj = payload(request, "organization_id")
    req = services.create_request(
        organization_id=positive_int(obj["organization_id"], "organization_id"), actor=request.user
    )
    return respond({"request": as_request(req)}, 201)


@endpoint("GET", "DELETE")
def request_detail(request, request_id):
    if request.method == "DELETE":
        obj = payload(request, "expected_version")
        services.delete_draft(
            request_id=request_id, actor=request.user, expected_version=version(obj)
        )
        return respond({"deleted": True})
    require_permission(request, "view_request")
    if request.GET.get("view") == "composition":
        result = find_request_composition(request_id)
        return JsonResponse(
            {"version": result["version"], **composition_state(result["members"])},
            encoder=CompositionJSONEncoder,
        )
    result = find_request(request_id)
    for field in ("created_at", "historical_date", "completed_at"):
        moment = result[field]
        result[field] = moment.isoformat() if moment else None
    return respond({"request": result})


@endpoint("POST")
def reopen(request, request_id):
    obj = payload(request, "expected_version", optional_fields=("reason",))
    req = services.reopen_request(
        request_id=request_id,
        actor=request.user,
        expected_version=version(obj),
        reason=obj.get("reason", ""),
    )
    return respond({"request": as_request(req)})
