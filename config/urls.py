"""Маршруты общей оболочки и рабочих приложений."""

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("tasks/", include("tasks.urls")),
    path("workwear/api/", include("workwear.urls")),
    path("workwear/", include("workwear.page_urls")),
    path("", include("portal.urls")),
]
