"""Маршруты общей оболочки и рабочих приложений."""

from django.contrib import admin
from django.urls import include, path

from tasks import document_views

from . import workspace

urlpatterns = [
    path("", workspace.home, name="home"),
    path("admin/", admin.site.urls),
    path("tasks/<int:pk>/documents/", document_views.pick, name="task_document_pick"),
    path("tasks/<int:pk>/documents/new/", document_views.register_original, name="task_document_register"),
    path("tasks/<int:pk>/documents/batch/", document_views.register_originals, name="task_document_register_batch"),
    path(
        "tasks/<int:pk>/documents/<int:document_id>/<str:role>/exclude/",
        document_views.detach, name="task_document_detach",
    ),
    path("documents/<int:document_id>/task/new/", document_views.register_from_document, name="document_task_register"),
    path("tasks/", include("tasks.urls")),
    path("documents/", include("documents.urls")),
    path("", include("portal.urls")),
]
