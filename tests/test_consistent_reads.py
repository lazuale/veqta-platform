"""Проверяем согласованное чтение карточки и состава заявки."""

from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from workwear import services
from workwear.services import save_draft

from .factories import make_employees, make_import, make_items, make_user


@override_settings(ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"])
class RequestDetailSnapshotTests(TestCase):
    def test_detail_reads_header_and_members_in_one_statement(self):
        actor = make_user()
        snapshot = make_import(employee_count=2)
        people = make_employees(snapshot, count=2)
        item = make_items(1)[0]
        request = services.create_request(
            organization_id=people[0].organization_id,
            actor=actor,
        )
        save_draft(
            request_id=request.pk,
            actor=actor,
            expected_version=request.version,
            members=[{"employee_id": people[0].pk, "item_ids": [item.pk]}],
            finish=False,
        )
        client = Client()
        client.force_login(actor)

        with CaptureQueriesContext(connection) as captured:
            response = client.get(f"/workwear/api/requests/{request.pk}/")

        detail_queries = [
            query["sql"]
            for query in captured.captured_queries
            if '"workwear_request"' in query["sql"]
        ]
        self.assertEqual(len(detail_queries), 1)
        self.assertIn("workwear_requestemployee", detail_queries[0])
        self.assertIn("workwear_requestassignment", detail_queries[0])
        self.assertEqual(response.status_code, 200)
        body = response.json()["request"]
        self.assertEqual(body["version"], 2)
        self.assertEqual(body["members"][0]["employee_id"], people[0].pk)
        self.assertEqual(body["members"][0]["full_name"], people[0].full_name)
        self.assertEqual(body["members"][0]["assignments"][0]["item_id"], item.pk)
        with CaptureQueriesContext(connection) as compact_captured:
            compact = client.get(
                f"/workwear/api/requests/{request.pk}/", {"view": "composition"}
            )
        composition_queries = [
            query["sql"]
            for query in compact_captured.captured_queries
            if '"workwear_request"' in query["sql"]
        ]
        self.assertEqual(len(composition_queries), 1)
        self.assertIn("workwear_requestemployee", composition_queries[0])
        self.assertIn("workwear_requestassignment", composition_queries[0])
        self.assertNotIn("created_by_id", composition_queries[0])
        self.assertNotIn("snapshot_item_code", composition_queries[0])
        self.assertIn("no-store", compact.headers["Cache-Control"])
        self.assertEqual(
            compact.json(),
            {
                "version": body["version"],
                "members": [body["members"][0] | {"assignments": [0]}],
                "snapshots": [[item.pk, item.name, item.category, item.validity_days]],
            },
        )

    def test_closed_composition_limits_member_join_to_one_page(self):
        actor = make_user()
        people = make_employees(make_import(employee_count=42), count=42)
        items = make_items(2)
        request = services.create_request(organization_id=people[0].organization_id, actor=actor)
        completion = save_draft(
            request_id=request.pk,
            actor=actor,
            expected_version=request.version,
            members=[
                {"employee_id": person.pk, "item_ids": [item.pk for item in items]}
                for person in people
            ],
            finish=True,
        )
        self.client.force_login(actor)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(f"/workwear/requests/{request.pk}/", {"page": 2})

        page = response.context["page"]
        self.assertEqual(page.paginator.count, 42)
        self.assertEqual(response.context["record"]["version"], completion.version)
        self.assertEqual(
            [member["employee_id"] for member in page], [person.pk for person in people[40:]]
        )
        self.assertTrue(all(len(member["assignments"]) == 2 for member in page))
        assignment_queries = [
            query["sql"]
            for query in captured.captured_queries
            if '"workwear_requestassignment"' in query["sql"]
        ]
        self.assertEqual(len(assignment_queries), 1)
        self.assertIn("LIMIT 2 OFFSET 40", assignment_queries[0])

    def test_viewer_can_open_empty_draft(self):
        actor = make_user()
        person = make_employees(make_import(employee_count=1), count=1)[0]
        request = services.create_request(organization_id=person.organization_id, actor=actor)
        reader = make_user(administrator=False)
        reader.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="workwear",
                codename="view_request",
            )
        )
        self.client.force_login(reader)
        response = self.client.get(f"/workwear/requests/{request.pk}/")
        self.assertContains(response, "В заявке пока нет сотрудников.")
        self.assertEqual(response.context["page"].paginator.count, 0)

    def test_empty_composition_after_removing_all_members(self):
        actor = make_user()
        person = make_employees(make_import(employee_count=1), count=1)[0]
        request = services.create_request(organization_id=person.organization_id, actor=actor)
        populated = save_draft(
            request_id=request.pk,
            actor=actor,
            expected_version=request.version,
            members=[{"employee_id": person.pk, "item_ids": []}],
        )
        emptied = save_draft(
            request_id=request.pk,
            actor=actor,
            expected_version=populated.version,
            members=[],
        )
        self.client.force_login(actor)

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(
                f"/workwear/api/requests/{request.pk}/", {"view": "composition"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"version": emptied.version, "members": [], "snapshots": []},
        )
        composition_queries = [
            query["sql"]
            for query in captured.captured_queries
            if '"workwear_request"' in query["sql"]
        ]
        self.assertEqual(len(composition_queries), 1)

        missing = self.client.get(
            "/workwear/api/requests/9223372036854775807/", {"view": "composition"}
        )
        self.assertEqual(missing.status_code, 404)

    def test_reopening_during_page_read_uses_current_version_and_full_draft(self):
        actor = make_user()
        people = make_employees(make_import(employee_count=42), count=42)
        item = make_items(1)[0]
        request = services.create_request(organization_id=people[0].organization_id, actor=actor)
        completion = save_draft(
            request_id=request.pk,
            actor=actor,
            expected_version=request.version,
            members=[{"employee_id": person.pk, "item_ids": [item.pk]} for person in people],
            finish=True,
        )
        self.client.force_login(actor)
        reopened = None

        def reopen_before_join(execute, sql, params, many, context):
            nonlocal reopened
            if (
                reopened is None
                and '"page_members"' in sql
                and '"workwear_requestassignment"' in sql
            ):
                reopened = services.reopen_request(
                    request_id=request.pk,
                    actor=actor,
                    expected_version=completion.version,
                )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(reopen_before_join):
            response = self.client.get(f"/workwear/requests/{request.pk}/", {"page": 2})

        self.assertIsNotNone(reopened)
        self.assertTrue(response.context["editable"])
        self.assertEqual(response.context["record"]["version"], reopened.version)
        self.assertEqual(len(response.context["record"]["members"]), 42)
        self.assertEqual(len(response.context["page"].object_list), 2)
