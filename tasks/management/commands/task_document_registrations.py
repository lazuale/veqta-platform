"""Операторский повтор регистрации оригинала, связанной с задачей."""

import subprocess
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from tasks.document_operations import abandon_task_original, finish_task_original
from tasks.models import TaskDocumentRegistration


class Command(BaseCommand):
    help = "Показать, повторить или прекратить незавершённую регистрацию из задачи."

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
            pending = TaskDocumentRegistration.objects.filter(
                registration__document__isnull=True, registration__abandoned_at__isnull=True,
            ).order_by("registration__created_at")
            for intent in pending:
                self.stdout.write(f"{intent.pk} task={intent.task_id} role={intent.role}")
            self.stdout.write(f"Незавершённых регистраций из задач: {len(pending)}")
            return
        try:
            if options["abandon"]:
                abandon_task_original(key, options["reason"])
                self.stdout.write(self.style.SUCCESS(f"Регистрация {key} прекращена; файлы не изменены."))
                return
            document = finish_task_original(key, require_cleanup=True)
        except (OSError, ValueError, ValidationError, DatabaseError, subprocess.SubprocessError) as error:
            raise CommandError(f"Регистрация {key}. {error}") from error
        self.stdout.write(self.style.SUCCESS(
            f"Регистрация {key}. Документ {document.pk} зафиксирован. Оригинал подтверждён, staging отсутствует."
        ))
