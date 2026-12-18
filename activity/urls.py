from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

app_name = "activity"
urlpatterns = [
    path(
        "login/",
        auth_views.LoginView.as_view(template_name="activity/login.html"),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("", views.registry, name="home"),
    path("registry/<str:kind>/", views.registry, name="registry"),
    path("card/<str:kind>/<int:pk>/", views.card, name="card"),
    path("card/<str:kind>/<int:pk>/<str:name>/", views.collection, name="collection"),
    path("catalog/<str:kind>/", views.selector, name="selector"),
    path("search/<str:kind>/", views.search_page, name="search"),
    path("control/<str:kind>/", views.control, name="control"),
    path("command/<int:op>/<int:pk>/", views.command, name="command"),
    path("reconcile/<int:op>/<int:pk>/", views.reconcile, name="reconcile"),
    path("original/<int:pk>/", views.original, name="original"),
]
