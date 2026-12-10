"""Измеряем нагрузку на синтетических данных в одноразовой базе PostgreSQL."""

import json
import resource
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import UUID, uuid4

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from workwear import services
from workwear.employee_lookup import resolve_many
from workwear.importers.acceptance import accept, review
from workwear.importers.directories_1c import parse
from workwear.models import Employee, EmployeeImport
from workwear.repeats import scan_repeats
from workwear.services import save_draft

from .factories import make_employees, make_import, make_items, make_organization, make_user
from .test_import import make_sources


def measure(
    label,
    operation,
    *,
    table=None,
    max_plan_rows=None,
    forbid_sort=False,
    required_indexes=(),
    **profile,
):
    """Считаем вызовы SQL без накопления текстов запросов записи."""
    calls = 0
    selects = []
    peak_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    def observe(execute, sql, params, many, context):
        nonlocal calls
        calls += 1
        if table and isinstance(sql, str) and sql.lstrip().upper().startswith("SELECT"):
            if f'FROM "{table}"' in sql:
                selects.append((sql, params))
        return execute(sql, params, many, context)

    started = perf_counter()
    with connection.execute_wrapper(observe):
        result = operation()
    elapsed = perf_counter() - started
    peak_after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report = {
        "scenario": label,
        **profile,
        "seconds": round(elapsed, 6),
        "sql_calls": calls,
        "process_peak_before_kib": peak_before,
        "process_peak_after_kib": peak_after,
    }
    # План повторного выполнения не входит в время прикладной операции.
    # Не публикуем параметры запросов и строки справочника.

    def plan_nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from plan_nodes(child)

    plans = []
    used_indexes = set()
    with connection.cursor() as cursor:
        for sql, params in selects:
            cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
            (plan,) = cursor.fetchone()
            if isinstance(plan, str):
                plan = json.loads(plan)
            info = plan[0]
            root = info["Plan"]
            nodes = list(plan_nodes(root))
            if forbid_sort:
                sorts = [node for node in nodes if node["Node Type"] == "Sort"]
                assert not sorts, (label, sorts)
            indexes = sorted({node["Index Name"] for node in nodes if node.get("Index Name")})
            used_indexes.update(indexes)
            if max_plan_rows is not None:
                assert root["Actual Rows"] * root["Actual Loops"] <= max_plan_rows, (
                    label,
                    root["Actual Rows"],
                    max_plan_rows,
                )
            plans.append(
                {
                    "node": root["Node Type"],
                    "indexes": indexes,
                    "rows": root["Actual Rows"],
                    "loops": root["Actual Loops"],
                    "execution_ms": info["Execution Time"],
                    "shared_hit_blocks": root.get("Shared Hit Blocks", 0),
                    "shared_read_blocks": root.get("Shared Read Blocks", 0),
                    "temp_read_blocks": root.get("Temp Read Blocks", 0),
                    "temp_written_blocks": root.get("Temp Written Blocks", 0),
                }
            )
    if table and not plans:
        raise AssertionError(f"Не получен план запроса к {table}")
    missing_indexes = set(required_indexes) - used_indexes
    if missing_indexes:
        raise AssertionError(f"{label}: не использованы индексы {sorted(missing_indexes)}")
    report["indexes"] = sorted(used_indexes)
    report["plans"] = plans
    print("VEQTA_PERF " + json.dumps(report, ensure_ascii=False, sort_keys=True), flush=True)
    return result


