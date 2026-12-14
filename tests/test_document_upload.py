from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import QuerySet
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from directories.models import Direction
from documents.forms import DEV_MAX_ORIGINAL_BYTES
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentRegistration,
    DocumentType,
)


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class DocumentUploadTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        for module in ("views", "registration"):
            guard = patch(
                f"documents.{module}.storage_roots", return_value=(self.archive, self.staging)
            )
            guard.start()
            self.addCleanup(guard.stop)
        self.actor = get_user_model().objects.create_user(username="employee")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "add_document")
        ))
        self.other = get_user_model().objects.create_user(username="other")
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        ArchivePolicy.objects.create(direction=self.direction, folder="02. ГСМ", monthly=True)
        self.url = reverse("documents:register")
        self.client.force_login(self.actor)

    def ticket(self):
        return self.client.get(self.url).context["form"]["registration_key"].value()

    def post(self, ticket, *, content=b"original", **overrides):
        return self.client.post(self.url, {
            "registration_key": ticket, "document_type": self.kind.pk,
            "title": "Расход ГСМ", "direction": self.direction.pk,
            "organization_scope": "common", "document_date": "2026-12-14",
            "original": SimpleUploadedFile("source.xlsx", content),
            **overrides,
        })

    def test_registration_retry_and_permissions(self):
        ticket = self.ticket()
        first = self.post(ticket)
        self.assertEqual(first.status_code, 302)
        document = Document.objects.get()
        self.assertEqual(first.url, reverse("documents:detail", args=[document.pk]))
        self.assertEqual(document.registered_by, self.actor)
        self.assertEqual((self.archive / document.relative_path).read_bytes(), b"original")
        self.assertEqual(self.post(ticket).url, first.url)
        self.assertEqual(self.post(ticket, title="Другой документ").status_code, 409)
        self.assertEqual(DocumentEvent.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.post(ticket).status_code, 403)

    def test_duplicate_confirmation_is_bound_to_original_and_metadata(self):
        self.assertEqual(self.post(self.ticket()).status_code, 302)
        original = Document.objects.get()
        ticket = self.ticket()
        conflict = self.post(ticket)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(list(conflict.context["duplicates"]), [original])
        confirmation = conflict.context["confirmation"]
        self.assertTrue(confirmation)
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(self.post(ticket, confirmation=confirmation, content=b"other").status_code, 400)
        self.assertEqual(self.post(ticket, confirmation=confirmation, title="Иное").status_code, 400)
        self.assertEqual(self.post(self.ticket(), confirmation=confirmation).status_code, 400)
        self.assertEqual(Document.objects.count(), 1)
        accepted = self.post(ticket, confirmation=confirmation)
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(self.post(ticket, confirmation=confirmation).url, accepted.url)
        self.assertEqual(Document.objects.count(), 2)
        self.assertFalse(list(self.staging.iterdir()))

    def test_size_csrf_and_invalid_ticket(self):
        ticket = self.ticket()
        self.assertEqual(self.post(ticket, content=b"x" * (DEV_MAX_ORIGINAL_BYTES + 1)).status_code, 400)
        self.assertEqual(self.post("invalid").status_code, 400)
        self.assertEqual(self.post(ticket, document_date="").status_code, 400)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.actor)
        self.assertEqual(csrf_client.post(self.url, {"registration_key": ticket}).status_code, 403)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))


    def test_completed_operation_between_lookup_and_staging_creation(self):
        ticket = self.ticket()
        first = self.post(ticket)
        self.assertEqual(first.status_code, 302)
        original_first = QuerySet.first
        skipped = False

        def miss_once(queryset):
            nonlocal skipped
            if queryset.model is DocumentRegistration and not skipped:
                skipped = True
                return None
            return original_first(queryset)

        with patch.object(QuerySet, "first", miss_once):
            repeated = self.post(ticket)
        self.assertTrue(skipped)
        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(repeated.url, first.url)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(DocumentEvent.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))

    def test_correctable_rejection_does_not_block_same_ticket(self):
        ticket = self.ticket()
        with override_settings(DOCUMENTS_UNC_ROOT=""):
            rejected = self.post(ticket)
        self.assertEqual(rejected.status_code, 400)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(self.post(ticket).status_code, 302)
