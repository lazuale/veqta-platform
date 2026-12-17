import os
import re
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from documents import services, storage
from documents.models import ArchiveOperation, ArchiveState


class Command(BaseCommand):
    help = "Inspect archive attempts; explicitly abort pending or clean published staging."

    def add_arguments(self, parser):
        parser.add_argument("key", type=UUID, nargs="?")
        parser.add_argument("--staging", action="store_true", help="Report staging residues.")
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument("--abort", action="store_true")
        actions.add_argument("--cleanup", action="store_true")
        parser.add_argument("--reason", default="")

    def handle(self, *args, **options):
        key, reason = options["key"], options["reason"].strip()
        abort, cleanup = options["abort"], options["cleanup"]
        if (abort or cleanup) and (key is None or options["staging"]):
            raise CommandError("Specify a single UUID for an explicit action.")
        if (abort and not 0 < len(reason) <= 2000) or (reason and not abort):
            raise CommandError("Specify a reason of 1–2000 characters only for --abort.")
        try:
            if abort:
                self.stdout.write(f"{key}: {services.abort_pending(key, reason)}")
            elif cleanup:
                services.cleanup_published(key)
                self.stdout.write(f"{key}: staging checked")
            elif key:
                with services.operation_lock(key):
                    operation = ArchiveOperation.objects.get(pk=key)
                    with storage.storage_roots() as (archive, staging):
                        target, staged = storage.inspect_attempt(archive, staging, operation)
                    if (
                        (operation.state == ArchiveState.PENDING and target and not staged)
                        or (operation.state == ArchiveState.PUBLISHED and not target)
                        or (operation.state == ArchiveState.ABORTED and target)
                    ):
                        raise storage.ArchiveError(
                            "File state needs manual review; no changes made."
                        )
                    self.stdout.write(
                        f"{key}: {operation.state}, target={target}, staging={staged}"
                    )
            else:
                for operation in ArchiveOperation.objects.filter(
                    state=ArchiveState.PENDING
                ).order_by("created_at"):
                    self.stdout.write(f"{operation.pk}: pending")
            if options["staging"]:
                with storage.storage_roots() as (_, staging):
                    for name in sorted(os.listdir(staging)):
                        state = None
                        if re.fullmatch(r"[a-f0-9]{32}", name):
                            state = (
                                ArchiveOperation.objects.filter(pk=UUID(hex=name))
                                .values_list("state", flat=True)
                                .first()
                            )
                        self.stdout.write(
                            f"Staging entry for operator review: {name!r} ({state or 'unknown'})"
                        )
        except (
            OSError,
            storage.ArchiveError,
            ValidationError,
            ArchiveOperation.DoesNotExist,
        ) as exc:
            raise CommandError(f"{key or 'archive'}: {exc}") from exc
