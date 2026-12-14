from django.contrib import admin

from .models import ArchivePolicy, DocumentType


@admin.register(DocumentType)
class DocumentTypeAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active")
    search_fields = ("code", "name")
    list_filter = ("is_active",)

    def get_readonly_fields(self, request, obj=None):
        return ("code",) if obj else ()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ArchivePolicy)
class ArchivePolicyAdmin(admin.ModelAdmin):
    list_display = ("direction", "folder", "monthly")
    search_fields = ("folder", "direction__name")

    def get_readonly_fields(self, request, obj=None):
        return ("direction", "folder") if obj else ()

    def has_delete_permission(self, request, obj=None):
        return False
