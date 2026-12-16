from django.contrib import admin

from .models import Direction, DocumentType, Operation, Organization, Site


@admin.register(Direction, Operation, Organization, Site, DocumentType)
class DirectoryAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active")
    list_filter = ("is_active",)
    search_fields = ("code", "name")

    def get_readonly_fields(self, request, obj=None):
        return ("code",) if obj is not None else ()

    def has_delete_permission(self, request, obj=None):
        return False
