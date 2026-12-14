"""Операторский просмотр и повтор одной регистрации Documents."""

import subprocess
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from documents.models import DocumentRegistration
from documents.registration import finish_registration


def storage_roots():
    root = settings.DOCUMENTS_ROOT
    archive = root / "archive"
    staging = root / "staging"
    for path in (root, archive, staging):
        if path.resolve(strict=True) != path or not path.is_dir():
            raise ValueError(f"Недопустимый каталог Documents: {path}")
        mounts = subprocess.check_output(
            ["/usr/bin/findmnt", "-n", "-T", str(path), "-o", "TARGET,FSTYPE"],
            text=True, timeout=10,
        ).splitlines()
        if not mounts or mounts[-1].split() != ["/mnt/analytics", "cifs"]:
            raise ValueError(f"Каталог не находится на штатном CIFS: {path}")
    if archive.stat().st_dev != staging.stat().st_dev:
        raise ValueError("Архив и staging должны находиться на одном ресурсе.")
    return archive, staging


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
