from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.core.exceptions import TooManyFieldsSent
from django.http import HttpResponseBadRequest
from django.urls import include, path, reverse_lazy
from django.views.defaults import bad_request

from portal.forms import AccountPasswordForm, LoginForm
from portal.views import account, control, control_facts, home, search

urlpatterns = [
    path("", home, name="home"),
    path("search/", search, name="search"),
    path("control/", control, name="control"),
    path("control/facts/", control_facts, name="control_facts"),
    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="portal/login.html", authentication_form=LoginForm
        ),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("account/", account, name="account"),
    path(
        "account/password/",
        auth_views.PasswordChangeView.as_view(
            template_name="portal/password.html",
            form_class=AccountPasswordForm,
            success_url=reverse_lazy("password_done"),
        ),
        name="password_change",
    ),
    path(
        "account/password/done/",
        auth_views.PasswordChangeDoneView.as_view(template_name="portal/password_done.html"),
        name="password_done",
    ),
    path("work/", include("work.urls")),
    path("archive/", include("documents.urls")),
    path("admin/", admin.site.urls),
]


def handler400(request, exception):
    if isinstance(exception, TooManyFieldsSent):
        return HttpResponseBadRequest(
            "Превышен технический лимит числа полей запроса. Вернитесь к форме и уменьшите выбранный состав.",
            content_type="text/plain; charset=utf-8",
        )
    return bad_request(request, exception)
