from typing import ClassVar

from django.db import models
from django.db.models import Q


class DirectoryEntry(models.Model):
    code = models.CharField("Код", max_length=64, unique=True)
    name = models.CharField("Наименование", max_length=120)
    is_active = models.BooleanField("Активно", default=True)

    class Meta:
        abstract = True
        ordering: ClassVar = ["name", "pk"]
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=Q(code__regex=r"^[a-z][a-z0-9_]*$"),
                name="%(app_label)s_%(class)s_code_ck",
            ),
            models.CheckConstraint(
                condition=Q(name__regex=r"\S"),
                name="%(app_label)s_%(class)s_name_ck",
            ),
        ]

    def __str__(self):
        return self.name


class Direction(DirectoryEntry):
    class Meta(DirectoryEntry.Meta):
        verbose_name = "Направление"
        verbose_name_plural = "Направления"


class Operation(DirectoryEntry):
    class Meta(DirectoryEntry.Meta):
        verbose_name = "Операция"
        verbose_name_plural = "Операции"


class Organization(DirectoryEntry):
    name = models.CharField("Наименование", max_length=255)
    short_name = models.CharField("Краткое наименование", max_length=120, blank=True, default="")

    class Meta(DirectoryEntry.Meta):
        verbose_name = "Организация"
        verbose_name_plural = "Организации"

    def __str__(self):
        return self.short_name or self.name


class Site(DirectoryEntry):
    name = models.CharField("Наименование", max_length=255)

    class Meta(DirectoryEntry.Meta):
        verbose_name = "Участок"
        verbose_name_plural = "Участки"


class DocumentType(DirectoryEntry):
    class Meta(DirectoryEntry.Meta):
        verbose_name = "Вид документа"
        verbose_name_plural = "Виды документов"
