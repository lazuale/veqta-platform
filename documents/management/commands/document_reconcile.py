"""Операторская сверка архива и staging, без изменения файлов или БД."""

import os
import stat
import subprocess

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from documents.models import Document, DocumentMovement, DocumentRegistration
from documents.storage import StagedFile, storage_roots, trash_root, verify_original
from documents.validators import validate_archive_path


class Command(BaseCommand):
    help = "Сверить метаданные с SMB; --hash дополнительно проверяет SHA-256."

    def add_arguments(self, parser):
        parser.add_argument("--hash", action="store_true", help="Прочитать и проверить все оригиналы.")

    def handle(self, *args, **options):
        self.issues = 0
        self.check_hash = options["hash"]
        self.stdout.write("Сверка только для чтения; для точного результата исключите запись в архив.")
        try:
            archive, staging = storage_roots()
            trash = trash_root(archive)
            documents = list(Document.objects.values(
                "id", "relative_path", "size_bytes", "sha256", "is_deleted",
            ).iterator())
            operations = list(DocumentRegistration.objects.values(
                "id", "relative_path", "payload", "document_id", "abandoned_at"
            ).iterator())
            archive_files = self.inventory(archive, nested=True)
            staged_files = self.inventory(staging, nested=False)
            trash_files = self.inventory(trash, nested=False)
            roots = {False: archive, True: trash}
            inventories = {False: archive_files, True: trash_files}
            expected = {False: set(), True: set()}
            expected_archive = expected[False]
            expected_staging = set()
            for row in documents:
                deleted, relative = row["is_deleted"], row["relative_path"]
                expected[deleted].add(relative)
                self.check_file(roots[deleted], relative, inventories[deleted], row, required=True)
            for operation in operations:
                relative = operation["relative_path"]
                key = str(operation["id"])
                name = f'{operation["id"].hex}.part'
                if operation["abandoned_at"] is not None:
                    # Прекращённое намерение не резервирует путь и не
                    # скрывает повторно появившийся бесхозный файл.
                    continue
                expected_staging.add(name)
                if operation["document_id"] is not None:
                    if name in staged_files:
                        self.issue("COMPLETED_STAGING", f"{key} {name}")
                    continue
                expected_archive.add(relative)
                self.issue("PENDING", f"{key} {relative}")
                payload = operation["payload"]
                if not isinstance(payload, dict) or not {
                    "size_bytes", "sha256",
                } <= payload.keys():
                    self.issue("INVALID_INTENT", key)
                    continue
                self.check_file(staging, name, staged_files, payload, required=True)
                self.check_file(archive, relative, archive_files, payload, required=False)
                if relative in archive_files and name in staged_files and not os.path.samestat(
                    archive_files[relative], staged_files[name]
                ):
                    self.issue("PENDING_CONFLICT", f"{key} {relative}")
            for operation in DocumentMovement.objects.filter(
                completed=False
            ).select_related("document").iterator():
                source, target = operation.source_path, operation.target_path
                source_deleted, target_deleted = operation.source_deleted, operation.target_deleted
                expected[source_deleted].add(source)
                expected[target_deleted].add(target)
                code = "RECLASSIFICATION" if operation.kind == DocumentMovement.Kind.RECLASSIFIED else "MOVEMENT"
                self.issue(f"{code}_PENDING", str(operation.pk))
                metadata = {
                    "size_bytes": operation.document.size_bytes,
                    "sha256": operation.document.sha256,
                }
                sources, targets = inventories[source_deleted], inventories[target_deleted]
                self.check_file(roots[source_deleted], source, sources, metadata, required=not operation.applied)
                self.check_file(roots[target_deleted], target, targets, metadata, required=operation.applied)
                if source in sources and target in targets and not os.path.samestat(
                    sources[source], targets[target],
                ):
                    self.issue(f"{code}_CONFLICT", str(operation.pk))
            for relative in sorted(archive_files.keys() - expected_archive):
                self.issue("UNTRACKED_ARCHIVE", relative)
            for relative in sorted(trash_files.keys() - expected[True]):
                self.issue("UNTRACKED_TRASH", relative)
            for name in sorted(staged_files.keys() - expected_staging):
                self.issue("UNTRACKED_STAGING", name)
            self.stdout.write(
                f"Документов: {len(documents)}; операций: {len(operations)}; "
                f"файлов архива: {len(archive_files)}; удалённых: {len(trash_files)}; "
                f"staging: {len(staged_files)}; "
                f"отклонений: {self.issues}"
            )
        except (OSError, ValueError, ValidationError, DatabaseError, subprocess.SubprocessError) as error:
            raise CommandError(f"Сверка не завершена: {error}") from error
        if self.issues:
            raise CommandError("Сверка выявила отклонения; никаких изменений не выполнено.")
        self.stdout.write(self.style.SUCCESS("DOCUMENT RECONCILE: PASS"))

    def issue(self, code, name):
        self.issues += 1
        self.stdout.write(f"{code}: {name}")

    def inventory(self, root, *, nested):
        files = {}
        device = root.stat().st_dev
        directories = [root]
        while directories:
            directory = directories.pop()
            for path in directory.iterdir():
                relative = path.relative_to(root).as_posix()
                info = path.stat(follow_symlinks=False)
                if info.st_dev != device:
                    self.issue("FOREIGN_DEVICE", relative)
                elif nested and stat.S_ISDIR(info.st_mode):
                    directories.append(path)
                elif stat.S_ISREG(info.st_mode):
                    files[relative] = info
                else:
                    self.issue("UNEXPECTED_ENTRY", f"{root.name}/{relative}")
        return files

    def check_file(self, root, relative, files, metadata, *, required):
        try:
            validate_archive_path(relative)
        except ValidationError:
            self.issue("INVALID_PATH", relative)
            return
        if relative not in files:
            if required:
                self.issue("MISSING", f"{root.name}/{relative}")
            return
        info = files[relative]
        if info.st_size != metadata["size_bytes"]:
            self.issue("SIZE_MISMATCH", f"{root.name}/{relative}")
        elif self.check_hash:
            path = root / relative
            if path.resolve(strict=True) != path:
                self.issue("UNEXPECTED_ENTRY", f"{root.name}/{relative}")
                return
            try:
                verify_original(path, StagedFile(path, metadata["size_bytes"], metadata["sha256"]))
            except OSError:
                self.issue("HASH_OR_READ_FAILURE", f"{root.name}/{relative}")
