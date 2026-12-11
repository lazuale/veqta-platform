from django.urls import path

from . import pages

app_name = "workwear_page"
urlpatterns = [
    path("", pages.index, name="index"),
    path("requests/new/", pages.create, name="create"),
    path("requests/<int:request_id>/", pages.detail, name="detail"),
    path("requests/<int:request_id>/employees/", pages.employees, name="employees"),
    path("requests/<int:request_id>/employees/lookup/", pages.bulk_lookup, name="bulk_lookup"),
    path(
        "requests/<int:request_id>/employees/<int:employee_id>/history/",
        pages.employee_history,
        name="employee_history",
    ),
    path("requests/<int:request_id>/events/", pages.events, name="events"),
]
