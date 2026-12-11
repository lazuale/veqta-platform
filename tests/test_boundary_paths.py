"""Проверяем реальные граничные случаи поиска, повторов и изменения заявок."""

from datetime import date, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from workwear import services
from workwear.eligibility import require_current
from workwear.employee_lookup import (
    _candidate_rows,
    _lookup,
    _matching_candidates,
    employee_data,
    resolve_many,
)
from workwear.models import Employee, WorkwearItem
from workwear.repeats import scan_repeats
from workwear.services import save_draft

from .factories import make_employees, make_import, make_items, make_organization, make_user


class BoundaryPathsTests(TestCase):
    def setUp(self):
        self.actor = make_user()
        self.import_record = make_import()
        self.people = make_employees(self.import_record)
        self.items = make_items()
        self.organization = self.people[0].organization
        self.request = services.create_request(
            organization_id=self.organization.pk,
            actor=self.actor,
        )

    def test_search_without_import_and_ambiguous_numbers(self):
        unavailable = resolve_many(
            lines=["  TEST-00000  "],
            organization_id=self.organization.pk,
            latest=None,
            already=set(),
        )
        self.assertEqual(unavailable[0]["status"], "import_unavailable")
        self.assertEqual(unavailable[0]["input"], "TEST-00000")

        Employee.objects.filter(pk__in=[person.pk for person in self.people]).update(
            full_name="Совпадающий сотрудник",
        )
        older = make_import(
            employee_count=1,
            accepted_at=self.import_record.accepted_at - timedelta(days=1),
            source_export_date=self.import_record.source_export_date,
        )
        stale = Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="OLD-1234",
            full_name="Устаревший сотрудник",
            organization=self.organization,
            last_seen_import=older,
        )
        results = resolve_many(
            lines=["Совпадающий сотрудник", "0000", "Устаревший сотрудник", "Нет совпадений"],
            organization_id=self.organization.pk,
            latest=self.import_record,
            already=set(),
        )
        self.assertEqual(
            [result["status"] for result in results],
            ["ambiguous", "matched", "outdated", "not_found"],
        )
        self.assertEqual(results[0]["candidate_count"], 2)
        self.assertEqual(results[1]["candidates"][0]["id"], self.people[0].pk)
        self.assertEqual(results[2]["candidates"], [])
        self.assertEqual(stale.last_seen_import_id, older.pk)

    def test_resolve_keeps_normalization_order_limit_and_status(self):
        snapshot = make_import(employee_count=13)
        people = Employee.objects.bulk_create(
            [
                Employee(
                    employee_guid=uuid4(),
                    personnel_number=f"LOAD-{index:05d}",
                    full_name="Семён  Тестовый" if index % 2 else "Семен Тестовый",
                    organization=self.organization,
                    last_seen_import=snapshot,
                    position_name="Должность",
                    department_name="Подразделение",
                )
                for index in range(12)
            ]
        )
        ordered = list(
            Employee.objects.filter(pk__in=[p.pk for p in people]).select_related("organization")
        )
        other = make_organization("Другая организация")
        Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="ZZ-00999",
            full_name="Другой сотрудник",
            organization=other,
            last_seen_import=snapshot,
        )
        chosen = people[0]
        with CaptureQueriesContext(connection) as captured:
            results = resolve_many(
                lines=[
                    "  СЕМЕН ТЕСТОВЫЙ ",
                    chosen.personnel_number,
                    chosen.personnel_number,
                    "ZZ999",
                    "Нет совпадения",
                ],
                organization_id=self.organization.pk,
                latest=snapshot,
                already=set(),
            )
        self.assertEqual(
            [r["status"] for r in results],
            ["ambiguous", "matched", "duplicate", "other_organization", "not_found"],
        )
        self.assertEqual(results[0]["candidate_count"], 12, repr(captured.captured_queries))
        self.assertEqual(
            results[0]["candidates"], [employee_data(p, snapshot.pk) for p in ordered[:10]]
        )
        self.assertEqual(
            results[1]["candidates"],
            [
                employee_data(
                    Employee.objects.select_related("organization").get(pk=chosen.pk), snapshot.pk
                )
            ],
        )
        self.assertEqual(
            resolve_many(
                lines=[chosen.personnel_number],
                organization_id=self.organization.pk,
                latest=snapshot,
                already={chosen.pk},
            )[0]["status"],
            "included",
        )

    def test_bulk_lookup_supports_surname_and_initials(self):
        snapshot = make_import(employee_count=3)
        people = Employee.objects.bulk_create(
            [
                Employee(
                    employee_guid=uuid4(),
                    personnel_number="SYN-0001",
                    full_name="Тестовый Иван Иванович",
                    organization=self.organization,
                    last_seen_import=snapshot,
                ),
                Employee(
                    employee_guid=uuid4(),
                    personnel_number="SYN-0002",
                    full_name="Тестовый Пётр Петрович",
                    organization=self.organization,
                    last_seen_import=snapshot,
                ),
                Employee(
                    employee_guid=uuid4(),
                    personnel_number="SYN-0003",
                    full_name="Проверочный Павел Петрович",
                    organization=self.organization,
                    last_seen_import=snapshot,
                ),
            ]
        )

        lines = ["Тестовый", "Тестовый И.И.", "Тестовый П.П.", "Проверочный"]
        lookups = [_lookup(line) for line in lines]
        self.assertEqual(
            [item["surname"] for item in lookups],
            ["тестовый", "тестовый", "тестовый", "проверочный"],
        )
        direct_count = Employee.objects.filter(
            organization_id=self.organization.pk,
            last_seen_import_id=snapshot.pk,
            full_name__contains="Тестовый",
        ).count()
        self.assertEqual(direct_count, 2)
        with CaptureQueriesContext(connection) as candidate_queries:
            candidates = _candidate_rows(
                lookups,
                organization_id=self.organization.pk,
                latest_id=snapshot.pk,
            )
        self.assertEqual(
            len(candidates),
            3,
            f"{lookups!r}\n{candidate_queries.captured_queries!r}",
        )
        self.assertEqual(
            [len(_matching_candidates(candidates, item)) for item in lookups],
            [2, 1, 1, 1],
            repr(lookups),
        )

        with CaptureQueriesContext(connection) as captured:
            results = resolve_many(
                lines=lines,
                organization_id=self.organization.pk,
                latest=snapshot,
                already=set(),
            )

        self.assertEqual(
            [result["status"] for result in results],
            ["ambiguous", "matched", "matched", "matched"],
        )
        self.assertEqual(results[0]["candidate_count"], 2)
        self.assertEqual(
            {candidate["id"] for candidate in results[0]["candidates"]},
            {people[0].pk, people[1].pk},
        )
        self.assertEqual(results[1]["candidates"][0]["id"], people[0].pk)
        self.assertEqual(results[2]["candidates"][0]["id"], people[1].pk)
        self.assertEqual(results[3]["candidates"][0]["id"], people[2].pk)
        self.assertLessEqual(len(captured), 2)

    def test_initials_do_not_match_incomplete_directory_name(self):
        snapshot = make_import(employee_count=1)
        Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="SYN-9002",
            full_name="Сидоров Иван",
            organization=self.organization,
            last_seen_import=snapshot,
        )
        result = resolve_many(
            lines=["Сидоров И.И."],
            organization_id=self.organization.pk,
            latest=snapshot,
            already=set(),
        )[0]
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["candidates"], [])

    def test_hyphenated_surname_is_independent_of_neighboring_lookup(self):
        snapshot = make_import(employee_count=1)
        person = Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="SYN-9001",
            full_name="Семёнов–Ежев Иван Иванович",
            organization=self.organization,
            last_seen_import=snapshot,
        )
        full_name = "Семенов-Ежев Иван Иванович"
        single = resolve_many(
            lines=[full_name],
            organization_id=self.organization.pk,
            latest=snapshot,
            already=set(),
        )[0]
        self.assertEqual(single["status"], "matched")
        self.assertEqual(single["candidates"][0]["id"], person.pk)

        for lines, index in (
            ([full_name, "SYN-9001"], 0),
            (["SYN-9001", full_name], 1),
        ):
            with self.subTest(lines=lines):
                result = resolve_many(
                    lines=lines,
                    organization_id=self.organization.pk,
                    latest=snapshot,
                    already=set(),
                )
                self.assertEqual(result[index]["candidates"][0]["id"], person.pk)

    def test_exact_short_personnel_number_precedes_suffix_matches(self):
        snapshot = make_import(employee_count=2)
        exact = Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="1234",
            full_name="Точный Номер Сотрудник",
            organization=self.organization,
            last_seen_import=snapshot,
        )
        Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="TEST-01234",
            full_name="Совпадение По Окончанию",
            organization=self.organization,
            last_seen_import=snapshot,
        )
        result = resolve_many(
            lines=["1234"],
            organization_id=self.organization.pk,
            latest=snapshot,
            already=set(),
        )[0]
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["candidates"][0]["id"], exact.pk)

    def test_short_numeric_lookup_does_not_match_suffix_only(self):
        snapshot = make_import(employee_count=2)
        Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="TEST-00123",
            full_name="Совпадение по окончанию",
            organization=self.organization,
            last_seen_import=snapshot,
        )
        result = resolve_many(
            lines=["123"],
            organization_id=self.organization.pk,
            latest=snapshot,
            already=set(),
        )[0]
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["candidates"], [])

        exact = Employee.objects.create(
            employee_guid=uuid4(),
            personnel_number="123",
            full_name="Точный короткий номер",
            organization=self.organization,
            last_seen_import=snapshot,
        )
        result = resolve_many(
            lines=["123"],
            organization_id=self.organization.pk,
            latest=snapshot,
            already=set(),
        )[0]
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["candidates"][0]["id"], exact.pk)

    def test_surname_query_size_grows_linearly(self):
        with CaptureQueriesContext(connection) as captured:
            _candidate_rows(
                [_lookup("е" * 12)],
                organization_id=self.organization.pk,
                latest_id=self.import_record.pk,
            )
        self.assertEqual(len(captured), 1)
        self.assertLess(len(captured[0]["sql"]), 10_000)

    def test_history_filters_unrequested_pairs_and_handles_max_date(self):
        people, items = self.people, self.items
        save_draft(
            request_id=self.request.pk,
            actor=self.actor,
            expected_version=1,
            finish=True,
            members=[
                {"employee_id": people[0].pk, "item_ids": [items[0].pk]},
                {"employee_id": people[1].pk, "item_ids": [items[1].pk]},
            ],
        )
        crossed = {(people[0].pk, items[1].pk), (people[1].pk, items[0].pk)}
        self.assertEqual(scan_repeats(pairs=crossed), {})
        self.assertEqual(
            scan_repeats(
                pairs={(people[0].pk, items[0].pk)},
                as_of_date=date.max,
            ),
            {},
        )

    def test_repeat_scan_rejects_invalid_dates_and_pairs(self):
        for options in (
            {"pairs": {(self.people[0].pk, self.items[0].pk)}, "as_of_date": "bad"},
            {"pairs": {(self.people[0].pk, self.items[0].pk)}, "as_of_date": datetime(2026, 1, 1)},
            {"pairs": {(True, self.items[0].pk)}},
            {"pairs": {(self.people[0].pk, 99999999)}},
            {"pairs": {(0, self.items[0].pk)}},
        ):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                scan_repeats(**options)

    def test_assignment_only_sync_does_not_read_employee_directory(self):
        snapshot = make_import(employee_count=3)
        people = make_employees(snapshot, count=3, organization=self.organization)
        initial = save_draft(
            request_id=self.request.pk,
            actor=self.actor,
            expected_version=1,
            members=[
                {
                    "employee_id": people[0].pk,
                    "item_ids": [self.items[0].pk],
                }
            ],
        )
        with CaptureQueriesContext(connection) as captured:
            changed = save_draft(
                request_id=self.request.pk,
                actor=self.actor,
                expected_version=initial.version,
                members=[
                    {
                        "employee_id": people[0].pk,
                        "item_ids": [self.items[0].pk, self.items[1].pk],
                    }
                ],
            )
        self.assertTrue(changed.changed)
        employee_queries = [
            query["sql"] for query in captured if 'FROM "workwear_employee"' in query["sql"]
        ]
        self.assertEqual(employee_queries, [])

    def test_full_sync_removes_members_and_assignments(self):
        initial = save_draft(
            request_id=self.request.pk,
            actor=self.actor,
            expected_version=1,
            members=[
                {
                    "employee_id": self.people[0].pk,
                    "item_ids": [self.items[0].pk, self.items[1].pk],
                },
                {"employee_id": self.people[1].pk, "item_ids": [self.items[0].pk]},
            ],
        )
        changed = save_draft(
            request_id=self.request.pk,
            actor=self.actor,
            expected_version=initial.version,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
        )
        self.assertTrue(changed.changed)
        self.assertEqual(changed.version, initial.version + 1)
        self.assertEqual(self.request.members.count(), 1)
        self.assertEqual(self.request.members.get().assignments.count(), 1)

    def test_services_and_sync_reject_invalid_versions_and_members(self):
        with self.assertRaises(ValidationError):
            services.create_request(organization_id=True, actor=self.actor)
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=self.request.pk,
                actor=self.actor,
                expected_version=1,
                members=[{"employee_id": True, "item_ids": []}],
            )
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=self.request.pk,
                actor=self.actor,
                expected_version=1,
                members=[{"employee_id": 99999999, "item_ids": []}],
            )
        with self.assertRaises(ValidationError):
            save_draft(request_id=self.request.pk, actor=self.actor, expected_version=0, members=[])

    def test_sync_validates_missing_employee_item_and_finish_type(self):
        cases = (
            ([{"employee_id": 99999999, "item_ids": []}], False),
            ([{"employee_id": self.people[0].pk, "item_ids": [99999999]}], False),
            ([{"employee_id": self.people[0].pk}], False),
            ([], "yes"),
        )
        for members, finish in cases:
            with self.subTest(members=members, finish=finish), self.assertRaises(ValidationError):
                save_draft(
                    request_id=self.request.pk,
                    actor=self.actor,
                    expected_version=1,
                    members=members,
                    finish=finish,
                )
        self.assertEqual(self.request.members.count(), 0)

    def test_eligibility_and_reopen_reason_guards(self):
        with self.assertRaises(ValidationError):
            require_current(self.people[0], organization_id=self.organization.pk, latest=None)
        completed = save_draft(
            request_id=self.request.pk,
            actor=self.actor,
            expected_version=1,
            finish=True,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
        )
        for reason in (None, "x" * 501):
            with self.subTest(reason=reason), self.assertRaises(ValidationError):
                services.reopen_request(
                    request_id=self.request.pk,
                    actor=self.actor,
                    expected_version=completed.version,
                    reason=reason,
                )

    def test_assignment_limit_and_duplicate_detection(self):
        extra_items = [
            WorkwearItem.objects.create(
                code=f"BOUND-{index}",
                name=f"Тестовая позиция {index}",
                category="Проверка ограничения",
                validity_days=365,
            )
            for index in range(29)
        ]
        all_allowed = self.items + extra_items[:28]
        result = save_draft(
            request_id=self.request.pk,
            actor=self.actor,
            expected_version=1,
            members=[
                {"employee_id": self.people[0].pk, "item_ids": [item.pk for item in all_allowed]}
            ],
        )
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=self.request.pk,
                actor=self.actor,
                expected_version=result.version,
                members=[
                    {
                        "employee_id": self.people[0].pk,
                        "item_ids": [all_allowed[0].pk, all_allowed[0].pk],
                    }
                ],
            )
        with self.assertRaises(ValidationError):
            save_draft(
                request_id=self.request.pk,
                actor=self.actor,
                expected_version=result.version,
                members=[
                    {
                        "employee_id": self.people[0].pk,
                        "item_ids": [item.pk for item in all_allowed + [extra_items[-1]]],
                    }
                ],
            )
        self.assertEqual(self.request.members.get().assignments.count(), 30)

    def test_short_personnel_number_is_not_indexed_by_suffix(self):
        person = self.people[0]
        Employee.objects.filter(pk=person.pk).update(personnel_number="A")
        matched = resolve_many(
            lines=["A"],
            organization_id=self.organization.pk,
            latest=self.import_record,
            already=set(),
        )
        self.assertEqual(matched[0]["status"], "matched")

    def test_member_count_limit_applies_to_full_composition(self):
        snapshot = make_import(employee_count=3)
        people = make_employees(snapshot, count=3, organization=self.organization)
        first_members = [{"employee_id": person.pk, "item_ids": []} for person in people[:2]]
        with patch("workwear.services.MAX_REQUEST_MEMBERS", 2):
            first = save_draft(
                request_id=self.request.pk,
                actor=self.actor,
                expected_version=1,
                members=first_members,
            )
            additional = people[2]
            with self.assertRaises(ValidationError):
                save_draft(
                    request_id=self.request.pk,
                    actor=self.actor,
                    expected_version=first.version,
                    members=first_members + [{"employee_id": additional.pk, "item_ids": []}],
                )
        self.assertEqual(self.request.members.count(), 2)

    def test_candidate_rows_without_lookups_returns_empty_without_query(self):
        with CaptureQueriesContext(connection) as captured:
            candidates = _candidate_rows([])
        self.assertEqual(candidates, [])
        self.assertEqual(len(captured), 0)
