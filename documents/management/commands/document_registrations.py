"""Операторский просмотр и повтор одной регистрации Documents."""

import subprocess
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from documents.models import DocumentRegistration
from documents.registration import finish_registration
from documents.storage import storage_roots


class Command(BaseCommand):
    help = "Показать незавершённые регистрации или повторить одну по UUID."

    def add_arguments(self, parser):
        parser.add_argument("--resume", type=UUID, metavar="UUID")

    def handle(self, *args, **options):
        key = options["resume"]
        if key is None:
            pending = DocumentRegistration.objects.filter(
                document__isnull=True
            ).order_by("created_at")
            count = 0
            for operation in pending.iterator():
                self.stdout.write(
                    f"{operation.pk} {operation.created_at.isoformat()} {operation.relative_path}"
                )
                count += 1
            self.stdout.write(f"Незавершённых регистраций: {count}")
            return

        try:
            archive, staging = storage_roots()
            document = finish_registration(key, archive_root=archive, staging_root=staging)
            leftover = staging / f"{key.hex}.part"
            try:
                leftover.lstat()
            except FileNotFoundError:
                pass
            else:
                raise CommandError("Документ зарегистрирован, но staging требует проверки.")
        except DocumentRegistration.DoesNotExist as error:
            raise CommandError("Регистрация не найдена.") from error
        except (
            OSError, ValueError, ValidationError, DatabaseError, subprocess.SubprocessError
        ) as error:
            raise CommandError(f"Регистрация {key} не завершена: {error}") from error
        self.stdout.write(self.style.SUCCESS(f"Регистрация {key}: документ {document.pk}"))
