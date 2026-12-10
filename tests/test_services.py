"""Проверяем жизненный цикл заявки, права и атомарность."""

from datetime import timedelta
from time import perf_counter
from unittest.mock import patch

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from workwear import services
from workwear.models import Employee, Request, RequestAssignment, RequestEmployee, WorkwearEvent
from workwear.repeats import scan_repeats
from workwear.services import save_draft

from .factories import (
    can_acquire_roster_lock,
    install_test_trigger,
    make_employees,
    make_historical_request,
    make_import,
    make_items,
    make_organization,
    make_user,
)


class LifecycleTests(TestCase):
    def setUp(self):
        self.actor = make_user()
        self.snapshot = make_import(employee_count=3)
        self.people = make_employees(self.snapshot, count=2)
        self.other_person = make_employees(
            self.snapshot,
            1,
            make_organization("Тестовая организация Б"),
        )[0]
        self.items = make_items()
        self.req = services.create_request(organization_id=make_organization().pk, actor=self.actor)

    def save(self, *, finish=False, people=None, items=None):
        self.req.refresh_from_db()
        return save_draft(
            request_id=self.req.pk,
            actor=self.actor,
            expected_version=self.req.version,
            members=[
                {"employee_id": e.pk, "item_ids": [i.pk for i in (items or self.items)]}
                for e in (people or self.people)
            ],
            finish=finish,
        )

    def test_create_draft_and_audit(self):
        self.assertEqual((self.req.status, self.req.version), ("draft", 1))
        self.assertEqual(WorkwearEvent.objects.get().event_type, "created")

    def test_create_requires_permission(self):
        with self.assertRaises(PermissionDenied):
            services.create_request(
                organization_id=make_organization().pk, actor=make_user(administrator=False)
            )

    def test_invalid_organization(self):
        with self.assertRaises(ValidationError):
            services.create_request(organization_id=999999, actor=self.actor)

    def test_wrong_organization_rolls_back_whole_batch(self):
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=self.req.pk,
                actor=self.actor,
                expected_version=1,
                members=[
                    {"employee_id": self.people[0].pk, "item_ids": []},
                    {"employee_id": self.other_person.pk, "item_ids": []},
                ],
            )
        self.assertEqual(self.req.members.count(), 0)
        self.assertEqual(WorkwearEvent.objects.count(), 1)

    def test_outdated_employee_rejected(self):
        latest = make_import(employee_count=1)
        make_employees(latest, count=1, organization=self.people[0].organization)
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=self.req.pk,
                actor=self.actor,
                expected_version=1,
                members=[{"employee_id": self.people[0].pk, "item_ids": []}],
            )

    def test_save_and_complete(self):
        result = self.save(finish=True)
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, "closed")
        self.assertEqual(result.completion["final_assignments"], 4)
        self.assertEqual(result.version, 3)

    def test_unchanged_save_keeps_version(self):
        self.save()
        self.assertFalse(self.save().changed)
        self.req.refresh_from_db()
        self.assertEqual(self.req.version, 2)

    def test_stale_version_rejected(self):
        self.save()
        with self.assertRaises(services.WorkwearConflict):
            save_draft(request_id=self.req.pk, actor=self.actor, expected_version=1, members=[])
        self.assertEqual(self.req.members.count(), 2)

    def test_closed_request_cannot_be_saved(self):
        self.save(finish=True)
        with self.assertRaises(ValidationError):
            self.save()

    def test_empty_completion_rolls_back_removed_members(self):
        initial = save_draft(
            request_id=self.req.pk,
            actor=self.actor,
            expected_version=1,
            members=[{"employee_id": person.pk, "item_ids": []} for person in self.people],
        )
        self.req.refresh_from_db()
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=self.req.pk,
                actor=self.actor,
                expected_version=initial.version,
                members=[],
                finish=True,
            )
        self.assertEqual(self.req.members.count(), 2)

    def test_completion_excludes_only_empty_members(self):
        result = save_draft(
            request_id=self.req.pk,
            actor=self.actor,
            expected_version=1,
            finish=True,
            members=[
                {"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]},
                {"employee_id": self.people[1].pk, "item_ids": []},
            ],
        )
        self.assertEqual(result.completion["excluded_members"], 1)
        self.assertEqual(self.req.members.count(), 1)

    def test_database_audit_failure_rolls_back_members_version_and_assignments(self):
        install_test_trigger(
            "test_fail_completion_audit",
            "workwear_workwearevent",
            "BEGIN\n"
            "    IF NEW.event_type = 'completed' THEN\n"
            "        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'completion audit rejected';\n"
            "    END IF;\n"
            "    RETURN NEW;\n"
            "END;",
        )
        with self.assertRaises(IntegrityError):
            self.save(finish=True)
        self.req.refresh_from_db()
        self.assertEqual(
            (self.req.status, self.req.version, self.req.members.count()), ("draft", 1, 0)
        )
        self.assertEqual(RequestAssignment.objects.count(), 0)
        self.assertEqual(
            list(WorkwearEvent.objects.values_list("event_type", flat=True)), ["created"]
        )

    def test_reopen_requires_separate_permission(self):
        result = self.save(finish=True)
        with self.assertRaises(PermissionDenied):
            services.reopen_request(
                request_id=self.req.pk,
                actor=make_user(administrator=False),
                expected_version=result.version,
            )
        reopened = services.reopen_request(
            request_id=self.req.pk,
            actor=self.actor,
            expected_version=result.version,
            reason="Тестовый возврат",
        )
        self.assertEqual(reopened.status, "draft")
        self.assertIsNone(reopened.completed_at)
        self.assertEqual(WorkwearEvent.objects.first().event_type, "reopened")

    def test_reopen_is_allowed_for_group_member_with_permission(self):
        result = self.save(finish=True)
        analyst = make_user(administrator=False)
        permission = Permission.objects.get(
            content_type__app_label="workwear",
            content_type__model="request",
            codename="reopen_request",
        )
        group = Group.objects.create(name="Ведущий аналитик")
        group.permissions.add(permission)
        analyst.groups.add(group)

        reopened = services.reopen_request(
            request_id=self.req.pk,
            actor=analyst,
            expected_version=result.version,
            reason="Возврат ведущим аналитиком",
        )

        self.assertEqual((reopened.status, reopened.version), ("draft", result.version + 1))
        event = WorkwearEvent.objects.get(request_number=self.req.pk, event_type="reopened")
        self.assertEqual(event.actor_id, analyst.pk)
        self.assertEqual(event.details["reason"], "Возврат ведущим аналитиком")

    def test_membership_changes_block_concurrent_roster_publication(self):
        save_draft(
            request_id=self.req.pk,
            actor=self.actor,
            expected_version=self.req.version,
            members=[{"employee_id": self.people[0].pk, "item_ids": []}],
        )
        self.assertFalse(can_acquire_roster_lock(shared=False))

    def test_completion_blocks_concurrent_roster_publication(self):
        members = [
            {"employee_id": person.pk, "item_ids": [item.pk for item in self.items]}
            for person in self.people
        ]
        result = save_draft(
            request_id=self.req.pk,
            actor=self.actor,
            expected_version=self.req.version,
            members=members,
            finish=True,
        )
        self.assertEqual(result.completion["final_members"], 2)
        self.assertFalse(can_acquire_roster_lock(shared=False))

    def test_deleting_draft_preserves_history(self):
        services.delete_draft(request_id=self.req.pk, actor=self.actor, expected_version=1)
        self.assertFalse(Request.objects.filter(pk=self.req.pk).exists())
        self.assertEqual(WorkwearEvent.objects.count(), 2)

    def test_current_personnel_number_does_not_change_snapshot(self):
        self.save()
        person = self.people[0]
        Employee.objects.filter(pk=person.pk).update(personnel_number="TEST-CORRECTED")
        self.assertEqual(
            RequestEmployee.objects.get(employee=person).snapshot_personnel_number,
            person.personnel_number,
        )

    def test_inactive_item_rejected(self):
        self.items[0].is_active = False
        self.items[0].save()
        with self.assertRaises(ValidationError):
            self.save()
        self.assertEqual(self.req.members.count(), 0)

    def test_invalid_sync_payloads(self):
        for members in (
            [{"employee_id": True, "item_ids": []}],
            [{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk] * 2}],
            [{"employee_id": self.people[0].pk, "item_ids": []}] * 2,
        ):
            with self.subTest(members=members), self.assertRaises(ValidationError):
                save_draft(
                    request_id=self.req.pk, actor=self.actor, expected_version=1, members=members
                )

    def test_repeat_validity_uses_calendar_days(self):
        self.save(finish=True)
        today = timezone.localdate()
        for item in self.items:
            pair = (self.people[0].pk, item.pk)
            self.assertIn(
                pair,
                scan_repeats(
                    pairs={pair}, as_of_date=today + timedelta(days=item.validity_days - 1)
                ),
            )
            self.assertNotIn(
                pair,
                scan_repeats(pairs={pair}, as_of_date=today + timedelta(days=item.validity_days)),
            )

    def test_repeat_validity_boundary_days(self):
        item = self.items[0]
        issue_date = timezone.localdate() - timedelta(days=item.validity_days + 10)
        make_historical_request(
            employee=self.people[0],
            item=item,
            actor=self.actor,
            issue_date=issue_date,
        )
        pair = (self.people[0].pk, item.pk)
        cases = (
            (0, item.validity_days),
            (item.validity_days - 1, 1),
            (item.validity_days, None),
            (item.validity_days + 1, None),
        )

        for elapsed_days, expected_remaining in cases:
            with self.subTest(elapsed_days=elapsed_days):
                warnings = scan_repeats(
                    pairs={pair},
                    as_of_date=issue_date + timedelta(days=elapsed_days),
                )
                warning = warnings.get(pair)
                if expected_remaining is None:
                    self.assertNotIn(pair, warnings)
                    continue

                self.assertIsNotNone(warning)
                self.assertEqual(warning.elapsed_days, elapsed_days)
                self.assertEqual(warning.validity_days, item.validity_days)
                self.assertEqual(warning.remaining_days, expected_remaining)

    def test_historical_request_counts_as_previous_issue(self):
        today = timezone.localdate()
        issue_date = today - timedelta(days=120)
        historical = make_historical_request(
            employee=self.people[0],
            item=self.items[0],
            actor=self.actor,
            issue_date=issue_date,
        )
        pair = (self.people[0].pk, self.items[0].pk)
        warning = scan_repeats(pairs={pair}, as_of_date=today)[pair]

        self.assertEqual(warning.previous_request_id, historical.pk)
        self.assertEqual(warning.previous_request_date, issue_date)
        self.assertEqual(warning.elapsed_days, 120)
        self.assertEqual(
            warning.remaining_days,
            self.items[0].validity_days - 120,
        )

    def test_latest_issue_date_wins_between_closed_and_historical(self):
        today = timezone.localdate()
        old_created_at = timezone.now() - timedelta(days=210)
        old_completed_at = timezone.now() - timedelta(days=200)

        with patch("workwear.services.timezone.now", return_value=old_created_at):
            previous = services.create_request(
                organization_id=self.people[0].organization_id,
                actor=self.actor,
            )
        with patch("workwear.services.timezone.now", return_value=old_completed_at):
            save_draft(
                request_id=previous.pk,
                actor=self.actor,
                expected_version=previous.version,
                members=[
                    {
                        "employee_id": self.people[0].pk,
                        "item_ids": [self.items[0].pk],
                    }
                ],
                finish=True,
            )

        issue_date = today - timedelta(days=100)
        historical = make_historical_request(
            employee=self.people[0],
            item=self.items[0],
            actor=self.actor,
            issue_date=issue_date,
        )
        pair = (self.people[0].pk, self.items[0].pk)
        warning = scan_repeats(pairs={pair}, as_of_date=today)[pair]

        self.assertEqual(warning.previous_request_id, historical.pk)
        self.assertEqual(warning.elapsed_days, 100)

    def test_future_historical_date_does_not_hide_previous_issue(self):
        self.save(finish=True, people=[self.people[0]], items=[self.items[0]])
        today = timezone.localdate()
        make_historical_request(
            employee=self.people[0],
            item=self.items[0],
            actor=self.actor,
            issue_date=today + timedelta(days=2),
        )
        pair = (self.people[0].pk, self.items[0].pk)
        warning = scan_repeats(pairs={pair}, as_of_date=today)[pair]
        self.assertEqual(warning.previous_request_id, self.req.pk)

    def test_repeat_warning_does_not_block_new_assignment(self):
        self.save(finish=True)
        other = services.create_request(organization_id=make_organization().pk, actor=self.actor)
        result = save_draft(
            request_id=other.pk,
            actor=self.actor,
            expected_version=1,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
            finish=True,
        )
        self.assertEqual(result.completion["final_assignments"], 1)

    def test_future_local_date_does_not_hide_previous_issue(self):
        self.save(finish=True)
        other = services.create_request(organization_id=make_organization().pk, actor=self.actor)
        future = timezone.now() + timedelta(days=2)
        with patch("workwear.services.timezone.now", return_value=future):
            save_draft(
                request_id=other.pk,
                actor=self.actor,
                expected_version=1,
                members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
                finish=True,
            )
        warning = scan_repeats(pairs={(self.people[0].pk, self.items[0].pk)})[
            (self.people[0].pk, self.items[0].pk)
        ]
        self.assertEqual(warning.previous_request_id, self.req.pk)


class ScaleTests(TestCase):
    """Проверяем предельный набор из 30 вымышленных позиций."""

    def test_thousand_employees_thirty_thousand_assignments(self):
        actor, snapshot = make_user(), make_import(employee_count=1000)
        people, items = make_employees(snapshot, 1000), make_items(30)
        req = services.create_request(organization_id=make_organization().pk, actor=actor)
        members = [{"employee_id": e.pk, "item_ids": [i.pk for i in items]} for e in people]
        started = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            result = save_draft(
                request_id=req.pk, actor=actor, expected_version=1, members=members, finish=True
            )
        self.assertEqual(result.completion["final_members"], 1000)
        self.assertEqual(result.completion["final_assignments"], 30000)
        print(
            f"\nСохранение и завершение 1000 × 30: {perf_counter() - started:.2f} с; SQL-запросов: {len(queries)}"
        )
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=req.pk,
                actor=actor,
                expected_version=result.version,
                members=members + members[:1],
            )
