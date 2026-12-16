import os
import re
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError

from documents import batch, services
from documents.models import ArchiveBatch, ArchiveKind, ArchiveOperation, ArchiveState
from documents.storage import ArchiveError, storage_roots


class Command(BaseCommand):
    help = "Reconcile archive publications and moves. Report unknown staging entries when requested."

    def add_arguments(self, parser):
        parser.add_argument("key", type=UUID, nargs="?")
        parser.add_argument("--staging", action="store_true", help="Report staging entries without an active publication.")
        abort = parser.add_mutually_exclusive_group()
        abort.add_argument("--abort", action="store_true", help="Withdraw a pending publication or move.")
        abort.add_argument("--abort-batch", action="store_true", help="Withdraw the pending rows and release a batch.")
        parser.add_argument("--reason", default="", help="Operator reason for withdrawing an operation.")

    def handle(self, *args, **options):
        key = options["key"]
        abort, abort_batch = options["abort"], options["abort_batch"]
        reason = options["reason"].strip()
        if abort or abort_batch:
            if abort and abort_batch or key is None or options["staging"] or not reason or len(reason) > 2000:
                raise CommandError("Specify one abort mode, a UUID and a reason of 1–2000 characters.")
            try:
                if abort_batch:
                    batch.abort_pending(key, reason)
                else:
                    services.abort_pending(key, reason)
            except (OSError, ArchiveError, ValidationError, ArchiveOperation.DoesNotExist, ArchiveBatch.DoesNotExist) as exc:
                raise CommandError(f"{key}: {exc}") from exc
            self.stdout.write(f"{key}: aborted")
            return
        if reason:
            raise CommandError("--reason requires an abort mode.")
        if key is not None:
            operations = [key]
        else:
            operations = ArchiveOperation.objects.filter(
                state__in=[ArchiveState.PENDING, ArchiveState.COMMITTED],
            ).order_by("created_at", "pk").values_list("pk", flat=True).iterator()
        failures = 0
        for key in operations:
            try:
                state = services.recover(key)
            except (OSError, ArchiveError, PermissionDenied, ValidationError, ArchiveOperation.DoesNotExist) as exc:
                self.stderr.write(f"{key}: {exc}")
                failures += 1
            else:
                self.stdout.write(f"{key}: {state}")
        if options["staging"]:
            with storage_roots() as (_, staging):
                for name in sorted(os.listdir(staging)):
                    if not re.fullmatch(r"[a-f0-9]{32}", name) or not ArchiveOperation.objects.filter(
                        pk=UUID(hex=name), kind=ArchiveKind.PUBLISH,
                        state__in=[ArchiveState.PENDING, ArchiveState.COMMITTED],
                    ).exists():
                        self.stdout.write(f"Staging entry for operator review: {name!r}")
        if failures:
            raise CommandError(f"Unresolved archive operations: {failures}")
