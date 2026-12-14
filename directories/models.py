from typing import ClassVar

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower


class Department(models.Model):
    code = models.CharField("Код", max_length=64, unique=True)
    name = models.CharField("Наименование", max_length=255)
    is_active = models.BooleanField("Активен", default=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["name", "pk"]
        verbose_name = "Отдел"
        verbose_name_plural = "Отделы"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(code__regex=r"^[a-z][a-z0-9_]*$"), name="directories_department_code_ck"
            ),
            models.CheckConstraint(
                condition=Q(name__regex=r"\S"), name="directories_department_name_ck"
            ),
        ]

    def __str__(self):
        return self.name


class Organization(models.Model):
    name = models.CharField("Наименование", max_length=255)
    external_id = models.CharField(
        "Идентификатор 1С (orgExtId)", max_length=255, unique=True, null=True, blank=True
    )
    source_name = models.CharField(
        "Последнее название из 1С", max_length=255, blank=True, editable=False
    )
    is_active = models.BooleanField("Активна", default=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["name", "pk"]
        verbose_name = "Организация"
        verbose_name_plural = "Организации"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(name__regex=r"\S"), name="directories_organization_name_ck"
            ),
            models.CheckConstraint(
                condition=Q(external_id__isnull=True)
                | (Q(external_id__regex=r"^[^\s]+$") & Q(external_id=Lower("external_id"))),
                name="directories_organization_external_id_ck",
            ),
        ]

    def clean(self):
        super().clean()
        if self.external_id is not None:
            self.external_id = self.external_id.strip().casefold() or None

    def __str__(self):
        return self.name


class Direction(models.Model):
    code = models.CharField("Код", max_length=64, unique=True)
    name = models.CharField("Наименование", max_length=120)
    is_active = models.BooleanField("Активно", default=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["name", "pk"]
        verbose_name = "Направление"
        verbose_name_plural = "Направления"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(code__regex=r"^[a-z][a-z0-9_]*$"), name="directories_direction_code_ck"
            ),
            models.CheckConstraint(
                condition=Q(name__regex=r"\S"), name="directories_direction_name_ck"
            ),
        ]

    def __str__(self):
        return self.name
