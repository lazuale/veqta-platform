"""Операторский просмотр и повтор изменения классификации."""

import subprocess
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from documents.models import DocumentReclassification
from documents.reclassification import finish_reclassification


class Command(BaseCommand):
    help = "Показать незавершённые изменения классификации или повторить одно по UUID."

    def add_arguments(self, parser):
        parser.add_argument("--resume", type=UUID, metavar="UUID")

    def handle(self, *args, **options):
        key = options["resume"]
        if key is None:
            for operation in DocumentReclassification.objects.filter(completed=False).iterator():
                self.stdout.write(
                    f"{operation.pk} document={operation.document_id} applied={operation.applied} "
                    f"{operation.source_path} -> {operation.target_path}"
                )
            return
        try:
            document = finish_reclassification(key)
        except DocumentReclassification.DoesNotExist as error:
            raise CommandError("Изменение классификации не найдено.") from error
        except (OSError, ValueError, ValidationError, DatabaseError, subprocess.SubprocessError) as error:
            raise CommandError(f"Изменение {key} не завершено: {error}") from error
        self.stdout.write(self.style.SUCCESS(f"Изменение {key}: документ {document.pk}"))
