"""Маршруты общей оболочки и рабочих приложений."""

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("tasks/", include("tasks.urls")),
    path("documents/", include("documents.urls")),
    path("", include("portal.urls")),
]
