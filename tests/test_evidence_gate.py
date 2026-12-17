"""Targeted missing C09.3 checks, not a second R1–R3 suite."""

import errno
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from documents import services, storage
from documents.models import ArchiveOperation, ArchiveState, Document
from tests.test_documents import ArchiveFixture
from work import reminder_services, request_services
from work.models import EventKind, WorkStatus


class EvidenceSecurity(ArchiveFixture, TransactionTestCase):
    def test_real_csrf_and_parent_boundaries(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(reverse("work:detail", args=[self.work.pk])).status_code, 302)
        client.force_login(self.actor)
        target = reverse("work:action", args=[self.work.pk, "comment"])
        before = self.work.events.count()
        data = {"command_key": uuid4(), "revision": self.work.revision, "text": "No mutation"}
        self.assertEqual(client.post(target, data).status_code, 403)
        client.get(reverse("work:detail", args=[self.work.pk]))
        data["csrfmiddlewaretoken"] = "x" * 64
        self.assertEqual(client.post(target, data).status_code, 403)
        self.assertEqual(client.get(target).status_code, 405)
        self.assertEqual(self.work.events.count(), before)
        day = timezone.localdate()
        request = request_services.register(
            self.actor,
            self.work.pk,
            uuid4(),
            subject="Evidence",
            recipient="Synthetic",
            occurred_on=day,
            due_on=day,
        )
        reminder = reminder_services.create(
            self.actor, self.work.pk, uuid4(), remind_at=timezone.now()
        )
        other = self.make_work()
        for url in (
            reverse("work:request_action", args=[other.pk, request.pk, "respond"]),
            reverse("work:reminder_action", args=[other.pk, reminder.pk, "done"]),
            reverse("work:request_reminder_register", args=[other.pk, request.pk]),
        ):
            self.assertIn(self.client.get(url).status_code, (404, 405))
            self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("work:detail", args=[other.pk]), {"fact": "x"}).status_code, 404
        )
        self.assertEqual(self.client.get(reverse("control")).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("control_facts"), {"metric": "open_work"}).status_code, 403
        )

    def test_login_redirect_and_search_return_are_local(self):
        user = get_user_model().objects.create_user(
            username="redirect-probe", password="synthetic-test-password"
        )
        response = self.client.post(
            reverse("login") + "?next=https://example.invalid/",
            {
                "username": user.username,
                "password": "synthetic-test-password",
                "next": "https://example.invalid/",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("home"))
        response = self.client.get(
            reverse("work:detail", args=[self.work.pk]), {"search": "q=https://example.invalid/"}
        )
        self.assertTrue(response.context["search_url"].startswith(reverse("search") + "?"))


class EvidenceENOSPC(ArchiveFixture, TransactionTestCase):
    def test_enospc_at_staging_directory_publication_and_abort(self):
        old = self.upload()
        original = self.archive / old.relative_path
        old_bytes = original.read_bytes()
        before = (
            Document.objects.count(),
            self.work.document_links.count(),
            self.work.events.count(),
        )
        real_link = storage.os.link
        real_mkdir = storage.os.mkdir
        real_fsync = storage.os.fsync

        def fail_link(source, destination, *args, **kwargs):
            if source == key.hex:
                raise OSError(errno.ENOSPC, "synthetic publication ENOSPC")
            return real_link(source, destination, *args, **kwargs)

        def fail_mkdir(path, *args, **kwargs):
            if kwargs.get("dir_fd") is not None:
                raise OSError(errno.ENOSPC, "synthetic directory ENOSPC")
            return real_mkdir(path, *args, **kwargs)

        def fail_fsync(fd):
            if not getattr(fail_fsync, "failed", False):
                fail_fsync.failed = True
                raise OSError(errno.ENOSPC, "synthetic staging fsync ENOSPC")
            return real_fsync(fd)

        for point, patcher in (
            ("staging", patch("documents.storage.os.fsync", side_effect=fail_fsync)),
            ("directory", patch("documents.storage.os.mkdir", side_effect=fail_mkdir)),
            ("publication", patch("documents.storage.os.link", side_effect=fail_link)),
        ):
            key = uuid4()
            data = self.form_data(key, subject=f"ENOSPC {point}", role="result")
            data["originals-0-original"].write(point.encode())
            data["originals-0-original"].seek(0)
            if point == "directory":
                # A new period forces creation of a new directory.
                data["originals-0-period_start"] = "2027-01-01"
                data["originals-0-period_end"] = "2027-01-31"
            with patcher, self.assertLogs("documents.views", level="ERROR"):
                response = self.client.post(self.upload_url(), data)
            self.assertContains(response, "Результат публикации не подтверждён", status_code=503)
            self.work.refresh_from_db()
            self.assertEqual(self.work.status, WorkStatus.OPEN)
            self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())
            self.assertEqual(
                (
                    Document.objects.count(),
                    self.work.document_links.count(),
                    self.work.events.count(),
                ),
                before,
            )
            self.assertEqual(original.read_bytes(), old_bytes)
            op = ArchiveOperation.objects.filter(pk=key).first()
            if point == "staging":
                self.assertIsNone(op)
                self.assertFalse((self.staging / key.hex).exists())
            else:
                self.assertEqual(op.state, ArchiveState.PENDING)
                self.assertTrue((self.staging / key.hex).exists())
                self.assertEqual(services.abort_pending(key, "ENOSPC"), ArchiveState.ABORTED)
                self.assertEqual(original.read_bytes(), old_bytes)
                self.assertTrue((self.staging / key.hex).exists())
                self.assertEqual(
                    (
                        Document.objects.count(),
                        self.work.document_links.count(),
                        self.work.events.count(),
                    ),
                    before,
                )
            print(
                f"C09_ENOSPC {point}: injected, verified state and preserved original", flush=True
            )
