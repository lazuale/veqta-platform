from django.db import models
from django.db.models import Q


class Direction(models.Model):
    name = models.CharField("Наименование", max_length=120)

    class Meta:
        ordering = ["name"]
        verbose_name = "Направление"
        verbose_name_plural = "Направления"
        constraints = [
            models.UniqueConstraint(fields=["name"], name="directories_direction_name_unique"),
            models.CheckConstraint(
                condition=Q(name__regex=r"\S"), name="directories_direction_name_present"
            ),
        ]

    def __str__(self):
        return self.name
