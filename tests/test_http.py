"""Проверяем вход, права, CSRF и HTTP API."""

import json
import re
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.exceptions import RequestDataTooBig, ValidationError
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from workwear import services
from workwear.employee_lookup import resolve_many
from workwear.filters import query_organization_id
from workwear.http import payload
from workwear.limits import MAX_JSON_BYTES, MAX_SYNC_JSON_BYTES
from workwear.models import Employee, EmployeeImport, Request, WorkwearEvent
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


@override_settings(ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"])
class HttpTests(TestCase):
    def setUp(self):
        self.actor = make_user()
        self.client.force_login(self.actor)
        snapshot = make_import(employee_count=3)
        self.people = make_employees(snapshot, count=2)
        self.foreign_person = make_employees(
            snapshot,
            count=1,
            organization=make_organization("Другая тестовая организация"),
        )[0]
        self.items = make_items()

    def test_portal_and_workwear_pages(self):
        for path in ("/", "/profile/", "/workwear/", "/password/change/", "/admin/auth/user/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_anonymous_login_redirect_and_api_unauthorized(self):
        client = Client()
        self.assertEqual(client.get("/").status_code, 302)
        self.assertEqual(client.get("/workwear/api/session/").status_code, 401)

    def test_password_change_uses_django_field_names(self):
        body = self.client.get("/password/change/").content.decode()
        for name in ("old_password", "new_password1", "new_password2"):
            self.assertIn(f'name="{name}"', body)

    def test_login_page_uses_accessible_bootstrap_touch_targets(self):
        response = Client().get("/login/")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertEqual(body.count('class="form-control py-2 border-2"'), 2)
        self.assertIn('autocomplete="username"', body)
        self.assertIn('autocomplete="current-password"', body)
        self.assertIn("autofocus", body)
        self.assertIn('class="btn btn-primary py-2 border-2 w-100"', body)

    def test_reader_sees_all_organizations(self):
        for name in ("Тестовая организация А", "Тестовая организация Б", "Тестовая организация В"):
            services.create_request(organization_id=make_organization(name).pk, actor=self.actor)
        reader = make_user(administrator=False)
        reader.user_permissions.add(
            Permission.objects.get(content_type__app_label="workwear", codename="view_request")
        )
        self.client.force_login(reader)
        self.assertEqual(self.client.get("/workwear/api/ui/requests/").json()["count"], 3)
        result = self.client.post(
            "/workwear/api/requests/",
            {"organization_id": make_organization().pk},
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 403)

    def test_workwear_registry_serves_full_and_partial_html_from_same_filters(self):
        day = timezone.localdate() - timedelta(days=90)
        older = make_historical_request(
            employee=self.people[0],
            item=self.items[0],
            actor=self.actor,
            issue_date=day,
        )
        newer = services.create_request(
            organization_id=self.people[0].organization_id, actor=self.actor
        )
        api_url = "/workwear/api/ui/requests/"
        filters = {"limit": 1, "sort": "oldest"}
        full = self.client.get("/workwear/", filters)
        self.assertContains(full, f"Открыть заявку {older.pk}")
        self.assertContains(full, day.strftime("%d.%m.%Y"))
        self.assertNotContains(full, f"Открыть заявку {newer.pk}")
        self.assertEqual(
            full.context["page"]["results"][0].pk,
            self.client.get(api_url, filters).json()["results"][0]["id"],
        )
        self.assertIn("HX-Request", full.headers["Vary"])
        self.assertIn("no-store", full.headers["Cache-Control"])

        partial = self.client.get(full.context["page"]["next_url"], headers={"HX-Request": "true"})
        self.assertContains(partial, f"Открыть заявку {newer.pk}")
        self.assertContains(partial, 'id="registry-results"')
        self.assertNotContains(partial, "<html")
        self.assertIn("sort=oldest", partial.context["page"]["previous_url"])
        history = self.client.get(
            full.context["page"]["next_url"],
            headers={
                "HX-Request": "true",
                "HX-History-Restore-Request": "true",
            },
        )
        self.assertContains(history, "<html")
        bad = self.client.get(
            "/workwear/",
            {"date_from": "2026-03-01", "date_to": "2026-01-01"},
            headers={"HX-Request": "true"},
        )
        self.assertContains(bad, "Начало периода позже окончания", status_code=400)

    def test_workwear_html_creation_uses_service_and_requires_permission(self):
        url = "/workwear/requests/new/"
        self.assertContains(self.client.get(url), "Выберите организацию")
        blocked = make_organization("Организация без заявок", enabled=False)
        self.assertEqual(self.client.post(url, {"organization_id": blocked.pk}).status_code, 200)
        self.assertFalse(Request.objects.filter(organization=blocked).exists())
        created = self.client.post(url, {"organization_id": self.people[0].organization_id})
        draft = Request.objects.get()
        self.assertRedirects(
            created, f"/workwear/requests/{draft.pk}/", fetch_redirect_response=False
        )
        self.assertTrue(
            WorkwearEvent.objects.filter(request_number=draft.pk, event_type="created").exists()
        )
        reader = make_user(administrator=False)
        reader.user_permissions.add(
            Permission.objects.get(content_type__app_label="workwear", codename="view_request")
        )
        self.client.force_login(reader)
        self.assertNotContains(self.client.get("/workwear/"), "Новая заявка")
        self.assertEqual(
            self.client.post(url, {"organization_id": draft.organization_id}).status_code, 403
        )

    def test_workwear_creation_checks_availability_after_form_validation(self):
        org = self.people[0].organization
        updated = False

        def disable_after_choice(execute, sql, params, many, context):
            nonlocal updated
            result = execute(sql, params, many, context)
            if (
                not updated
                and sql.startswith("SELECT")
                and '"workwear_organization"' in sql
                and "FOR UPDATE" not in sql
            ):
                updated = True
                type(org).objects.filter(pk=org.pk).update(requests_enabled=False)
            return result

        url = "/workwear/requests/new/"
        with connection.execute_wrapper(disable_after_choice):
            response = self.client.post(url, {"organization_id": org.pk})
        self.assertTrue(updated)
        self.assertContains(response, "Создание заявок для организации не разрешено")
        self.assertFalse(Request.objects.filter(organization=org).exists())

    def test_workwear_detail_preserves_saved_snapshots_and_permissions(self):
        draft = services.create_request(
            organization_id=self.people[0].organization_id, actor=self.actor
        )
        saved = save_draft(
            request_id=draft.pk,
            actor=self.actor,
            expected_version=draft.version,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
            finish=True,
        )
        self.assertEqual(saved.version, draft.version + 2)
        original_name = self.items[0].name
        self.items[0].name = "Актуальное название позиции"
        self.items[0].save(update_fields=["name"])
        path = f"/workwear/requests/{draft.pk}/"
        self.assertRedirects(self.client.get("/workwear/", {"request": draft.pk}), path)
        self.assertEqual(self.client.get("/workwear/", {"request": "не номер"}).status_code, 404)
        self.assertEqual(self.client.get("/workwear/requests/999999/").status_code, 404)
        detail = self.client.get(path)
        self.assertContains(detail, original_name)
        self.assertNotContains(detail, self.items[0].name)
        self.assertContains(detail, "Только просмотр")
        self.assertContains(detail, "Вернуть в работу")
        self.assertEqual(self.client.get(path + "employees/", {"q": "Тест"}).status_code, 404)
        self.assertEqual(
            self.client.post(path + "employees/lookup/", {"lines": "TEST-00000"}).status_code,
            404,
        )
        reader = make_user(administrator=False)
        reader.user_permissions.add(
            Permission.objects.get(content_type__app_label="workwear", codename="view_request")
        )
        self.client.force_login(reader)
        self.assertContains(self.client.get(path), original_name)
        self.assertNotContains(self.client.get(path), "Вернуть в работу")
        self.assertEqual(self.client.get(path + "events/").status_code, 403)

    def test_composition_state_embeds_utf8_and_preserves_html_escaping(self):
        person = self.people[0]
        person.full_name = "Сотрудник <бригада> & хозяйство"
        person.save(update_fields=["full_name"])
        draft = services.create_request(organization_id=person.organization_id, actor=self.actor)
        save_draft(
            request_id=draft.pk,
            actor=self.actor,
            expected_version=draft.version,
            members=[{"employee_id": person.pk, "item_ids": []}],
        )

        response = self.client.get(f"/workwear/requests/{draft.pk}/")
        self.assertEqual(response.status_code, 200)
        embedded = re.search(
            rb'<script id="request-state" type="application/json">(.*?)</script>',
            response.content,
            re.S,
        )
        self.assertIsNotNone(embedded)
        serialized = embedded[1]
        self.assertIn("Сотрудник".encode(), serialized)
        self.assertNotRegex(serialized, rb"[<>&]")
        state = json.loads(serialized)
        self.assertEqual(state["members"][0]["full_name"], person.full_name)
        self.assertEqual(
            state["catalog"],
            [
                {
                    "id": item.pk,
                    "name": item.name,
                    "category": item.category,
                    "validity_days": item.validity_days,
                    "is_active": item.is_active,
                }
                for item in self.items
            ],
        )

    def test_workwear_registry_normalizes_page_after_last_result_disappears(self):
        org = self.people[0].organization_id
        for _ in range(2):
            services.create_request(organization_id=org, actor=self.actor)
        path = "/workwear/"
        params = {"limit": 1, "offset": 2}
        normal = self.client.get(path, params)
        self.assertRedirects(normal, "/workwear/?offset=1&limit=1")
        htmx = self.client.get(path, params, headers={"HX-Request": "true"})
        self.assertEqual(htmx.headers["HX-Push-Url"], "/workwear/?offset=1&limit=1")
        json_page = self.client.get("/workwear/api/ui/requests/", params).json()
        self.assertEqual(json_page["results"], [])
        self.assertEqual(json_page["offset"], 2)

    def test_employee_directory_and_bulk_html_use_latest_organization_snapshot(self):
        org = self.people[0].organization
        draft = services.create_request(organization_id=org.pk, actor=self.actor)
        path = f"/workwear/requests/{draft.pk}/employees/"
        directory = self.client.get(path, {"q": "Тест", "limit": 1})
        self.assertContains(directory, "Найдено: 2")
        self.assertContains(directory, self.people[0].personnel_number)
        second_page = self.client.get(directory.context["page"]["next_url"])
        self.assertContains(second_page, self.people[1].full_name)
        self.assertIn("limit=1", second_page.context["page"]["previous_url"])
        foreign = self.client.get(
            path,
            {
                "q": self.foreign_person.full_name,
                "organization_id": self.foreign_person.organization_id,
            },
        )
        self.assertEqual([e["id"] for e in foreign.context["page"]["results"]], [self.people[0].pk])
        bad_request = self.client.get(path, {"limit": 0, "q": "Тест"})
        self.assertContains(bad_request, "Лимит должен быть положительным", status_code=400)

        lookup = path + "lookup/"
        self.assertEqual(
            self.client.post(lookup, {"lines": " ", "present_employee_ids": "{}"}).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                lookup, {"lines": "А" * 256, "present_employee_ids": "[]"}
            ).status_code,
            400,
        )
        lines = (
            [self.people[0].personnel_number]
            + [f"Неизвестный сотрудник {i}" for i in range(99)]
            + [self.people[0].personnel_number]
        )
        response = self.client.post(
            lookup, {"lines": "\n".join(lines), "present_employee_ids": "[]"}
        )
        self.assertContains(response, "Проверено строк: 101")
        self.assertEqual(
            [response.context["rows"][i]["status"] for i in (0, 100)], ["matched", "duplicate"]
        )
        self.assertEqual(draft.members.count(), 0)
        self.assertEqual(WorkwearEvent.objects.filter(request_number=draft.pk).count(), 1)
        self.assertEqual(
            Client(enforce_csrf_checks=True).post(lookup, {"lines": lines[0]}).status_code, 403
        )

    def test_bulk_lookup_uses_saved_members_when_picker_state_is_omitted(self):
        employee = self.people[0]
        draft = services.create_request(organization_id=employee.organization_id, actor=self.actor)
        save_draft(
            request_id=draft.pk,
            actor=self.actor,
            expected_version=draft.version,
            members=[{"employee_id": employee.pk, "item_ids": []}],
        )
        response = self.client.post(
            f"/workwear/requests/{draft.pk}/employees/lookup/",
            {"lines": employee.personnel_number},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["rows"][0]["status"], "included")

    def test_workwear_html_history_paginates_and_protects_employee_context(self):
        org = self.people[0].organization
        finished = services.create_request(organization_id=org.pk, actor=self.actor)
        save_draft(
            request_id=finished.pk,
            actor=self.actor,
            expected_version=finished.version,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
            finish=True,
        )
        historical_date = timezone.localdate() - timedelta(days=120)
        historical = make_historical_request(
            employee=self.people[0],
            item=self.items[0],
            actor=self.actor,
            issue_date=historical_date,
        )
        current = services.create_request(organization_id=org.pk, actor=self.actor)
        path = f"/workwear/requests/{finished.pk}/events/"
        response = self.client.get(path, {"limit": 1})
        self.assertContains(response, "Заявка завершена")
        second = self.client.get(response.context["page"]["next_url"])
        self.assertEqual(second.context["page"]["limit"], 1)
        self.assertIn("offset=0", second.context["page"]["previous_url"])
        self.assertContains(
            self.client.get(path, {"limit": 0}), "Лимит должен быть положительным", status_code=400
        )
        self.assertEqual(self.client.get("/workwear/requests/999999/events/").status_code, 404)

        current_events = self.client.get(f"/workwear/requests/{current.pk}/events/")
        self.assertContains(current_events, "Заявка создана")
        self.assertNotContains(current_events, "Следующая")
        history = f"/workwear/requests/{current.pk}/employees/"
        response = self.client.get(history + f"{self.people[0].pk}/history/")
        self.assertContains(response, self.items[0].name)
        self.assertContains(response, f"Заявка № {finished.pk}")
        self.assertContains(response, f"Заявка № {historical.pk}")
        self.assertContains(response, "Историческая")
        self.assertContains(response, historical_date.strftime("%d.%m.%Y"))
        self.assertEqual(
            [row["request_id"] for row in response.context["rows"]],
            [finished.pk, historical.pk],
        )
        self.assertEqual(
            self.client.get(history + f"{self.foreign_person.pk}/history/").status_code, 404
        )

    def test_csrf_required_for_writes(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.actor)
        result = client.post(
            "/workwear/api/requests/",
            {"organization_id": make_organization().pk},
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 403)

    def test_query_organization_id_requires_an_existing_organization(self):
        organization_id = self.people[0].organization_id
        self.assertEqual(query_organization_id(str(organization_id)), organization_id)
        with self.assertRaisesRegex(ValidationError, "Недопустимая организация"):
            query_organization_id("9223372036854775807")

    def test_bulk_lookup_orders_only_ambiguous_matches_deterministically(self):
        employee_ids = [person.pk for person in self.people[:2]]
        Employee.objects.filter(pk__in=employee_ids).update(full_name="Совпадающий сотрудник")
        result = resolve_many(
            lines=["Совпадающий сотрудник"],
            organization_id=self.people[0].organization_id,
            latest=EmployeeImport.objects.get(),
            already=set(),
        )[0]
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual([item["id"] for item in result["candidates"]], sorted(employee_ids))

    def test_employee_search_normalizes_yo_and_dash_like_bulk_lookup(self):
        employee = self.people[0]
        employee.full_name = "Ёжов Иван—Петрович"
        employee.save(update_fields=["full_name"])
        employee.refresh_from_db(fields=["normalized_full_name", "normalized_personnel_number"])
        self.assertEqual(employee.normalized_full_name, "ежов иван-петрович")
        self.assertEqual(employee.normalized_personnel_number, employee.personnel_number.upper())
        query = "Ежов Иван-Петрович"
        search = self.client.get(
            "/workwear/api/ui/employees/",
            {"q": query, "organization_id": employee.organization_id},
        )
        self.assertEqual(search.status_code, 200)
        self.assertEqual([row["id"] for row in search.json()["results"]], [employee.pk])
        resolved = self.client.post(
            "/workwear/api/ui/resolve/",
            {"organization_id": employee.organization_id, "lines": [query]},
            content_type="application/json",
        )
        self.assertEqual(resolved.status_code, 200)
        self.assertEqual(resolved.json()["results"][0]["status"], "matched")
        number_search = self.client.get(
            "/workwear/api/ui/employees/",
            {
                "q": employee.personnel_number.lower(),
                "organization_id": employee.organization_id,
            },
        )
        self.assertEqual(
            [row["id"] for row in number_search.json()["results"]],
            [employee.pk],
        )

    def test_employee_search_accepts_separated_personnel_number(self):
        employee = self.people[0]
        employee.personnel_number = "АВ001234"
        employee.save(update_fields=["personnel_number"])
        for query in ("АВ 001234", "АВ-001234", "АВ1234"):
            with self.subTest(query=query):
                response = self.client.get(
                    "/workwear/api/ui/employees/",
                    {"q": query, "organization_id": employee.organization_id},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [row["id"] for row in response.json()["results"]],
                    [employee.pk],
                )

    def test_bulk_lookup_accepts_separated_personnel_number(self):
        employee = self.people[0]
        employee.personnel_number = "АВ001234"
        employee.save(update_fields=["personnel_number"])
        response = self.client.post(
            "/workwear/api/ui/resolve/",
            {
                "organization_id": employee.organization_id,
                "lines": ["АВ 001234"],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()["results"][0]
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["candidates"][0]["id"], employee.pk)

    def test_search_by_partial_current_personnel_number(self):
        url = "/workwear/api/ui/employees/"
        organization_id = make_organization().pk
        result = self.client.get(url, {"q": "00000", "organization_id": organization_id})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["results"][0]["id"], self.people[0].pk)
        rejected = self.client.get(url, {"q": "а" * 121, "organization_id": organization_id})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json()["error"]["message"], "Слишком длинный параметр q")

    def test_wrong_methods_and_json_rejected(self):
        self.assertEqual(self.client.post("/workwear/api/session/").status_code, 405)
        for body in ('{"organization_id":NaN}', '{"organization_id":"x","extra":1}', "[]"):
            with self.subTest(payload=body):
                self.assertEqual(
                    self.client.post(
                        "/workwear/api/requests/", body, content_type="application/json"
                    ).status_code,
                    400,
                )

    def test_payload_budgets_return_json_errors_without_writes(self):
        organization = self.people[0].organization
        create = json.dumps({"organization_id": organization.pk})
        result = self.client.post(
            "/workwear/api/requests/",
            create.ljust(MAX_JSON_BYTES + 1),
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 413)
        self.assertEqual(result.json()["error"]["code"], "payload_too_large")
        self.assertFalse(Request.objects.exists())

        request = services.create_request(organization_id=organization.pk, actor=self.actor)
        path = f"/workwear/api/ui/requests/{request.pk}/sync/"
        sync = json.dumps({"members": [], "expected_version": request.version, "finish": False})
        allowed = self.client.post(
            path, sync.ljust(MAX_JSON_BYTES + 1), content_type="application/json"
        )
        self.assertEqual(allowed.status_code, 200)
        self.assertFalse(allowed.json()["changed"])
        rejected = self.client.post(
            path, sync.ljust(MAX_SYNC_JSON_BYTES + 1), content_type="application/json"
        )
        self.assertEqual(rejected.status_code, 413)
        self.assertEqual(rejected.json()["error"]["code"], "payload_too_large")
        self.assertEqual(Request.objects.get(pk=request.pk).version, request.version)

    def test_http_stale_version_returns_conflict(self):
        created = self.client.post(
            "/workwear/api/requests/",
            {"organization_id": make_organization().pk},
            content_type="application/json",
        ).json()["request"]
        path = f"/workwear/api/ui/requests/{created['id']}/sync/"
        payload = {
            "expected_version": 1,
            "finish": False,
            "members": [{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
        }
        self.assertEqual(
            self.client.post(path, payload, content_type="application/json").status_code, 200
        )
        result = self.client.post(path, payload, content_type="application/json")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["error"]["code"], "stale_version")

    def test_metadata_reports_source_date_without_inventing_period(self):
        disabled = make_organization("Организация без новых заявок", enabled=False)
        data = self.client.get("/workwear/api/ui/metadata/").json()
        enabled_ids = {self.people[0].organization_id, self.foreign_person.organization_id}
        self.assertEqual({row["value"] for row in data["organizations"]}, enabled_ids)
        self.assertEqual(
            {row["value"] for row in data["registry_organizations"]},
            enabled_ids | {disabled.pk},
        )
        self.assertEqual(
            data["items"],
            [
                {
                    "id": item.pk,
                    "code": item.code,
                    "name": item.name,
                    "category": item.category,
                    "validity_days": item.validity_days,
                    "is_active": item.is_active,
                }
                for item in self.items
            ],
        )
        self.assertNotIn("coverage_start", data["import"])
        self.assertEqual(
            data["import"]["source_export_date"],
            EmployeeImport.objects.get().source_export_date.isoformat(),
        )
        self.assertRegex(data["import"]["source_export_date"], r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
        self.assertNotIn("source_exported_at", data["import"])
        self.assertEqual(data["limits"]["request_members"], 1000)
        self.assertEqual(data["limits"]["items_per_member"], 30)

    def test_single_sync_contract_lifecycle_and_preserved_events(self):
        organization = self.people[0].organization
        base = "/workwear/api/requests/"
        created = self.client.post(
            base, {"organization_id": organization.pk}, content_type="application/json"
        )
        self.assertEqual(created.status_code, 201)
        request_id = created.json()["request"]["id"]
        detail_url = f"{base}{request_id}/"
        sync_url = f"/workwear/api/ui/requests/{request_id}/sync/"
        self.assertEqual(self.client.get(detail_url).json()["request"]["members"], [])

        members = [
            {"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]},
            {"employee_id": self.people[1].pk, "item_ids": []},
        ]
        saved = self.client.post(
            sync_url,
            {
                "expected_version": 1,
                "finish": False,
                "members": members,
            },
            content_type="application/json",
        )
        self.assertEqual(saved.status_code, 200)
        self.assertTrue(saved.json()["changed"])
        self.assertEqual(saved.json()["version"], 2)

        completed = self.client.post(
            sync_url,
            {
                "expected_version": saved.json()["version"],
                "finish": True,
                "members": members,
            },
            content_type="application/json",
        )
        self.assertEqual(completed.status_code, 200)
        self.assertEqual(completed.json()["completion"]["final_members"], 1)
        self.assertEqual(completed.json()["completion"]["final_assignments"], 1)

        reopened = self.client.post(
            f"{base}{request_id}/reopen/",
            {
                "expected_version": completed.json()["version"],
                "reason": "",
            },
            content_type="application/json",
        )
        self.assertEqual(reopened.status_code, 200)
        self.assertEqual(reopened.json()["request"]["status"], "draft")
        reopened_members = self.client.get(detail_url).json()["request"]["members"]
        self.assertEqual(
            [member["employee_id"] for member in reopened_members],
            [self.people[0].pk],
        )
        completed_event = WorkwearEvent.objects.get(
            request_number=request_id, event_type="completed"
        )
        self.assertEqual(completed_event.details["excluded_members"], 1)
        event = WorkwearEvent.objects.get(request_number=request_id, event_type="reopened")
        self.assertEqual(event.details["reason"], "")

        removed = self.client.post(
            sync_url,
            {
                "expected_version": reopened.json()["request"]["version"],
                "finish": False,
                "members": [],
            },
            content_type="application/json",
        )
        self.assertEqual(removed.status_code, 200)
        deleted = self.client.delete(
            detail_url,
            {"expected_version": removed.json()["version"]},
            content_type="application/json",
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(Request.objects.filter(pk=request_id).exists())
        events = self.client.get(f"/workwear/api/ui/requests/{request_id}/events/")
        self.assertEqual(events.status_code, 200)
        self.assertEqual(events.json()["count"], 6)

    def test_request_detail_keeps_multiple_assignments_for_one_member(self):
        organization = self.people[0].organization
        request = services.create_request(
            organization_id=organization.pk,
            actor=self.actor,
        )
        sync_url = f"/workwear/api/ui/requests/{request.pk}/sync/"
        saved = self.client.post(
            sync_url,
            {
                "expected_version": request.version,
                "finish": False,
                "members": [
                    {
                        "employee_id": self.people[0].pk,
                        "item_ids": [item.pk for item in self.items],
                    }
                ],
            },
            content_type="application/json",
        )
        self.assertEqual(saved.status_code, 200)

        detail = self.client.get(f"/workwear/api/requests/{request.pk}/")
        self.assertEqual(detail.status_code, 200)
        members = detail.json()["request"]["members"]
        self.assertEqual(len(members), 1)
        self.assertEqual(
            {assignment["item_id"] for assignment in members[0]["assignments"]},
            {item.pk for item in self.items},
        )

    def test_resolve_bulk_add_uses_single_sync_contract(self):
        organization = self.people[0].organization
        foreign = self.foreign_person
        foreign.full_name = "Чужой сотрудник"
        foreign.save(update_fields=["full_name"])
        request = services.create_request(organization_id=organization.pk, actor=self.actor)
        result = self.client.post(
            "/workwear/api/ui/resolve/",
            {
                "organization_id": organization.pk,
                "lines": [
                    "TEST-00000",
                    "TEST-00000",
                    "Тестовый сотрудник 00001",
                    "Чужой сотрудник",
                    "Нет такого сотрудника",
                ],
                "present_employee_ids": [self.people[1].pk],
            },
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            [entry["status"] for entry in result.json()["results"]],
            ["matched", "duplicate", "included", "other_organization", "not_found"],
        )

        sync_url = f"/workwear/api/ui/requests/{request.pk}/sync/"
        members = [
            {"employee_id": self.people[0].pk, "item_ids": []},
            {"employee_id": self.people[1].pk, "item_ids": []},
        ]
        saved = self.client.post(
            sync_url,
            {
                "expected_version": request.version,
                "finish": False,
                "members": members,
            },
            content_type="application/json",
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(
            len(
                self.client.get(f"/workwear/api/requests/{request.pk}/").json()["request"][
                    "members"
                ]
            ),
            2,
        )
        duplicate = self.client.post(
            sync_url,
            {
                "expected_version": saved.json()["version"],
                "finish": False,
                "members": [members[0], members[0]],
            },
            content_type="application/json",
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_registry_sort_uses_selected_date_and_places_uncompleted_last(self):
        organization = self.people[0].organization
        created_first = datetime(2026, 11, 20, 10, tzinfo=datetime_timezone.utc)
        created_second = datetime(2026, 11, 21, 10, tzinfo=datetime_timezone.utc)
        created_draft = datetime(2026, 11, 22, 10, tzinfo=datetime_timezone.utc)
        completed_first = datetime(2026, 11, 23, 10, tzinfo=datetime_timezone.utc)
        completed_second = datetime(2026, 11, 22, 12, tzinfo=datetime_timezone.utc)

        with patch("django.utils.timezone.now", return_value=created_first):
            first = services.create_request(organization_id=organization.pk, actor=self.actor)
        with patch("django.utils.timezone.now", return_value=completed_first):
            save_draft(
                request_id=first.pk,
                actor=self.actor,
                expected_version=first.version,
                members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
                finish=True,
            )

        with patch("django.utils.timezone.now", return_value=created_second):
            second = services.create_request(organization_id=organization.pk, actor=self.actor)
        with patch("django.utils.timezone.now", return_value=completed_second):
            save_draft(
                request_id=second.pk,
                actor=self.actor,
                expected_version=second.version,
                members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
                finish=True,
            )

        with patch("django.utils.timezone.now", return_value=created_draft):
            draft = services.create_request(organization_id=organization.pk, actor=self.actor)

        completed_order = self.client.get(
            "/workwear/api/ui/requests/",
            {
                "date_basis": "completed",
                "sort": "newest",
            },
        )
        self.assertEqual(completed_order.status_code, 200)
        self.assertEqual(
            [row["id"] for row in completed_order.json()["results"]],
            [first.pk, second.pk, draft.pk],
        )

        created_order = self.client.get(
            "/workwear/api/ui/requests/",
            {
                "date_basis": "created",
                "sort": "newest",
            },
        )
        self.assertEqual(
            [row["id"] for row in created_order.json()["results"]],
            [draft.pk, second.pk, first.pk],
        )

    def test_registry_completed_date_range_filters_both_bounds(self):
        organization = self.people[0].organization
        request_ids = {}
        for day in (21, 22, 23):
            created_at = datetime(2026, 11, day, 8, tzinfo=datetime_timezone.utc)
            completed_at = datetime(2026, 11, day, 12, tzinfo=datetime_timezone.utc)
            with patch("django.utils.timezone.now", return_value=created_at):
                request = services.create_request(
                    organization_id=organization.pk,
                    actor=self.actor,
                )
            with patch("django.utils.timezone.now", return_value=completed_at):
                save_draft(
                    request_id=request.pk,
                    actor=self.actor,
                    expected_version=request.version,
                    members=[
                        {
                            "employee_id": self.people[0].pk,
                            "item_ids": [self.items[0].pk],
                        }
                    ],
                    finish=True,
                )
            request_ids[day] = request.pk

        response = self.client.get(
            "/workwear/api/ui/requests/",
            {
                "date_basis": "completed",
                "date_from": "2026-11-22",
                "date_to": "2026-11-22",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["id"] for row in response.json()["results"]],
            [request_ids[22]],
        )

    def test_registry_history_repeat_scan_and_reopen_reason(self):
        organization = self.people[0].organization
        prior = services.create_request(organization_id=organization.pk, actor=self.actor)
        completed = save_draft(
            request_id=prior.pk,
            actor=self.actor,
            expected_version=prior.version,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
            finish=True,
        )
        historical_date = timezone.localdate() - timedelta(days=120)
        historical = make_historical_request(
            employee=self.people[1],
            item=self.items[0],
            actor=self.actor,
            issue_date=historical_date,
        )
        draft = services.create_request(organization_id=organization.pk, actor=self.actor)
        base = f"/workwear/api/ui/requests/{draft.pk}/"
        history = self.client.get(base + f"employees/{self.people[0].pk}/history/")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()["results"][0]["request_id"], prior.pk)
        historical_history = self.client.get(base + f"employees/{self.people[1].pk}/history/")
        self.assertEqual(historical_history.status_code, 200)
        historical_row = historical_history.json()["results"][0]
        self.assertEqual(historical_row["request_id"], historical.pk)
        self.assertEqual(historical_row["status"], "historical")
        self.assertEqual(historical_row["historical_date"], historical_date.isoformat())
        self.assertIsNone(historical_row["completed_at"])
        scan = self.client.post(
            base + "repeat-scan/",
            {
                "pairs": [
                    {"employee_id": self.people[0].pk, "item_id": self.items[0].pk},
                    {"employee_id": self.people[1].pk, "item_id": self.items[0].pk},
                ],
            },
            content_type="application/json",
        )
        self.assertEqual(scan.status_code, 200)
        warnings = {
            (warning["employee_id"], warning["item_id"]): warning
            for warning in scan.json()["warnings"]
        }
        self.assertEqual(
            warnings[(self.people[0].pk, self.items[0].pk)]["previous_request_id"],
            prior.pk,
        )
        historical_warning = warnings[(self.people[1].pk, self.items[0].pk)]
        self.assertEqual(historical_warning["previous_request_id"], historical.pk)
        self.assertEqual(
            historical_warning["previous_request_date"],
            historical_date.isoformat(),
        )
        self.assertNotIn("previous_completion_date", historical_warning)
        self.assertEqual(
            self.client.post(
                base + "repeat-scan/",
                {
                    "pairs": [{"employee_id": self.people[0].pk, "item_id": self.items[0].pk}] * 2,
                },
                content_type="application/json",
            ).status_code,
            400,
        )
        registry = self.client.get(
            "/workwear/api/ui/requests/",
            {
                "status": "closed",
                "q": "TEST-00000",
                "date_basis": "completed",
                "sort": "oldest",
            },
        )
        self.assertEqual(registry.status_code, 200)
        self.assertEqual(registry.json()["count"], 1)
        self.assertEqual(registry.json()["results"][0]["id"], prior.pk)
        for parameters in (
            {"date_from": "wrong"},
            {"sort": "sideways"},
            {"limit": "0"},
            {"date_basis": "invalid"},
        ):
            with self.subTest(parameters=parameters):
                self.assertEqual(
                    self.client.get("/workwear/api/ui/requests/", parameters).status_code, 400
                )
        reopened = self.client.post(
            f"/workwear/api/requests/{prior.pk}/reopen/",
            {
                "expected_version": completed.version,
                "reason": "Исправление тестовой заявки",
            },
            content_type="application/json",
        )
        self.assertEqual(reopened.status_code, 200)
        self.assertEqual(reopened.json()["request"]["status"], "draft")
        event = WorkwearEvent.objects.get(request_number=prior.pk, event_type="reopened")
        self.assertEqual(event.details["reason"], "Исправление тестовой заявки")
        after_reopen = self.client.post(
            base + "repeat-scan/",
            {
                "pairs": [{"employee_id": self.people[0].pk, "item_id": self.items[0].pk}],
            },
            content_type="application/json",
        )
        self.assertEqual(after_reopen.status_code, 200)
        self.assertEqual(after_reopen.json()["warnings"], [])

    def test_repeat_scan_calendar_day_boundaries(self):
        employee = self.people[0]
        item = self.items[0]
        validity_days = item.validity_days
        issue_date = timezone.localdate() - timedelta(days=validity_days + 10)
        historical = make_historical_request(
            employee=employee,
            item=item,
            actor=self.actor,
            issue_date=issue_date,
        )
        draft = services.create_request(
            organization_id=employee.organization_id,
            actor=self.actor,
        )
        path = f"/workwear/api/ui/requests/{draft.pk}/repeat-scan/"
        body = {"pairs": [{"employee_id": employee.pk, "item_id": item.pk}]}
        cases = (
            (validity_days - 1, 1),
            (validity_days, None),
            (validity_days + 1, None),
        )

        for elapsed_days, expected_remaining in cases:
            reference_date = issue_date + timedelta(days=elapsed_days)
            with self.subTest(elapsed_days=elapsed_days):
                with patch("workwear.ui_api.timezone.localdate", return_value=reference_date):
                    response = self.client.post(
                        path,
                        body,
                        content_type="application/json",
                    )

                self.assertEqual(response.status_code, 200)
                result = response.json()
                self.assertEqual(result["as_of_date"], reference_date.isoformat())
                warnings = result["warnings"]
                if expected_remaining is None:
                    self.assertEqual(warnings, [])
                    continue

                self.assertEqual(len(warnings), 1)
                warning = warnings[0]
                self.assertEqual(warning["employee_id"], employee.pk)
                self.assertEqual(warning["item_id"], item.pk)
                self.assertEqual(warning["previous_request_id"], historical.pk)
                self.assertEqual(warning["previous_request_date"], issue_date.isoformat())
                self.assertEqual(warning["validity_days"], validity_days)
                self.assertEqual(warning["remaining_days"], expected_remaining)

    def test_request_collection_is_create_only(self):
        self.assertEqual(self.client.get("/workwear/api/requests/").status_code, 405)
        self.assertEqual(self.client.get("/workwear/api/ui/requests/").status_code, 200)
        self.assertEqual(self.client.get("/workwear/api/requests/999999999/").status_code, 404)

    def test_http_validation_and_accessible_errors(self):
        org = self.people[0].organization
        path = "/workwear/api/requests/"
        self.assertEqual(self.client.get("/workwear/api/session/").status_code, 200)
        self.assertEqual(
            self.client.post(
                path, {"organization_id": org.pk}, content_type="text/plain"
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(path, "invalid-json", content_type="application/json").status_code, 400
        )
        req = services.create_request(organization_id=org.pk, actor=self.actor)
        sync_url = f"/workwear/api/ui/requests/{req.pk}/sync/"
        invalid_version = self.client.post(
            sync_url,
            {
                "expected_version": -1,
                "finish": False,
                "members": [{"employee_id": self.people[0].pk, "item_ids": []}],
            },
            content_type="application/json",
        )
        self.assertEqual(invalid_version.status_code, 400)
        self.items[0].is_active = False
        self.items[0].save(update_fields=["is_active"])
        invalid_assignment = self.client.post(
            sync_url,
            {
                "expected_version": 1,
                "finish": False,
                "members": [{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
            },
            content_type="application/json",
        )
        self.assertEqual(invalid_assignment.status_code, 400)
        self.assertEqual(
            self.client.post(
                f"{path}{req.pk}/members/", {}, content_type="application/json"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"{path}{req.pk}/complete/",
                {
                    "expected_version": 1,
                },
                content_type="application/json",
            ).status_code,
            404,
        )

    def test_registry_date_number_and_permission_guards(self):
        org = self.people[0].organization
        req = services.create_request(organization_id=org.pk, actor=self.actor)
        base = "/workwear/api/ui/requests/"
        today = timezone.localdate(req.created_at).isoformat()
        filtered = self.client.get(
            base,
            {
                "date_from": today,
                "date_to": today,
                "organization_id": str(org.pk),
                "q": str(req.pk),
                "sort": "oldest",
            },
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["count"], 1)
        for query in (
            {"q": "x" * 121},
            {"status": "invalid"},
            {"offset": "-1"},
            {"offset": "1000001"},
            {"offset": "99999999999999"},
            {"date_from": "2026-02-30"},
            {"date_from": "2026-1-02"},
            {"date_from": "2026-10-02", "date_to": "2026-10-01"},
            {"organization_id": "nope"},
            {"date_basis": "nope"},
        ):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(base, query).status_code, 400)
        self.assertEqual(
            self.client.get(
                "/workwear/api/ui/employees/",
                {
                    "q": "a",
                    "organization_id": str(org.pk),
                },
            ).json()["results"],
            [],
        )
        self.assertEqual(
            self.client.get("/workwear/api/ui/requests/999999999/events/").status_code, 404
        )
        reader = make_user(administrator=False)
        reader.user_permissions.add(
            Permission.objects.get(content_type__app_label="workwear", codename="view_request")
        )
        self.client.force_login(reader)
        metadata = self.client.get("/workwear/api/ui/metadata/")
        self.assertEqual(metadata.status_code, 200)
        self.assertEqual(metadata.json()["items"], [])
        self.assertEqual(
            self.client.get(
                "/workwear/api/ui/employees/",
                {
                    "q": "TEST",
                    "organization_id": str(org.pk),
                },
            ).status_code,
            403,
        )

    def test_resolve_context_and_bad_inputs(self):
        org = self.people[0].organization
        req = services.create_request(organization_id=org.pk, actor=self.actor)
        url = "/workwear/api/ui/resolve/"
        payload = {"organization_id": org.pk, "lines": ["TEST-00000"], "request_id": req.pk}
        valid = self.client.post(url, payload, content_type="application/json")
        self.assertEqual(valid.status_code, 200)
        self.assertEqual(valid.json()["results"][0]["status"], "matched")
        closed = services.create_request(organization_id=org.pk, actor=self.actor)
        save_draft(
            request_id=closed.pk,
            actor=self.actor,
            expected_version=closed.version,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
            finish=True,
        )
        closed_lookup = self.client.post(
            url,
            payload | {"request_id": closed.pk},
            content_type="application/json",
        )
        self.assertEqual(closed_lookup.status_code, 404)
        invalid_cases = (
            {"organization_id": 999999, "lines": ["TEST-00000"]},
            {"organization_id": org.pk, "lines": []},
            {"organization_id": org.pk, "lines": [123]},
            {"organization_id": org.pk, "lines": ["TEST-00000"], "present_employee_ids": [False]},
            {"organization_id": org.pk, "lines": ["TEST-00000"], "request_id": 999999999},
        )
        for invalid in invalid_cases:
            with self.subTest(invalid=invalid):
                response = self.client.post(url, invalid, content_type="application/json")
                self.assertIn(response.status_code, {400, 404})

    def test_bulk_search_respects_local_removal_before_save(self):
        employee = self.people[0]
        draft = services.create_request(organization_id=employee.organization_id, actor=self.actor)
        save_draft(
            request_id=draft.pk,
            actor=self.actor,
            expected_version=draft.version,
            members=[{"employee_id": employee.pk, "item_ids": []}],
        )
        data = {
            "request_id": draft.pk,
            "organization_id": employee.organization_id,
            "lines": [employee.personnel_number, employee.personnel_number],
        }
        url = "/workwear/api/ui/resolve/"
        for present, expected in (
            ({}, ["included", "included"]),
            ({"present_employee_ids": []}, ["matched", "duplicate"]),
            ({"present_employee_ids": [employee.pk]}, ["included", "included"]),
        ):
            with self.subTest(present=present):
                response = self.client.post(url, data | present, content_type="application/json")
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row["status"] for row in response.json()["results"]], expected)
        self.assertEqual(draft.members.count(), 1)

    def test_search_rejects_text_that_cannot_be_used_in_postgresql(self):
        for path, extra in (
            ("ui/requests/", {}),
            ("ui/employees/", {"organization_id": self.people[0].organization_id}),
        ):
            with self.subTest(path=path):
                response = self.client.get("/workwear/api/" + path, {"q": "Тест\x00", **extra})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"]["code"], "validation_error")

    def test_reopen_rejects_unstorable_reason_without_changing_state(self):
        draft = services.create_request(
            organization_id=self.people[0].organization_id, actor=self.actor
        )
        result = save_draft(
            request_id=draft.pk,
            actor=self.actor,
            expected_version=draft.version,
            members=[{"employee_id": self.people[0].pk, "item_ids": [self.items[0].pk]}],
            finish=True,
        )
        url = f"/workwear/api/requests/{draft.pk}/reopen/"
        for reason in ("Причина\x00", "Причина\ud800"):
            with self.subTest(reason=reason):
                data = json.dumps({"expected_version": result.version, "reason": reason})
                response = self.client.post(url, data, content_type="application/json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"]["code"], "validation_error")
                draft.refresh_from_db()
                self.assertEqual((draft.status, draft.version), ("closed", result.version))

    def test_bulk_search_rejects_malformed_unicode(self):
        data = json.dumps(
            {
                "organization_id": self.people[0].organization_id,
                "lines": ["Имя\ud800"],
            }
        )
        response = self.client.post(
            "/workwear/api/ui/resolve/", data, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "validation_error")

    def test_repeat_scan_rejects_foreign_employee_and_malformed_pairs(self):
        org = self.people[0].organization
        req = services.create_request(organization_id=org.pk, actor=self.actor)
        path = f"/workwear/api/ui/requests/{req.pk}/repeat-scan/"
        other = self.foreign_person
        for pairs in (
            [{"employee_id": other.pk, "item_id": self.items[0].pk}],
            [{"employee_id": self.people[0].pk}],
            "invalid",
            [{"employee_id": -1, "item_id": self.items[0].pk}],
            [{"employee_id": 99999999, "item_id": self.items[0].pk}],
        ):
            with self.subTest(pairs=pairs):
                self.assertEqual(
                    self.client.post(
                        path, {"pairs": pairs}, content_type="application/json"
                    ).status_code,
                    400,
                )
        empty = self.client.post(path, {"pairs": []}, content_type="application/json")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["warnings"], [])

    def test_http_validation_handles_corrupt_length_and_database_integrity(self):
        bad_length = SimpleNamespace(
            content_type="application/json",
            META={"CONTENT_LENGTH": "wrong"},
            body=b"{}",
        )
        with self.assertRaises(ValidationError):
            payload(bad_length, "organization_id")
        understated = SimpleNamespace(
            content_type="application/json",
            META={"CONTENT_LENGTH": "0"},
            body=b"x" * (MAX_JSON_BYTES + 1),
        )
        with self.assertRaises(RequestDataTooBig):
            payload(understated, "organization_id")

        requests_before = Request.objects.count()
        events_before = WorkwearEvent.objects.count()
        install_test_trigger(
            "test_reject_request_event_insert",
            "workwear_workwearevent",
            "BEGIN\n"
            "    RAISE EXCEPTION USING ERRCODE = '23505', MESSAGE = 'event uniqueness conflict';\n"
            "END;",
        )
        result = self.client.post(
            "/workwear/api/requests/",
            {
                "organization_id": self.people[0].organization_id,
            },
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["error"]["code"], "integrity_conflict")
        self.assertNotIn("event uniqueness conflict", result.content.decode())
        self.assertEqual(Request.objects.count(), requests_before)
        self.assertEqual(WorkwearEvent.objects.count(), events_before)

    def test_ui_boundary_queries_and_organization_guards(self):
        organization = self.people[0].organization
        request = services.create_request(organization_id=organization.pk, actor=self.actor)
        foreign = services.create_request(
            organization_id=make_organization("Чужая организация").pk,
            actor=self.actor,
        )
        self.assertEqual(self.client.get("/workwear/api/requests/").status_code, 405)
        self.assertEqual(self.client.get("/workwear/api/ui/requests/").status_code, 200)
        self.assertEqual(
            self.client.get(
                "/workwear/api/ui/requests/",
                {
                    "q": "9223372036854775808",
                },
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                "/workwear/api/ui/employees/",
                {
                    "organization_id": str(organization.pk),
                    "limit": "0",
                },
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                f"/workwear/api/ui/requests/{request.pk}/events/",
                {"limit": "0"},
            ).status_code,
            400,
        )
        result = self.client.post(
            "/workwear/api/ui/resolve/",
            {
                "organization_id": organization.pk,
                "request_id": foreign.pk,
                "lines": ["TEST-00000"],
            },
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 400)

    def test_logout_requires_post(self):
        self.assertEqual(self.client.get("/logout/").status_code, 405)
        self.assertEqual(self.client.post("/logout/").status_code, 302)


@override_settings(ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"])
class RosterReadLockTests(TestCase):
    """Проверяем реальную блокировку PostgreSQL в пользовательских операциях."""

    def setUp(self):
        self.actor = make_user()
        self.client.force_login(self.actor)
        self.person = make_employees(make_import(employee_count=1), count=1)[0]

    def test_employee_search_blocks_concurrent_roster_publication(self):
        response = self.client.get(
            "/workwear/api/ui/employees/",
            {
                "organization_id": self.person.organization_id,
                "q": self.person.personnel_number,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(can_acquire_roster_lock(shared=False))

    def test_bulk_resolve_blocks_concurrent_roster_publication(self):
        response = self.client.post(
            "/workwear/api/ui/resolve/",
            {
                "organization_id": self.person.organization_id,
                "lines": [self.person.personnel_number],
                "present_employee_ids": [],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["status"], "matched")
        self.assertFalse(can_acquire_roster_lock(shared=False))
