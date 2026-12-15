import hashlib
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from directories.models import Direction, Organization
from documents.models import Document, DocumentEvent, DocumentType


class DocumentViewsTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_user(username="registrar")
        self.reader = get_user_model().objects.create_user(username="reader")
        self.reader.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="view_document"
        ))
        self.direction = Direction.objects.create(code="waybills", name="Путевые листы")
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.org = Organization.objects.create(name="Организация")
        self.payload = b"synthetic original"
        self.document = Document.objects.create(
            title="Отчёт за ноябрь", document_type=self.kind, direction=self.direction,
            organization_scope="organizations", document_date=date(2026, 12, 14),
            period_start=date(2026, 11, 1), period_end=date(2026, 11, 30),
            registered_by=self.actor, original_filename="source.txt",
            relative_path="Отчёт.txt", size_bytes=len(self.payload),
            sha256=hashlib.sha256(self.payload).hexdigest(),
        )
        self.document.organizations.add(self.org)
        DocumentEvent.objects.create(
            document=self.document, actor=self.actor, kind=DocumentEvent.Kind.REGISTERED
        )
        self.index_url = reverse("documents:index")
        self.detail_url = reverse("documents:detail", args=[self.document.pk])
        self.download_url = reverse("documents:download", args=[self.document.pk])

    def test_permissions_are_independent_of_author(self):
        for url in (self.index_url, self.detail_url, self.download_url):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.actor)
        for url in (self.index_url, self.detail_url, self.download_url):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(self.index_url), self.document.title)
        self.assertContains(self.client.get(self.detail_url), "Документ зарегистрирован")
        self.assertContains(self.client.get(self.detail_url), self.document.sha256)
        self.assertEqual(self.client.post(self.download_url).status_code, 405)

    def test_history_is_paginated_without_losing_registration(self):
        DocumentEvent.objects.bulk_create([
            DocumentEvent(
                document=self.document, actor=self.actor, kind=DocumentEvent.Kind.RECLASSIFIED,
                text=f"Изменение {number:02d}",
            )
            for number in range(25)
        ])
        self.client.force_login(self.reader)
        first = self.client.get(self.detail_url)
        history = first.context["history"]
        self.assertEqual(history.paginator.count, 26)
        self.assertEqual(len(history), 25)
        self.assertEqual(history[0].text, "Изменение 24")
        self.assertNotContains(first, "Документ зарегистрирован")
        self.assertContains(first, "?history=2#document-history")
        second = self.client.get(self.detail_url, {"history": 2})
        self.assertEqual(len(second.context["history"]), 1)
        self.assertContains(second, "Документ зарегистрирован")
        self.assertContains(second, "?history=1#document-history")
        self.assertNotContains(second, "Изменение 24")

    def test_search_filters_and_period_overlap(self):
        self.client.force_login(self.reader)
        for query in (
            {"q": "source"}, {"direction": self.direction.pk},
            {"document_type": self.kind.pk}, {"organization": self.org.pk},
            {"date_from": "2026-11-15", "date_to": "2026-11-16"},
        ):
            with self.subTest(query=query):
                self.assertEqual(list(self.client.get(self.index_url, query).context["page"]), [self.document])
        for query in (
            {"q": "absent"}, {"date_from": "2026-12-01"},
            {"date_to": "2026-10-31"}, {"date_from": "2026-12-01", "date_to": "2026-11-01"},
        ):
            with self.subTest(query=query):
                self.assertFalse(list(self.client.get(self.index_url, query).context["page"]))

    def test_download_original_and_fail_closed(self):
        self.client.force_login(self.reader)
        with TemporaryDirectory() as temporary:
            archive = Path(temporary).resolve()
            original = archive / self.document.relative_path
            original.write_bytes(self.payload)
            with patch("documents.views.storage_roots", return_value=(archive, archive / "staging")):
                response = self.client.get(self.download_url)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response["Content-Disposition"].startswith("attachment;"))
                self.assertEqual(response["Content-Type"], "application/octet-stream")
                self.assertEqual(b"".join(response.streaming_content), self.payload)
                original.write_bytes(b"wrong length")
                self.assertEqual(self.client.get(self.download_url).status_code, 503)
                original.unlink()
                other = archive / "other.txt"
                other.write_bytes(self.payload)
                original.symlink_to(other)
                self.assertEqual(self.client.get(self.download_url).status_code, 503)
                original.unlink()
                self.assertEqual(self.client.get(self.download_url).status_code, 503)
        self.assertEqual(self.client.get(self.download_url).status_code, 503)
