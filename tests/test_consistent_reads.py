"""Проверяем, что карточка заявки возвращает один снимок при параллельной записи."""
from concurrent.futures import ThreadPoolExecutor

from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase, override_settings

from workwear import services
from workwear.models import RequestEmployee
from workwear.sync import save_draft

from .factories import make_employees, make_import, make_items, make_user


@override_settings(ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"])
class RequestDetailSnapshotTests(TransactionTestCase):
    def test_detail_does_not_mix_header_and_members_from_different_versions(self):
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
        changed = False

        def update_concurrently():
            close_old_connections()
            try:
                save_draft(
                    request_id=request.pk, actor=actor, expected_version=2,
                    members=[{"employee_id": people[1].pk, "item_ids": [item.pk]}],
                    finish=False,
                )
            finally:
                close_old_connections()

        def update_after_detail_query(execute, sql, params, many, context):
            nonlocal changed
            result = execute(sql, params, many, context)
            if not changed and "workwear_requestemployee" in sql and "workwear_requestassignment" in sql:
                changed = True
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(update_concurrently).result()
            return result

        with connection.execute_wrapper(update_after_detail_query):
            response = client.get(f"/workwear/api/requests/{request.pk}/")

        self.assertTrue(changed, "Карточка должна загружаться одним запросом с составом")
        self.assertEqual(response.status_code, 200)
        body = response.json()["request"]
        self.assertEqual(body["version"], 2)
        self.assertEqual(body["members"][0]["employee_id"], people[0].pk)
        self.assertEqual(body["members"][0]["full_name"], people[0].full_name)
        current = RequestEmployee.objects.get(request_id=request.pk)
        request.refresh_from_db()
        self.assertEqual(request.version, 3)
        self.assertEqual(current.employee_id, people[1].pk)
