from django.test import SimpleTestCase

from common.history import MISSING, UNKNOWN_HISTORY, history_changes, history_value
from documents.history import document_changes
from documents.models import DocumentEvent, DocumentEventKind
from work.history import prepare_event_history
from work.models import EventKind, WorkEvent


class HistoryTests(SimpleTestCase):
    def test_explicit_null_and_missing_are_distinct(self):
        for field in ("assignee", "period_start", "period_end", "due_on", "document_date"):
            with self.subTest(field=field):
                self.assertEqual(history_value(field, None), ("—", True))
                self.assertEqual(history_value(field, MISSING), (UNKNOWN_HISTORY, False))
        for field in (
            "direction",
            "operation",
            "document_type",
            "priority",
            "Срок ответа",
            "Контрольный момент",
            "identifiers",
            "subject",
        ):
            with self.subTest(field=field):
                self.assertEqual(history_value(field, None), (UNKNOWN_HISTORY, False))

    def test_dates_priorities_and_partial_references(self):
        for value in (True, 0, 4, "1", [], None):
            self.assertEqual(history_value("priority", value), (UNKNOWN_HISTORY, False))
        for value in (1, 2, 3):
            self.assertEqual(history_value("priority", value), (str(value), True))
        self.assertEqual(history_value("Срок ответа", "2026-02-30"), (UNKNOWN_HISTORY, False))
        self.assertEqual(history_value("Срок ответа", "2026-02-28"), ("2026-02-28", True))
        self.assertEqual(
            history_value("Контрольный момент", "2026-02-28T12:00:00"),
            (UNKNOWN_HISTORY, False),
        )
        self.assertEqual(history_value("direction", {"name": "Архив"}), ("Архив", False))
        self.assertEqual(history_value("direction", {"id": 1, "name": "Архив"}), ("Архив", True))
        text, valid = history_value("identifiers", ["А-001", {}])
        self.assertIn("А-001", text)
        self.assertFalse(valid)

    def test_event_kind_determines_expected_changes(self):
        for details in ({}, {"changes": {}}, {"changes": {"subject": {"old": "a", "new": "b"}}}):
            event = WorkEvent(kind=EventKind.ASSIGNED, details=details)
            prepare_event_history(event)
            self.assertTrue(event.history_incomplete)
        event = WorkEvent(
            kind=EventKind.ASSIGNED,
            details={"changes": {"assignee": {"old": None, "new": {"id": 1, "name": "Имя"}}}},
        )
        prepare_event_history(event)
        self.assertFalse(event.history_incomplete)
        self.assertEqual(event.display_changes, [("assignee", "—", "Имя")])
        self.assertEqual(history_changes({}, fields=()), ([], False))

    def test_legacy_path_and_metadata_have_distinct_fields(self):
        details = {"changes": {"relative_path": {"old": "old.pdf", "new": "new.pdf"}}}
        event = DocumentEvent(kind=DocumentEventKind.PATH_CHANGED, details=details)
        self.assertEqual(
            document_changes(event), ([("relative_path", "old.pdf", "new.pdf")], False)
        )
        event.kind = DocumentEventKind.METADATA_CHANGED
        self.assertEqual(document_changes(event), ([], True))

    def test_cancellation_and_reminder_history(self):
        for kind, details in (
            (EventKind.CANCELLED, {"cancellation_kind": None}),
            (EventKind.REOPENED, {"previous_status": "open"}),
            (EventKind.REQUEST_CANCELLED, {"cancellation_kind": "erroneous", "via_work": 1}),
            (EventKind.REMINDER_CREATED, {"remind_at": "2026-12-17"}),
            (EventKind.REMINDER_RESOLVED, {"resolution": "unknown"}),
        ):
            with self.subTest(kind=kind):
                event = WorkEvent(kind=kind, details=details)
                prepare_event_history(event)
                self.assertTrue(event.history_incomplete)
