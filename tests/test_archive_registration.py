from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TransactionTestCase, override_settings

from directories.models import Direction, Organization
from documents.models import ArchivePolicy, Document, DocumentRegistration, DocumentType
from documents.registration import finish_registration, prepare_archive_registration
from documents.storage import stage_upload


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class ArchiveRegistrationTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        roots = patch(
            "documents.registration.storage_roots", return_value=(self.archive, self.staging)
        )
        roots.start()
        self.addCleanup(roots.stop)
        self.actor = get_user_model().objects.create_user(username="registrar")
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        self.org = Organization.objects.create(name="АВМ")

    def policy(self):
        return ArchivePolicy.objects.create(
            direction=self.direction, folder="02. ГСМ", monthly=True
        )

    def prepare(self):
        staged = stage_upload(self.staging, [b"synthetic original"])
        document = Document(
            title="Расход ГСМ", document_type=self.kind, direction=self.direction,
            organization_scope="organizations", document_date=date(2026, 12, 14),
            registered_by=self.actor, original_filename="source.xlsx",
            relative_path="untrusted.xlsx",
        )
        return staged, prepare_archive_registration(document, staged, [self.org.pk])

    def finish(self, operation):
        return finish_registration(
            operation.pk, archive_root=self.archive, staging_root=self.staging
        )

    def test_registration_reserves_and_publishes_without_overwrite(self):
        self.policy()
        _, first = self.prepare()
        self.assertEqual(
            first.relative_path,
            "02. ГСМ/АВМ/2026/12. Декабрь/2026-12-14 — Отчёт — Расход ГСМ.xlsx",
        )
        self.assertFalse((self.archive / first.relative_path).exists())
        self.assertFalse(Document.objects.exists())
        _, second = self.prepare()
        self.assertNotEqual(first.relative_path, second.relative_path)
        self.assertIn(second.pk.hex, second.relative_path)
        document = self.finish(first)
        self.assertEqual((self.archive / document.relative_path).read_bytes(), b"synthetic original")
        self.assertEqual(self.finish(first).pk, document.pk)
        self.finish(second)
        _, third = self.prepare()
        self.assertIn(third.pk.hex, third.relative_path)
        self.finish(third)
        self.assertEqual(Document.objects.count(), 3)

    def test_untracked_file_is_not_overwritten(self):
        self.policy()
        folder = self.archive / "02. ГСМ/АВМ/2026/12. Декабрь"
        folder.mkdir(parents=True)
        original = folder / "2026-12-14 — Отчёт — Расход ГСМ.xlsx"
        original.write_bytes(b"existing file")
        _, operation = self.prepare()
        self.assertIn(operation.pk.hex, operation.relative_path)
        self.finish(operation)
        self.assertEqual(original.read_bytes(), b"existing file")

    def test_missing_policy_or_ambiguous_organization_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.prepare()
        self.policy()
        Organization.objects.create(name="авм", is_active=False)
        with self.assertRaises(ValidationError):
            self.prepare()
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.archive.iterdir()))

    def test_policy_folder_is_unique_and_symlink_is_rejected(self):
        self.policy()
        other = Direction.objects.create(code="other", name="Другое")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ArchivePolicy.objects.create(direction=other, folder="02. гсм", monthly=False)
        (self.archive / "02. ГСМ").symlink_to(self.staging, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse((self.staging / "АВМ").exists())
