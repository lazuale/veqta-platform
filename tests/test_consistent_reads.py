"""Проверяем, что карточка заявки возвращает один снимок при параллельной записи."""
from django.db import connection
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

        def update_after_detail_query(execute, sql, params, many, context):
            nonlocal changed
            result = execute(sql, params, many, context)
            if not changed and "workwear_requestemployee" in sql and "workwear_requestassignment" in sql:
                changed = True
                other = connection.copy()
                try:
                    with other.cursor() as cursor:
                        cursor.execute(
                            "UPDATE workwear_request SET version = version + 1 WHERE id = %s",
                            [request.pk],
                        )
                        cursor.execute(
                            "UPDATE workwear_requestemployee SET snapshot_full_name = %s WHERE request_id = %s",
                            ["Новое ФИО", request.pk],
                        )
                finally:
                    other.close()
            return result

        with connection.execute_wrapper(update_after_detail_query):
            response = client.get(f"/workwear/api/requests/{request.pk}/")

        self.assertTrue(changed, "Карточка должна загружаться одним запросом с составом")
        self.assertEqual(response.status_code, 200)
        body = response.json()["request"]
        self.assertEqual(body["version"], 2)
        self.assertEqual(body["members"][0]["full_name"], people[0].full_name)
        current = RequestEmployee.objects.get(request_id=request.pk)
        request.refresh_from_db()
        self.assertEqual(request.version, 3)
        self.assertEqual(current.snapshot_full_name, "Новое ФИО")
