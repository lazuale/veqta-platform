from django.urls import path

from . import notification_views, views

app_name = "tasks"

urlpatterns = [
    path("", views.index, name="index"),
    path("new/", views.register, name="register"),
    path("summary/", views.summary, name="summary"),
    path("notifications/", notification_views.index, name="notifications"),
    path("notifications/read/", notification_views.read_all, name="notifications_read_all"),
    path("notifications/<int:pk>/read/", notification_views.read, name="notification_read"),
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/edit/", views.edit, name="edit"),
    path("<int:pk>/commands/<str:kind>/", views.command, name="command"),
]
