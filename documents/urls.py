from django.urls import path

from . import views

app_name = "documents"

urlpatterns = [
    path("", views.index, name="index"),
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/correct/", views.correct, name="correct"),
    path("<int:pk>/download/", views.download, name="download"),
    path("work/<int:work_pk>/register/", views.register, name="register"),
    path("work/<int:work_pk>/originals/", views.register_originals, name="register_originals"),
    path("work/<int:work_pk>/choose/", views.index, name="choose"),
    path("work/<int:work_pk>/attach/<int:pk>/", views.attach, name="attach"),
    path(
        "work/<int:work_pk>/links/<int:link_pk>/<int:pk>/correct/",
        views.correct_link,
        name="correct_link",
    ),
    path(
        "work/<int:work_pk>/history/register/",
        views.register,
        {"historical": True},
        name="historical_register",
    ),
    path(
        "work/<int:work_pk>/history/choose/",
        views.index,
        {"historical": True},
        name="historical_choose",
    ),
    path(
        "work/<int:work_pk>/history/attach/<int:pk>/",
        views.attach,
        {"historical": True},
        name="historical_attach",
    ),
]
