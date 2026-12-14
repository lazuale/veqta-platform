"""Маршруты общей оболочки и рабочих приложений."""

from django.contrib import admin
from django.urls import include, path

from . import task_documents, workspace

urlpatterns = [
    path("", workspace.home, name="home"),
    path("admin/", admin.site.urls),
    path("tasks/<int:pk>/documents/", task_documents.pick, name="task_document_pick"),
    path("tasks/<int:pk>/documents/new/", task_documents.register_original, name="task_document_register"),
    path("tasks/<int:pk>/documents/batch/", task_documents.register_originals, name="task_document_register_batch"),
    path(
        "tasks/<int:pk>/documents/<int:document_id>/<str:role>/exclude/",
        task_documents.detach, name="task_document_detach",
    ),
    path("tasks/", include("tasks.urls")),
    path("documents/", include("documents.urls")),
    path("", include("portal.urls")),
]
