"""Операторский просмотр и повтор одной регистрации Documents."""

import subprocess
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from documents.models import DocumentRegistration
from documents.registration import abandon_registration, finish_registration
from documents.storage import storage_roots


class Command(BaseCommand):
    help = "Показать, повторить или прекратить незавершённую регистрацию."

    def add_arguments(self, parser):
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument("--resume", type=UUID, metavar="UUID")
        actions.add_argument("--abandon", type=UUID, metavar="UUID")
        parser.add_argument("--reason")

    def handle(self, *args, **options):
        key = options["resume"] or options["abandon"]
        if bool(options["abandon"]) != bool(options["reason"]):
            raise CommandError("--abandon требует --reason; для --resume причина не нужна.")
        if key is None:
            pending = DocumentRegistration.objects.filter(
                document__isnull=True, abandoned_at__isnull=True,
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
            if options["abandon"]:
                abandon_registration(key, options["reason"], archive_root=archive, staging_root=staging)
                self.stdout.write(self.style.SUCCESS(f"Регистрация {key} прекращена; файлы не изменены."))
                return
            document = finish_registration(
                key, archive_root=archive, staging_root=staging, require_cleanup=True,
            )
        except DocumentRegistration.DoesNotExist as error:
            raise CommandError("Регистрация не найдена.") from error
        except (
            OSError, ValueError, ValidationError, DatabaseError, subprocess.SubprocessError
        ) as error:
            raise CommandError(f"Регистрация {key}. {error}") from error
        self.stdout.write(self.style.SUCCESS(
            f"Регистрация {key}. Документ {document.pk} зафиксирован. Оригинал подтверждён, staging отсутствует."
        ))
