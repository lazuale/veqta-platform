from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import AdminUserCreationForm, UserChangeForm

from .models import User


class AccountCreationForm(AdminUserCreationForm):
    class Meta(AdminUserCreationForm.Meta):
        model = User


class AccountChangeForm(UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = User


@admin.register(User)
class AccountAdmin(UserAdmin):
    form = AccountChangeForm
    add_form = AccountCreationForm
    fieldsets = (*UserAdmin.fieldsets, ("Принадлежность", {"fields": ("department",)}))
    add_fieldsets = (*UserAdmin.add_fieldsets, ("Принадлежность", {"fields": ("department",)}))
    list_display = (*UserAdmin.list_display, "department", "is_active")
    list_filter = (*UserAdmin.list_filter, "department")
    list_select_related = ("department",)

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False
