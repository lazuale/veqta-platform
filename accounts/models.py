from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models


class User(AbstractUser):
    department = models.ForeignKey(
        "directories.Department",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Отдел",
    )

    def clean(self):
        super().clean()
        if (
            self.department_id
            and not self.department.is_active
            and not type(self).objects.filter(pk=self.pk, department_id=self.department_id).exists()
        ):
            raise ValidationError({"department": "Нельзя назначить неактивный отдел."})
