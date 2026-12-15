import hashlib
import struct
import zlib
from base64 import b64decode
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from directories.models import Direction, Organization
from documents.models import Document, DocumentEvent, DocumentType

# Реальные 1x1 растровые оригиналы; библиотеки декодирования для тестов не нужны.
PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
JPEG = b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/"
    "2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/"
    "8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/"
    "8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/"
    "9oADAMBAAIRAxEAPwDi6KKK+ZP3E//Z"
)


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
        self.archive_url = reverse("documents:archive")
        self.index_url = reverse("documents:index")
        self.detail_url = reverse("documents:detail", args=[self.document.pk])
        self.download_url = reverse("documents:download", args=[self.document.pk])

    def test_permissions_are_independent_of_author(self):
        for url in (self.index_url, self.archive_url, self.detail_url, self.download_url):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.actor)
        for url in (self.index_url, self.archive_url, self.detail_url, self.download_url):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(self.index_url), self.document.title)
        self.assertContains(self.client.get(self.detail_url), "Документ зарегистрирован")
        self.assertContains(self.client.get(self.detail_url), self.document.sha256)
        self.assertEqual(self.client.post(self.download_url).status_code, 405)

    def original_at(self, path):
        return Document.objects.create(
            title="Архивный документ", document_type=self.kind, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14),
            registered_by=self.actor, original_filename="source.txt", relative_path=path,
            size_bytes=len(self.payload), sha256=self.document.sha256,
        )

    def test_archive_navigation_uses_exact_saved_components(self):
        first = self.original_at("ГСМ/Общие/2026/11. Ноябрь/Отчёт.pdf")
        second = self.original_at("ГСМ/Общие/2026/11. Ноябрь/Акт.pdf")
        annual = self.original_at("ГСМ/Общие/2026/Годовой.pdf")
        other = self.original_at("ГСМ2/Общие/2026/Другой.pdf")
        self.original_at("ГСМ/Общие2/2026/Другой.pdf")
        self.original_at("ГСМ_1/Общие/2026/Отчёт.pdf")
        self.original_at("ГСМA1/Иная организация/2026/Отчёт.pdf")
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(self.index_url), self.archive_url)
        # Ни классификатор, ни физическое хранилище не определяют дерево.
        self.direction.name = "Новое имя направления"
        self.direction.save(update_fields=["name"])
        with patch("documents.views.storage_roots", side_effect=OSError("SMB unavailable")) as storage:
            for path, names in (
                ("", ["ГСМ", "ГСМ2", "ГСМ_1", "ГСМA1"]),
                ("ГСМ", ["Общие", "Общие2"]),
                ("ГСМ/Общие", ["2026"]),
                ("ГСМ/Общие/2026", ["11. Ноябрь"]),
                ("ГСМ/Общие/2026/11. Ноябрь", []),
            ):
                with self.subTest(path=path):
                    response = self.client.get(self.archive_url, {"path": path})
                    self.assertEqual(response.status_code, 200)
                    self.assertCountEqual(response.context["folder_page"], names)
            self.assertCountEqual(response.context["page"], [first, second])
            self.assertContains(response, reverse("documents:detail", args=[first.pk]))
            self.assertContains(response, "Отчёт.pdf")
            self.assertContains(response, "К родительскому каталогу")
            self.assertEqual([name for name, _ in response.context["breadcrumbs"]],
                             ["ГСМ", "Общие", "2026", "11. Ноябрь"])
            self.assertEqual(list(self.client.get(response.context["parent_url"]).context["page"]), [annual])
            self.assertEqual(list(self.client.get(self.archive_url, {
                "path": "ГСМ2/Общие/2026",
            }).context["page"]), [other])
            self.assertEqual(list(self.client.get(self.archive_url, {
                "path": "ГСМ_1",
            }).context["folder_page"]), ["Общие"])
            storage.assert_not_called()

    def test_archive_rejects_invalid_unknown_and_private_paths(self):
        self.original_at("staging/secret.pdf")
        self.original_at("Trash/secret.pdf")
        self.original_at("ГСМ/Общие/2026/Отчёт.pdf")
        self.client.force_login(self.reader)
        with TemporaryDirectory() as temporary:
            archive = Path(temporary)
            (archive / "Незарегистрированный").mkdir()
            (archive / "Незарегистрированный" / "file.pdf").write_bytes(b"unregistered")
            with patch("documents.views.storage_roots", return_value=(archive, archive / "staging")) as storage:
                root = self.client.get(self.archive_url)
                self.assertEqual(list(root.context["folder_page"]), ["ГСМ"])
                self.assertEqual(list(root.context["page"]), [self.document])
                for path in (
                    "staging", "TRASH", "trash/secret.pdf", "/ГСМ", "ГСМ/", "ГСМ//Общие",
                    ".", "..", "ГСМ/../Общие", "ГСМ/./Общие", r"ГСМ\Общие", "C:/Архив",
                    "ГСМ/CON", "ГСМ/Общие ", "ГСМ/e\u0301", "ГСМ/\x00", "x" * 513,
                    "ГС", "ГСМ/Отсутствует", "ГСМ/Общие/2026/Отчёт.pdf", "Незарегистрированный",
                ):
                    with self.subTest(path=path):
                        self.assertEqual(self.client.get(self.archive_url, {"path": path}).status_code, 404)
                storage.assert_not_called()
        self.assertEqual(self.client.post(self.archive_url).status_code, 405)

    def test_archive_paginates_folders_and_originals_independently(self):
        path = "ГСМ/Общие/2026"
        for number in range(26):
            self.original_at(f"{path}/Каталог {number:02d}/Акт.pdf")
            self.original_at(f"{path}/Документ {number:02d}.pdf")
        self.client.force_login(self.reader)
        first = self.client.get(self.archive_url, {"path": path})
        self.assertEqual(len(first.context["folder_page"]), 25)
        self.assertEqual(len(first.context["page"]), 25)
        self.assertEqual(first.context["folder_page"].paginator.count, 26)
        self.assertEqual(first.context["page"].paginator.count, 26)
        self.assertContains(first, "folders=2")
        self.assertContains(first, "page=2")
        second = self.client.get(self.archive_url, {"path": path, "folders": 2, "page": 2})
        self.assertEqual(list(second.context["folder_page"]), ["Каталог 25"])
        self.assertEqual(len(second.context["page"]), 1)
        document = second.context["page"][0]
        self.assertEqual(document.entry_name, "Документ 25.pdf")
        self.assertContains(second, reverse("documents:detail", args=[document.pk]))
        self.assertContains(self.client.get(reverse("documents:detail", args=[document.pk])), document.sha256)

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

    def test_metadata_search_historical_classifiers_and_no_row_query_growth(self):
        second = Organization.objects.create(name="Организация дополнительная")
        self.document.organizations.add(second)
        Direction.objects.filter(pk=self.direction.pk).update(is_active=False)
        DocumentType.objects.filter(pk=self.kind.pk).update(is_active=False)
        Organization.objects.filter(pk=self.org.pk).update(is_active=False)
        self.client.force_login(self.reader)
        for query in ({"q": "Организация"}, {"q": "Путевые листы"}, {"q": "Отчёт.txt"},
                      {"direction": self.direction.pk, "document_type": self.kind.pk, "organization": self.org.pk}):
            response = self.client.get(self.index_url, query)
            self.assertEqual(list(response.context["page"]), [self.document])
        with CaptureQueriesContext(connection) as one:
            self.client.get(self.index_url)
        for index in range(26):
            document = self.original_at(f"ГСМ/Общие/2026/{index}.txt")
            document.organizations.add(self.org, second)
        with CaptureQueriesContext(connection) as many:
            first = self.client.get(self.index_url)
        self.assertEqual(len(one), len(many))
        second_page = self.client.get(self.index_url, {"page": 2})
        expected = list(Document.objects.values_list("pk", flat=True))
        self.assertEqual([item.pk for item in first.context["page"]] +
                         [item.pk for item in second_page.context["page"]], expected)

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


    def preview_original(self, archive, filename, payload, **metadata):
        path = archive / filename
        path.write_bytes(payload)
        document = Document.objects.create(
            title="Оригинал", document_type=self.kind, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14),
            registered_by=self.actor, original_filename=filename,
            relative_path=filename, size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
            **metadata,
        )
        return document, path

    def test_preview_raster_headers_and_download_preserve_original_bytes(self):
        self.client.force_login(self.reader)
        with TemporaryDirectory() as temporary:
            archive = Path(temporary).resolve()
            with patch("documents.views.storage_roots", return_value=(archive, archive / "staging")):
                for name, payload, content_type in (
                    ("image.PNG", PNG, "image/png"),
                    ("image.jpg", JPEG, "image/jpeg"),
                    ("image.jpeg", JPEG, "image/jpeg"),
                ):
                    with self.subTest(name=name):
                        document, path = self.preview_original(archive, name, payload)
                        url = reverse("documents:download", args=[document.pk])
                        detail = self.client.get(reverse("documents:detail", args=[document.pk]))
                        self.assertContains(detail, f"{url}?preview=1")
                        self.assertContains(detail, "Скачать оригинал")
                        response = self.client.get(url, {"preview": "1"})
                        self.assertEqual(response.status_code, 200)
                        self.assertTrue(response.streaming)
                        self.assertEqual(response["Content-Type"], content_type)
                        self.assertTrue(response["Content-Disposition"].startswith("inline;"))
                        self.assertEqual(int(response["Content-Length"]), len(payload))
                        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                        self.assertEqual(response["X-Frame-Options"], "DENY")
                        self.assertEqual(response["Cross-Origin-Resource-Policy"], "same-origin")
                        self.assertEqual(response["Referrer-Policy"], "no-referrer")
                        self.assertEqual(
                            response["Content-Security-Policy"],
                            "sandbox; default-src 'none'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
                        )
                        self.assertIn("no-store", response["Cache-Control"])
                        self.assertEqual(b"".join(response.streaming_content), payload)
                        download = self.client.get(url)
                        self.assertEqual(download["Content-Type"], "application/octet-stream")
                        self.assertTrue(download["Content-Disposition"].startswith("attachment;"))
                        self.assertEqual(b"".join(download.streaming_content), payload)
                        self.assertEqual(path.read_bytes(), payload)
                        document.refresh_from_db()
                        self.assertEqual(document.sha256, hashlib.sha256(payload).hexdigest())
                        self.assertEqual(document.relative_path, name)
                        self.assertFalse(document.events.exists())

    def test_preview_rejects_pdf_active_mismatched_and_truncated_formats(self):
        self.client.force_login(self.reader)
        with TemporaryDirectory() as temporary:
            archive = Path(temporary).resolve()
            with patch("documents.views.storage_roots", return_value=(archive, archive / "staging")):
                for name, payload in (
                    ("document.pdf", b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"),
                    ("active.html", b"<html><script>alert(1)</script></html>"),
                    ("active.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
                    ("active.js", b"alert(1)"),
                    ("office.xlsx", b"PK\x03\x04"),
                    ("fake.png", b"<html><script>alert(1)</script></html>"),
                    ("wrong.jpg", PNG),
                    ("wrong.png", JPEG),
                    ("truncated.png", PNG[:-12]),
                    ("truncated.jpg", JPEG[:-2]),
                    ("image.bin", PNG),
                ):
                    with self.subTest(name=name):
                        document, _ = self.preview_original(archive, name, payload)
                        url = reverse("documents:download", args=[document.pk])
                        response = self.client.get(url, {"preview": "1"}, HTTP_ACCEPT="image/png")
                        self.assertEqual(response.status_code, 415)
                        self.assertFalse(response.streaming)
                        self.assertTrue(response["Content-Type"].startswith("text/plain"))
                        self.assertNotIn("Content-Disposition", response)
                        download = self.client.get(url)
                        self.assertTrue(download["Content-Disposition"].startswith("attachment;"))
                        self.assertEqual(download["Content-Type"], "application/octet-stream")
                        self.assertEqual(b"".join(download.streaming_content), payload)
                        if name.endswith((".pdf", ".html", ".svg", ".js", ".xlsx", ".bin")):
                            self.assertNotContains(
                                self.client.get(reverse("documents:detail", args=[document.pk])), "?preview=1",
                            )

    def test_preview_permissions_exact_replaced_and_historical_id(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            archive, trash = root / "archive", root / "trash"
            archive.mkdir()
            trash.mkdir()
            new, _ = self.preview_original(archive, "new.jpg", JPEG)
            old, _ = self.preview_original(archive, "old.png", PNG, replaced_by=new)
            deleted, _ = self.preview_original(trash, "deleted.png", PNG, is_deleted=True)
            old_url = reverse("documents:download", args=[old.pk])
            deleted_url = reverse("documents:download", args=[deleted.pk])
            self.assertEqual(self.client.get(old_url, {"preview": "1"}).status_code, 302)
            self.client.force_login(self.actor)
            self.assertEqual(self.client.get(old_url, {"preview": "1"}).status_code, 403)
            self.assertEqual(self.client.get(deleted_url, {"preview": "1", "historical": "1"}).status_code, 403)
            self.client.force_login(self.reader)
            with patch("documents.views.storage_roots", return_value=(archive, root / "staging")):
                response = self.client.get(old_url, {"preview": "1"})
                self.assertEqual(b"".join(response.streaming_content), PNG)
                self.assertEqual(self.client.get(deleted_url, {"preview": "1"}).status_code, 404)
                response = self.client.get(deleted_url, {"preview": "1", "historical": "1"})
                self.assertEqual(response["Content-Type"], "image/png")
                self.assertEqual(b"".join(response.streaming_content), PNG)
                self.assertContains(
                    self.client.get(reverse("documents:detail", args=[deleted.pk])),
                    "?preview=1&amp;historical=1",
                )

    def test_preview_unavailable_size_and_unsafe_path_fail_closed(self):
        self.client.force_login(self.reader)
        with TemporaryDirectory() as temporary:
            archive = Path(temporary).resolve()
            document, path = self.preview_original(archive, "image.png", PNG)
            url = reverse("documents:download", args=[document.pk])
            with patch("documents.views.storage_roots", return_value=(archive, archive / "staging")):
                path.write_bytes(PNG[:-1])
                self.assertEqual(self.client.get(url, {"preview": "1"}).status_code, 503)
                path.unlink()
                self.assertEqual(self.client.get(url, {"preview": "1"}).status_code, 503)
                other = archive / "other.png"
                other.write_bytes(PNG)
                path.symlink_to(other)
                self.assertEqual(self.client.get(url, {"preview": "1"}).status_code, 503)
                path.unlink()
                path.mkdir()
                self.assertEqual(self.client.get(url, {"preview": "1"}).status_code, 503)
            with patch("documents.views.storage_roots", side_effect=OSError("SMB unavailable")):
                self.assertEqual(self.client.get(url, {"preview": "1"}).status_code, 503)

    def test_preview_reads_bounded_signature_and_closes_descriptor(self):
        # Валидный PNG с большим tEXt-компонентом перед IEND.
        text = b"Comment\x00" + b"x" * (1024 * 1024)
        chunk = b"tEXt" + text
        payload = PNG[:-12] + struct.pack(">I", len(text)) + chunk + struct.pack(">I", zlib.crc32(chunk)) + PNG[-12:]
        self.client.force_login(self.reader)
        with TemporaryDirectory() as temporary:
            archive = Path(temporary).resolve()
            document, path = self.preview_original(archive, "large.png", payload)
            url = reverse("documents:download", args=[document.pk])
            with path.open("rb") as handle:
                tracked = Mock(spec=handle, wraps=handle)
                tracked.name = handle.name
                with (
                    patch("documents.views.storage_roots", return_value=(archive, archive / "staging")),
                    patch.object(Path, "open", return_value=tracked),
                ):
                    response = self.client.get(url, {"preview": "1"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([call.args for call in tracked.read.call_args_list], [(16,), (12,)])
                self.assertFalse(handle.closed)
                chunks = iter(response.streaming_content)
                first = next(chunks)
                self.assertLess(len(first), len(payload))
                self.assertEqual(first + b"".join(chunks), payload)
                self.assertTrue(all(0 < call.args[0] <= response.block_size for call in tracked.read.call_args_list))
                self.assertTrue(response.closed)
                self.assertTrue(handle.closed)
