"""Операторский повтор регистрации оригинала, связанной с задачей."""

import subprocess
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from config.task_documents import finish_task_original
from tasks.models import TaskDocumentRegistration


class Command(BaseCommand):
    help = "Показать незавершённые регистрации из задач или повторить одну по UUID."

    def add_arguments(self, parser):
        parser.add_argument("--resume", type=UUID, metavar="UUID")

    def handle(self, *args, **options):
        key = options["resume"]
        if key is None:
            pending = TaskDocumentRegistration.objects.filter(
                registration__document__isnull=True,
            ).order_by("registration__created_at")
            for intent in pending:
                self.stdout.write(f"{intent.pk} task={intent.task_id} role={intent.role}")
            self.stdout.write(f"Незавершённых регистраций из задач: {len(pending)}")
            return
        try:
            document = finish_task_original(key)
        except (OSError, ValueError, ValidationError, DatabaseError, subprocess.SubprocessError) as error:
            raise CommandError(f"Регистрация {key} не завершена: {error}") from error
        self.stdout.write(self.style.SUCCESS(f"Регистрация {key}: документ {document.pk}"))
