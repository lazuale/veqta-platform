from django.urls import path

from . import pages

app_name = "workwear_page"
urlpatterns = [
    path("", pages.index, name="index"),
    path("requests/new/", pages.create, name="create"),
]
