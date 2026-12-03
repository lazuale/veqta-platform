"""Проверяем, что карточка заявки читает заголовок и состав одним запросом."""
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from workwear import services
from workwear.sync import save_draft

from .factories import make_employees, make_import, make_items, make_user


@override_settings(ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"])
class RequestDetailSnapshotTests(TestCase):
    def test_detail_reads_header_and_members_in_one_statement(self):
        actor = make_user()
        snapshot = make_import(employee_count=2)
        people = make_employees(snapshot, count=2)
        item = make_items(1)[0]
        request = services.create_request(
            organization_id=people[0].organization_id, actor=actor,
        )
        save_draft(
            request_id=request.pk, actor=actor, expected_version=request.version,
            members=[{"employee_id": people[0].pk, "item_ids": [item.pk]}],
            finish=False,
        )
        client = Client()
        client.force_login(actor)

        with CaptureQueriesContext(connection) as captured:
            response = client.get(f"/workwear/api/requests/{request.pk}/")

        detail_queries = [
            query["sql"] for query in captured.captured_queries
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
