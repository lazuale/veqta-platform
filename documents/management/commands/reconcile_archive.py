from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError

from documents.models import ArchiveOperation, ArchiveState
from documents.services import recover
from documents.storage import ArchiveError


class Command(BaseCommand):
    help = "Reconcile pending archive publications and committed staging cleanup."

    def add_arguments(self, parser):
        parser.add_argument("key", type=UUID, nargs="?")

    def handle(self, *args, **options):
        key = options["key"]
        if key is not None:
            operations = [key]
        else:
            operations = ArchiveOperation.objects.filter(
                state__in=[ArchiveState.PENDING, ArchiveState.COMMITTED],
            ).order_by("created_at", "pk").values_list("pk", flat=True).iterator()
        failures = 0
        for key in operations:
            try:
                state = recover(key)
            except (OSError, ArchiveError, PermissionDenied, ValidationError, ArchiveOperation.DoesNotExist) as exc:
                self.stderr.write(f"{key}: {exc}")
                failures += 1
            else:
                self.stdout.write(f"{key}: {state}")
        if failures:
            raise CommandError(f"Unresolved archive operations: {failures}")
