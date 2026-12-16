from django.urls import path

from . import request_views, views

app_name = "work"
urlpatterns = [
    path("", views.index, name="index"),
    path("register/", views.register, name="register"),
    path("requests/", request_views.index, name="request_index"),
    path("<int:pk>/requests/register/", request_views.register, name="request_register"),
    path("<int:pk>/requests/<int:request_pk>/<slug:action_name>/", request_views.action, name="request_action"),
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/edit/", views.edit, name="edit"),
    path("<int:pk>/action/<slug:action_name>/", views.action, name="action"),
]
