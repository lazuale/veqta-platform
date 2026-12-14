from django.contrib import admin

from .models import Direction


@admin.register(Direction)
class DirectionAdmin(admin.ModelAdmin):
    search_fields = ("name",)
