from django.contrib import admin

from .models import Department, Direction, Organization


@admin.register(Department, Direction)
class ClassifiedDirectoryAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active")
    search_fields = ("code", "name")
    list_filter = ("is_active",)

    def get_readonly_fields(self, request, obj=None):
        return ("code",) if obj else ()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "external_id", "is_active")
    search_fields = ("name", "external_id", "source_name")
    list_filter = ("is_active",)

    def get_readonly_fields(self, request, obj=None):
        return ("source_name", "external_id") if obj and obj.external_id else ("source_name",)

    def has_delete_permission(self, request, obj=None):
        return False
