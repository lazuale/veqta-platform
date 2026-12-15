from django.urls import path

from . import views

app_name = "documents"

urlpatterns = [
    path("", views.index, name="index"),
    path("archive/", views.archive, name="archive"),
    path("trash/", views.index, {"deleted": True}, name="trash"),
    path("register/", views.register, name="register"),
    path("register/batch/", views.register_batch, name="register_batch"),
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/download/", views.download, name="download"),
    path("<int:pk>/reclassify/", views.reclassify, name="reclassify"),
    path("<int:pk>/replace/", views.replace_original, name="replace"),
    path("<int:pk>/delete/", views.lifecycle, {"kind": "deleted"}, name="delete"),
    path("<int:pk>/restore/", views.lifecycle, {"kind": "restored"}, name="restore"),
]
