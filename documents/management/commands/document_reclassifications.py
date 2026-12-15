"""Операторский просмотр и повтор перемещений оригиналов."""

import subprocess
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from documents.models import DocumentMovement
from documents.reclassification import abandon_movement, finish_reclassification


class Command(BaseCommand):
    help = "Показать или повторить перемещение; прекратить неприменённое перемещение."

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
            for operation in DocumentMovement.objects.filter(completed=False).iterator():
                self.stdout.write(
                    f"{operation.pk} kind={operation.kind} document={operation.document_id} applied={operation.applied} "
                    f"{operation.source_path} -> {operation.target_path}"
                )
            return
        try:
            if options["abandon"]:
                abandon_movement(key, options["reason"])
                self.stdout.write(self.style.SUCCESS(f"Перемещение {key} прекращено; исходный оригинал сохранён."))
                return
            document = finish_reclassification(key)
        except DocumentMovement.DoesNotExist as error:
            raise CommandError("Перемещение оригинала не найдено.") from error
        except (OSError, ValueError, ValidationError, DatabaseError, subprocess.SubprocessError) as error:
            raise CommandError(f"Перемещение {key}. {error}") from error
        self.stdout.write(self.style.SUCCESS(
            f"Перемещение {key}. Изменение документа {document.pk} зафиксировано. Очистка завершена."
        ))
