"""Проверяем безопасный импорт исторического реестра СИЗ."""

import csv
import hashlib
import io
import json
import stat
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from workwear.models import (
    Request,
    RequestAssignment,
    RequestEmployee,
    WorkwearEvent,
    WorkwearItem,
)
from .factories import make_employees, make_import, make_organization


class LegacyImportCommandTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.source = self.directory / "legacy.csv"
        self.report = self.directory / "report.json"
        self.exceptions = self.directory / "exceptions.csv"
        self.organization = make_organization(
            "АЛМАЗ ООО",
            enabled=True,
            external_id="81a86e44-87c5-11ef-ae86-005056010b51",
        )
        self.snapshot = make_import()
        self.employee = make_employees(self.snapshot, 1, self.organization)[0]
        self.employee.personnel_number = "АЛ00-04133"
        self.employee.save(update_fields=["personnel_number"])
        self.item = WorkwearItem.objects.create(
            code="SUIT_WINTER", name="Костюм зимний", category="Костюмы",
            validity_days=730, sort_order=20, is_active=True,
        )
        self.write([
            ["АЛ00-04133", "Костюм зимний", "2026-01-02"],
            ["АЛ00-04133", "Костюм зимний", "2026-01-02"],
        ])

    def write(self, rows):
        with self.source.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter=";")
            writer.writerow(["Табельный номер", "Спец. Одежда", "Дата заявки"])
            writer.writerows(rows)

    def call_import(self, *, apply=False, **extra):
        options = {
            "environment": "dev",
            "database_name": "veqta_dev",
            "manual_review_number": ["АВ00-99999"],
            "exceptions_file": str(self.exceptions),
            "report_file": str(self.report),
            "stdout": io.StringIO(),
            **extra,
        }
        if apply:
            options["apply"] = True
        with patch("workwear.management.commands.workwear_import_legacy.require_target"):
            call_command("workwear_import_legacy", str(self.source), **options)

    def test_dry_run_deduplicates_without_writing(self):
        self.call_import()
        result = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(result["source_rows"], 2)
        self.assertEqual(result["duplicate_rows_removed"], 1)
        self.assertEqual(result["unique_assignments"], 1)
        self.assertEqual(result["planned_requests"], 1)
        self.assertEqual(result["resolved_requests"], 1)
        self.assertEqual(result["resolved_memberships"], 1)
        self.assertEqual(result["resolved_assignments"], 1)
        self.assertTrue(result["ready"])
        self.assertEqual(stat.S_IMODE(self.report.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.exceptions.stat().st_mode), 0o600)
        self.assertEqual(Request.objects.count(), 0)
        self.assertEqual(RequestEmployee.objects.count(), 0)
        self.assertEqual(RequestAssignment.objects.count(), 0)
        self.assertEqual(WorkwearEvent.objects.count(), 0)

    def test_closed_import_preserves_source_date_and_is_idempotent(self):
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.call_import(
            apply=True,
            expected_sha256=digest,
            status="closed",
            completed_date_from_request_date=True,
        )
        request = Request.objects.get()
        source_date = date(2026, 1, 2)
        expected = timezone.make_aware(
            datetime.combine(source_date, datetime.min.time()),
            timezone.get_current_timezone(),
        )
        self.assertEqual(request.created_at, expected)
        self.assertEqual(request.completed_at, expected)
        self.assertEqual(request.status, "closed")
        self.assertEqual(request.created_by.username, "legacy")
        self.assertEqual(request.completed_by.username, "legacy")
        member = RequestEmployee.objects.get()
        self.assertEqual(member.employee_id, self.employee.pk)
        self.assertEqual(member.snapshot_personnel_number, "АЛ00-04133")
        assignment = RequestAssignment.objects.get()
        self.assertEqual(assignment.snapshot_item_code, "SUIT_WINTER")
        self.assertEqual(assignment.snapshot_item_name, "Костюм зимний")
        events = list(WorkwearEvent.objects.order_by("event_type"))
        self.assertEqual({event.event_type for event in events}, {"created", "completed"})
        self.assertTrue(all(event.actor_username == "legacy" for event in events))
        self.assertTrue(all(event.details["source"] == "legacy_import" for event in events))
        with self.assertRaises(CommandError):
            self.call_import(
                apply=True,
                expected_sha256=digest,
                status="closed",
                completed_date_from_request_date=True,
            )
        self.assertEqual(Request.objects.count(), 1)

    def test_manual_review_number_blocks_publication(self):
        self.write([["АВ00-99999", "Костюм зимний", "2026-07-24"]])
        self.call_import()
        result = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertFalse(result["ready"])
        self.assertEqual(result["exceptions"], 1)
        self.assertIn("manual_review_required", self.exceptions.read_text(encoding="utf-8-sig"))
        self.assertEqual(Request.objects.count(), 0)

    def test_different_source_cannot_be_imported_after_legacy_import(self):
        first_digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.call_import(
            apply=True,
            expected_sha256=first_digest,
            status="closed",
            completed_date_from_request_date=True,
        )
        self.write([["АЛ00-04133", "Костюм зимний", "2026-01-03"]])
        self.call_import()
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertTrue(report["legacy_import_exists"])
        self.assertFalse(report["ready"])
        next_digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        with self.assertRaises(CommandError):
            self.call_import(
                apply=True,
                expected_sha256=next_digest,
                status="closed",
                completed_date_from_request_date=True,
            )
        self.assertEqual(Request.objects.count(), 1)

    def test_apply_requires_explicit_status_and_source_date_confirmation(self):
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        with self.assertRaises(CommandError):
            self.call_import(apply=True, expected_sha256=digest)
        with self.assertRaises(CommandError):
            self.call_import(apply=True, expected_sha256=digest, status="closed")
        self.assertEqual(Request.objects.count(), 0)