class PerformanceTests(TestCase):
    def lookup_profile(self, size):
        actor = make_user()
        organization = make_organization()
        other = make_organization("Другая организация")
        snapshot = EmployeeImport.objects.create(
            employees_sha256=secrets.token_hex(32),
            positions_sha256=secrets.token_hex(32),
            units_sha256=secrets.token_hex(32),
            source_row_count=size,
            employee_count=size,
            source_export_date=timezone.localdate(),
        )
        for offset in range(0, size, 1000):
            Employee.objects.bulk_create(
                [
                    Employee(
                        employee_guid=UUID(int=i + 1),
                        personnel_number=f"LOAD-{i:08d}",
                        full_name=f"Синтетический сотрудник {i:08d}",
                        organization_id=organization.pk if i % 2 == 0 else other.pk,
                        last_seen_import_id=snapshot.pk,
                    )
                    for i in range(offset, min(offset + 1000, size))
                ],
                batch_size=1000,
            )
        Employee.objects.filter(personnel_number="LOAD-00000000").update(
            full_name="Контрольный Иван Иванович",
        )
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE public.workwear_employee")
        self.assertEqual(Employee.objects.count(), size)

        name_result = measure(
            "массовый подбор по фамилии и инициалам",
            lambda: resolve_many(
                lines=["Контрольный И.И."],
                organization_id=organization.pk,
                latest=snapshot,
                already=set(),
            ),
            table="workwear_employee",
            employees=size,
            input_count=1,
            max_plan_rows=1,
            forbid_sort=True,
            required_indexes=("ww_emp_name_trgm_idx",) if size >= 100_000 else (),
        )
        self.assertEqual([entry["status"] for entry in name_result], ["matched"])
        self.assertEqual(name_result[0]["candidates"][0]["full_name"], "Контрольный Иван Иванович")

        for count in (1, 100):
            lines = [f"LOAD-{i * 2:08d}" for i in range(count)]
            results = measure(
                "массовый подбор",
                lambda: resolve_many(
                    lines=lines,
                    organization_id=organization.pk,
                    latest=snapshot,
                    already=set(),
                ),
                table="workwear_employee",
                employees=size,
                input_count=count,
                forbid_sort=True,
            )
            self.assertEqual([entry["status"] for entry in results], ["matched"] * count)
            self.assertEqual(
                [entry["candidates"][0]["personnel_number"] for entry in results], lines
            )

        mixed_lines = ["Контрольный И.И.", *[f"LOAD-{i * 2:08d}" for i in range(1, 100)]]
        mixed_result = measure(
            "смешанный массовый подбор",
            lambda: resolve_many(
                lines=mixed_lines,
                organization_id=organization.pk,
                latest=snapshot,
                already=set(),
            ),
            table="workwear_employee",
            employees=size,
            input_count=len(mixed_lines),
            max_plan_rows=len(mixed_lines),
            forbid_sort=True,
        )
        self.assertEqual(
            [entry["status"] for entry in mixed_result], ["matched"] * len(mixed_lines)
        )
        self.assertEqual(mixed_result[0]["candidates"][0]["full_name"], "Контрольный Иван Иванович")

        self.client.force_login(actor)
        response = measure(
            "поиск в интерфейсе",
            lambda: self.client.get(
                "/workwear/api/ui/employees/",
                {"organization_id": organization.pk, "q": "LOAD-00000000"},
            ),
            table="workwear_employee",
            employees=size,
            input_count=1,
            required_indexes=("ww_emp_number_trgm_idx",) if size >= 100_000 else (),
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["results"][0]["personnel_number"], "LOAD-00000000")

    def test_lookup_10000(self):
        self.lookup_profile(10_000)

    def test_lookup_100000(self):
        self.lookup_profile(100_000)

    def test_repeats_dense_and_sparse(self):
        actor, snapshot = make_user(), make_import(employee_count=300)
        people, items = make_employees(snapshot, 300), make_items(30)
        req = services.create_request(organization_id=people[0].organization_id, actor=actor)
        result = save_draft(
            request_id=req.pk,
            actor=actor,
            expected_version=1,
            finish=True,
            members=[{"employee_id": p.pk, "item_ids": [i.pk for i in items]} for p in people],
        )
        self.assertEqual(result.completion["final_assignments"], 9000)
        with connection.cursor() as cursor:
            for table in (
                "workwear_request",
                "workwear_requestemployee",
                "workwear_requestassignment",
            ):
                cursor.execute(f"ANALYZE public.{table}")
        dense = {(p.pk, i.pk) for p in people[:40] for i in items}
        sparse = {(p.pk, items[index % len(items)].pk) for index, p in enumerate(people)}
        for label, pairs in (("плотные пары", dense), ("разреженные пары", sparse)):
            warnings = measure(
                label,
                lambda: scan_repeats(pairs=pairs),
                table="workwear_requestassignment",
                requested_pairs=len(pairs),
                historical_assignments=9000,
                max_plan_rows=len(pairs),
            )
            self.assertEqual(set(warnings), pairs)
            self.assertTrue(all(w.previous_request_id == req.pk for w in warnings.values()))

    def test_import_10000(self):
        size = 10_000
        people = [
            (str(uuid4()), f"LOAD-{i:08d}", f"Синтетический сотрудник {i:08d}") for i in range(size)
        ]
        day = timezone.localdate()
        with TemporaryDirectory() as directory:
            path = Path(directory)
            make_sources(path, people=people)
            source_bytes = sum(p.stat().st_size for p in path.glob("*.csv"))
            batch = measure(
                "разбор импорта", lambda: parse(path), employees=size, source_bytes=source_bytes
            )
            initial = measure(
                "первичная публикация",
                lambda: accept(
                    batch,
                    source_export_date=day,
                    expected_employee_count=size,
                    expected_previous_import_id=0,
                ),
                employees=size,
            )
            self.assertEqual((initial.created, initial.current), (size, size))
            first_guid = UUID(people[0][0])
            first_id = Employee.objects.get(employee_guid=first_guid).pk
            people[0] = (people[0][0], people[0][1], "Исправленный синтетический сотрудник")
            make_sources(path, people=people)
            del batch
            batch = measure("разбор повторной выгрузки", lambda: parse(path), employees=size)
            checked = measure("проверка повторной выгрузки", lambda: review(batch), employees=size)
            self.assertEqual(checked.missing_current_count, 0)
            updated = measure(
                "повторная публикация",
                lambda: accept(
                    batch,
                    source_export_date=day,
                    expected_employee_count=size,
                    expected_previous_import_id=initial.import_id,
                ),
                employees=size,
            )
            self.assertEqual((updated.created, updated.updated, updated.current), (0, size, size))
            self.assertEqual(Employee.objects.count(), size)
            first = Employee.objects.get(employee_guid=first_guid)
            self.assertEqual(first.pk, first_id)
            self.assertEqual(first.full_name, people[0][2])
