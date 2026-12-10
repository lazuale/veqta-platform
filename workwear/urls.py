from django.urls import path

from . import api, ui_api

app_name = "workwear"
urlpatterns = [
    path("session/", api.session, name="session"),
    path("requests/", api.request_collection, name="request_collection"),
    path("requests/<int:request_id>/", api.request_detail, name="request_detail"),
    path("requests/<int:request_id>/reopen/", api.reopen, name="reopen"),
    path("ui/metadata/", ui_api.metadata, name="ui_metadata"),
    path("ui/requests/", ui_api.registry, name="ui_registry"),
    path("ui/employees/", ui_api.employees, name="ui_employees"),
    path("ui/resolve/", ui_api.resolve, name="ui_resolve"),
    path("ui/requests/<int:request_id>/events/", ui_api.events, name="ui_events"),
    path("ui/requests/<int:request_id>/sync/", ui_api.sync_request, name="ui_sync"),
    path("ui/requests/<int:request_id>/repeat-scan/", ui_api.repeat_scan, name="ui_repeat_scan"),
    path(
        "ui/requests/<int:request_id>/employees/<int:employee_id>/history/",
        ui_api.employee_history,
        name="ui_employee_history",
    ),
]
