"""G06: desktop Django HTTP, PostgreSQL, Chromium and accessibility reflow."""
import os
import re
import subprocess
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import Permission
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction
from documents.models import Document, DocumentType
from tasks.document_operations import change_task_document
from tasks.models import DocumentRole, Task, TaskEvent, TaskStatus
from tasks.notifications import available_notifications
from tasks.queries import workspace_counts
from tasks.services import apply_command, register_task
from tests.test_tasks import registration, worker


class WorkspaceBrowserTests(StaticLiveServerTestCase):
    @property
    def output(self):
        output = Path(os.environ["BROWSER_ARTIFACT_DIR"])
        output.mkdir(parents=True, exist_ok=True)
        return output

    @contextmanager
    def browser_page(self, scenario, expected_http=()):
        """Only browser operations in this context; fixtures are prepared before entry."""
        from playwright.sync_api import sync_playwright

        errors = []
        external = []
        failures = []
        expected = list(expected_http)
        observed_expected = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            print(f"G06.1 Chromium {browser.version}; {os.getenv('GITHUB_SHA', 'local')}", flush=True)
            context = browser.new_context(viewport={"width": 1366, "height": 768}, locale="ru-RU")
            context.on("page", lambda tab: tab.on("pageerror", lambda error: errors.append(str(error))))
            context.on("request", lambda request: external.append(request.url)
                    if not request.url.startswith(self.live_server_url + "/") else None)
            def observe_response(response):
                key = (response.status, response.request.method, response.url.split("?", 1)[0])
                if key in expected:
                    expected.remove(key)
                    observed_expected.append(key)
                elif response.status >= 400:
                    failures.append(f"{response.status} {response.url}")
            context.on("response", observe_response)
            page = context.new_page()
            try:
                yield page
                self.assertFalse(errors, errors)
                self.assertFalse(external, external)
                self.assertFalse(failures, failures)
                self.assertFalse(expected, expected)
            except Exception:
                self.screenshot(page, f"99-failure-{scenario}")
                raise
            finally:
                (self.output / f"observations-{scenario}.txt").write_text(
                    f"SHA: {os.getenv('GITHUB_SHA', 'local')}\nChromium: {browser.version}\n"
                    f"Page errors: {errors}\nExternal requests: {external}\nHTTP errors: {failures}\n"
                    f"Expected HTTP observed: {observed_expected}\nExpected HTTP missing: {expected}\n",
                    encoding="utf-8",
                )
                context.close()
                browser.close()

    def goto(self, page, name, args=None):
        from playwright.sync_api import expect

        response = page.goto(self.live_server_url + reverse(name, args=args))
        self.assertEqual(response.status, 200)
        expect(page.locator("html")).to_have_attribute("data-vq-icons", "")

    def login(self, page, user, password):
        from playwright.sync_api import expect

        page.context.clear_cookies()
        page.goto(self.live_server_url + reverse("login"))
        page.locator('[name="username"]').fill(user.username)
        page.locator('[name="password"]').fill(password)
        page.get_by_role("button", name="Войти").click()
        expect(page.get_by_role("heading", name="Рабочий центр")).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-vq-icons", "")

    def screenshot(self, page, name):
        page.screenshot(path=self.output / f"{name}.png", full_page=True, animations="disabled")

    def no_overflow(self, page):
        sizes = page.evaluate("""() => ({
            viewport: document.documentElement.clientWidth,
            document: document.documentElement.scrollWidth,
            body: document.body.scrollWidth
        })""")
        print(f"reflow {sizes}", flush=True)
        self.assertLessEqual(max(sizes["document"], sizes["body"]), sizes["viewport"])

    def desktop_baseline(self, actor):
        # One-time A/B on identical synthetic data. Historical files are read from Git,
        # never copied into the maintained application. ORM and rendering precede Playwright.
        baseline = "e7d43b91a28e793c15f9b1cf3b331c29563163e8"
        if subprocess.run(["git", "cat-file", "-e", baseline], check=False, capture_output=True).returncode:
            return {}
        paths = (
            "portal/templates/portal/components/header.html",
            "portal/templates/portal/components/navigation.html",
            "tasks/templates/tasks/rows.html",
        )
        historical = {
            path.split("/templates/", 1)[1]: subprocess.check_output(
                ["git", "show", f"{baseline}:{path}"], text=True, encoding="utf-8",
            ) for path in paths
        }
        self.client.force_login(actor)
        routes = ("home", "tasks:index")
        current = {route: self.client.get(reverse(route)).content.decode("utf-8") for route in routes}
        templates = deepcopy(settings.TEMPLATES)
        templates[0]["APP_DIRS"] = False
        templates[0]["OPTIONS"]["loaders"] = [
            ("django.template.loaders.locmem.Loader", historical),
            "django.template.loaders.filesystem.Loader",
            "django.template.loaders.app_directories.Loader",
        ]
        with override_settings(TEMPLATES=templates):
            previous = {route: self.client.get(reverse(route)).content.decode("utf-8") for route in routes}
        return {route: [previous[route], current[route]] for route in routes}

    def test_empty_workspace(self):
        from playwright.sync_api import expect

        reader = worker("reader")
        password = uuid4().hex
        reader.set_password(password)
        reader.save(update_fields=["password"])
        reader.user_permissions.remove(Permission.objects.get(
            content_type__app_label="tasks", codename="add_task",
        ))
        self.assertEqual(workspace_counts(reader, timezone.now()),
                         {"attention": 0, "check": 0, "overdue": 0, "unassigned": 0})
        with self.browser_page("empty") as page:
            self.login(page, reader, password)
            self.screenshot(page, "01-empty-reader-1366")
            expect(page.get_by_text("В этой выборке нет открытых задач.")).to_be_visible()
            expect(page.get_by_text("Ожиданий пока нет.")).to_be_visible()
            expect(page.get_by_role("link", name="Зарегистрировать")).to_have_count(0)
            expect(page.get_by_role("link", name="Сводка", exact=True)).to_have_count(0)
            self.no_overflow(page)

    def test_workspace(self):
        from playwright.sync_api import expect

        actor = worker("analyst_" + "longname" * 12)
        manager = worker("manager")
        password = uuid4().hex
        for user in (actor, manager):
            user.set_password(password)
            user.save(update_fields=["password"])
            user.user_permissions.add(Permission.objects.get(
                content_type__app_label="documents", codename="view_document",
            ))
        actor.first_name = "Александр"
        actor.last_name = "Сотрудник " + "ДлиннаяФамилия" * 6
        actor.save(update_fields=["first_name", "last_name"])
        manager.first_name = "Сергей"
        manager.last_name = "Иванов"
        manager.save(update_fields=["first_name", "last_name"])
        manager.user_permissions.add(Permission.objects.get(
            content_type__app_label="tasks", codename="change_task",
        ))
        direction = Direction.objects.create(code="browser", name="Путевые листы")
        now = timezone.now()
        # Register a historical task through the service, with a valid chronology.
        # Change only the fixture's creation default, not the application clock.
        with patch.object(Task._meta.get_field("created_at"), "get_default",
                          return_value=now - timedelta(days=2)):
            waiting = register_task(**registration(
                actor, direction, status=TaskStatus.WAITING,
                title="Сверка путевых листов — ожидание ответа участка",
                wait_reason="Ожидается исправленный оригинал",
                wait_until=now - timedelta(minutes=30), due_at=now - timedelta(hours=1),
            ))
        long_title = "Проверка " + "ДлинноеНаименованиеБезПробелов" * 7
        ongoing = register_task(**registration(
            actor, direction, status=TaskStatus.IN_PROGRESS,
            title=long_title, due_at=now + timedelta(days=1),
        ))
        register_task(**registration(manager, direction, title="Свободная задача"))
        register_task(**registration(
            manager, direction, status=TaskStatus.IN_PROGRESS, title="Задача руководителя",
        ))
        apply_command(
            task_id=ongoing.pk, actor=manager, kind=TaskEvent.Kind.COMMENT,
            version=ongoing.version, command_key=uuid4(), text="Уточнение по сверке",
        )
        self.assertLess(waiting.created_at, waiting.wait_until)
        self.assertTrue(waiting.is_wait_due(now))
        metrics = workspace_counts(actor, now)
        self.assertEqual(metrics, {"attention": 1, "check": 1, "overdue": 1, "unassigned": 1})
        self.assertEqual(available_notifications(actor).filter(read_at__isnull=True).count(), 1)

        baseline = self.desktop_baseline(actor)
        with self.browser_page("workspace") as page:
            self.login(page, actor, password)
            for route, pair in baseline.items():
                counts = page.evaluate("""pair => pair.map(html => {
                    const doc = new DOMParser().parseFromString(html, 'text/html');
                    return {bytes: new TextEncoder().encode(html).length,
                        elements: doc.querySelectorAll('*').length,
                        taskLinks: doc.querySelectorAll('.vq-task-table .vq-record-link, .d-xl-none .vq-record-link').length};
                })""", pair)
                print(f"G06-D HTML/DOM {route}: {counts[0]} -> {counts[1]}", flush=True)
                self.assertLess(counts[1]["bytes"], counts[0]["bytes"])
                self.assertLess(counts[1]["elements"], counts[0]["elements"])
                self.assertEqual(counts[0]["taskLinks"], 2 * counts[1]["taskLinks"])

            expect(page.get_by_text("Срок контроля истёк")).to_be_visible()
            expect(page.get_by_role("link", name="Зарегистрировать")).to_be_visible()
            expect(page.get_by_role("link", name="Сводка", exact=True)).to_have_count(0)
            expect(page.get_by_role("link", name="Уведомления, непрочитанных 1")).to_be_visible()

            for width, height in ((1920, 1080), (1440, 900), (1366, 768), (1024, 768), (320, 844)):
                with self.subTest(viewport=f"{width}x{height}"):
                    page.set_viewport_size({"width": width, "height": height})
                    self.screenshot(page, f"02-workspace-{width}x{height}")
                    self.no_overflow(page)
                    expect(page.locator(".vq-task-table")).to_be_visible()
                    expect(page.locator(".vq-task-table tbody tr")).to_have_count(2)
                    expect(page.locator('[aria-labelledby="queue-title"] .vq-record-link')).to_have_count(2)
                    expect(page.get_by_role("navigation", name="Основная навигация")).to_be_visible()
                    if width >= 1024:
                        self.assertTrue(page.locator("#platform-navigation").evaluate(
                            "(el) => getComputedStyle(el).position === 'sticky'"
                        ))
                    identity = page.locator(".vq-workspace-identity span")
                    expect(identity).to_have_text(actor.get_full_name())
                    expect(identity).to_have_attribute("title", actor.get_full_name())
                    if width >= 1024:
                        heading = page.locator(".vq-workspace-heading").bounding_box()
                        action = page.get_by_role("link", name="Зарегистрировать").bounding_box()
                        self.assertAlmostEqual(heading["y"], action["y"], delta=1)
                    assignees = page.locator('[aria-labelledby="queue-title"] .text-truncate:visible')
                    expect(assignees).to_have_count(2)
                    for assignee in assignees.all():
                        expect(assignee).to_have_text(actor.get_full_name())
                        expect(assignee).to_have_attribute("title", f"{actor.get_full_name()} ({actor.username})")
                    self.assertTrue(page.get_by_role("link", name=long_title, exact=True).filter(
                        visible=True,
                    ).first.is_visible())
                    if width == 320:
                        self.assertTrue(page.locator(".vq-workspace-metrics .col").evaluate_all(
                            "(cols) => cols.every(col => col.clientWidth === cols[0].parentElement.clientWidth)",
                        ))
                        region = page.get_by_role("region", name="Таблица задач")
                        region.focus()
                        expect(region).to_be_focused()
                        self.assertTrue(region.evaluate("(el) => el.scrollWidth > el.clientWidth"))
                        page.keyboard.press("End")
                        page.keyboard.press("Home")
                        region.evaluate("(el) => el.scrollLeft = 0")
                        page.keyboard.press("ArrowRight")
                        page.wait_for_function("document.querySelector('.table-responsive').scrollLeft > 0")
                        page.keyboard.press("Tab")
                        expect(region.get_by_role("link").first).to_be_focused()
                    for scope, count in metrics.items():
                        expect(page.locator(f'.vq-metric[href$="scope={scope}"] strong')).to_have_text(str(count))

            page.set_viewport_size({"width": 1366, "height": 768})
            self.goto(page, "home")
            page.keyboard.press("Tab")
            expect(page.locator(".vq-skip")).to_be_focused()
            self.assertTrue(page.locator(".vq-skip").is_visible())
            page.keyboard.press("Enter")
            expect(page.locator("#main")).to_be_focused()
            page.get_by_role("link", name="Общий поток").click()
            expect(page.get_by_role("link", name="Общий поток")).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("link", name="Задача руководителя", exact=True)).to_be_visible()
            page.locator('.vq-metric[href$="scope=overdue"]').click()
            expect(page.locator("nav[aria-label='Основная навигация'] a[aria-current='page']")).to_have_text("Задачи")
            expect(page.locator("nav[aria-label='Страницы задач']")).to_contain_text(f"из {metrics['overdue']}")
            page.set_viewport_size({"width": 1024, "height": 768})
            expect(page.locator("#task-registry .vq-task-table")).to_be_visible()
            expect(page.locator("#task-registry .vq-record-link")).to_have_count(1)
            self.no_overflow(page)
            page.set_viewport_size({"width": 1366, "height": 768})
            expect(page.locator("#task-registry .vq-task-table")).to_be_visible()
            old_registry = page.locator("#task-registry").element_handle()
            page.locator("#id_q").fill("Сверка")
            with page.expect_response(lambda response: response.request.headers.get("hx-request") == "true") as swap:
                page.locator("#task-filter-submit").click()
            self.assertEqual(swap.value.status, 200)
            page.wait_for_function("(old) => !old.isConnected", arg=old_registry)
            expect(page.locator("#task-registry form #id_q")).to_have_value("Сверка")
            expect(page).to_have_url(re.compile(r"q="))
            result = page.locator("#task-registry .vq-record-link:visible")
            expect(result).to_have_count(1)
            expect(result).to_have_text(waiting.title)
            result.click()
            expect(page).to_have_url(re.compile(r"/tasks/\d+/"))
            self.goto(page, "home")
            page.get_by_role("link", name="Документы", exact=True).click()
            expect(page.locator("nav[aria-label='Основная навигация'] a[aria-current='page']")).to_have_text("Документы")
            self.goto(page, "home")
            page.get_by_role("link", name="Уведомления, непрочитанных 1").click()
            expect(page.get_by_text("Не прочитано", exact=False)).to_be_visible()
            self.goto(page, "home")
            menu = page.get_by_role("button", name=re.compile("Меню пользователя"))
            menu.click()
            expect(page.get_by_role("link", name="Профиль")).to_be_visible()
            page.keyboard.press("Escape")
            expect(menu).to_be_focused()

            # One persistent, non-modal navigation at desktop and narrow reflow.
            nav = page.get_by_role("navigation", name="Основная навигация")
            first = nav.get_by_role("link", name="Рабочий центр")
            first.focus()
            page.keyboard.press("Tab")
            expect(nav.get_by_role("link", name="Задачи", exact=True)).to_be_focused()
            page.keyboard.press("Shift+Tab")
            expect(first).to_be_focused()
            for width, height in ((1024, 768), (320, 844), (1366, 768)):
                page.set_viewport_size({"width": width, "height": height})
                expect(nav).to_be_visible()
                expect(first).to_be_focused()
                expect(page.locator(".offcanvas-backdrop")).to_have_count(0)
                self.assertTrue(page.locator(".vq-skip, .vq-header, #main").evaluate_all(
                    "(els) => els.every(el => !el.inert)"
                ))
                self.no_overflow(page)
            # Independent text-resize probe (not a claim of actual browser zoom or WCAG certification).
            page.set_viewport_size({"width": 1920, "height": 1080})
            page.evaluate("document.documentElement.style.fontSize = '200%'")
            self.no_overflow(page)
            expect(nav).to_be_visible()
            expect(page.get_by_role("link", name="Зарегистрировать")).to_be_visible()
            self.screenshot(page, "03-workspace-text-200")
            page.evaluate("document.documentElement.style.fontSize = ''")
            page.set_viewport_size({"width": 1366, "height": 768})

            self.login(page, manager, password)
            self.screenshot(page, "04-manager-1366")
            self.no_overflow(page)
            expect(page.locator(".vq-workspace-identity")).to_contain_text("Сергей Иванов")
            expect(page.get_by_role("link", name="Задача руководителя", exact=True)).to_be_visible()
            page.get_by_role("link", name="Сводка", exact=True).click()
            expect(page.locator("nav[aria-label='Основная навигация'] a[aria-current='page']")).to_have_text("Сводка")
            print("G06-D workspace scenarios: PASS", flush=True)

    def tasks_users(self, *, documents=False, management=False):
        """Independent, ordinary employee names; no ORM inside Playwright."""
        actor, other = worker("ivanov"), worker("petrova")
        password = uuid4().hex
        for user, first, last in ((actor, "Сергей", "Иванов"), (other, "Анна", "Петрова")):
            user.first_name, user.last_name = first, last
            user.set_password(password)
            user.save(update_fields=["first_name", "last_name", "password"])
            if documents:
                user.user_permissions.add(Permission.objects.get(
                    content_type__app_label="documents", codename="view_document",
                ))
        if management:
            actor.user_permissions.add(Permission.objects.get(
                content_type__app_label="tasks", codename="change_task",
            ))
        direction = Direction.objects.create(code="waybills", name="Путевые листы")
        return actor, other, password, direction

    def open_command(self, page, task_id, kind):
        from playwright.sync_api import expect

        form = page.locator(f'form[action*="/tasks/{task_id}/commands/{kind}/"]')
        expect(form).to_have_count(1)
        details = form.locator("xpath=ancestor::details[1]")
        if details.count() and not details.evaluate("(el) => el.open"):
            details.locator("summary").click()
        return form

    def assert_task_state(self, page, state):
        from playwright.sync_api import expect

        expect(page.locator("main header .vq-task-status")).to_have_text(state)

    def test_tasks_registration_and_execution(self):
        from playwright.sync_api import expect

        actor, other, password, direction = self.tasks_users()
        for index in range(27):
            register_task(**registration(other, direction, title=f"Проверка путевого листа № {index + 1:03}"))
        title = "Сверка путевых листов за смену"
        with self.browser_page("tasks-execution") as page:
            self.login(page, actor, password)
            self.goto(page, "tasks:index")
            self.screenshot(page, "g062-01-registry-1366")
            self.no_overflow(page)
            expect(page.get_by_role("navigation", name="Страницы задач")).to_contain_text("из 27")
            page.get_by_role("link", name="Следующая").click()
            expect(page.get_by_role("navigation", name="Страницы задач")).to_contain_text("26–27 из 27")
            page.get_by_role("link", name="Зарегистрировать").click()
            expect(page.get_by_role("heading", name="Регистрация задачи")).to_be_visible()
            self.screenshot(page, "g062-02-register-1366")
            page.locator("#id_title").fill(title)
            page.locator("#id_description").fill("Служебная записка участка: проверить рейсы и исправить расхождения.")
            page.locator("#id_direction").select_option(str(direction.pk))
            page.get_by_role("button", name="Зарегистрировать и взять в работу").click()
            expect(page.get_by_role("heading", name=title)).to_be_visible()
            self.assert_task_state(page, "В работе")
            task_id = int(re.search(r"/tasks/(\d+)/", page.url).group(1))
            self.no_overflow(page)
            self.screenshot(page, "g062-03-in-progress-1366")
            page.get_by_role("link", name="Изменить сведения").click()
            expect(page.get_by_role("heading", name=re.compile("Изменение задачи"))).to_be_visible()
            self.screenshot(page, "g062-11-edit-1366")
            page.locator("#id_priority").select_option("2")
            page.get_by_role("button", name="Сохранить").click()
            expect(page.get_by_text("Высокий", exact=True)).to_be_visible()
            form = self.open_command(page, task_id, "comment")
            form.locator("textarea").fill("Проверены первичные данные.")
            form.get_by_role("button", name="Добавить", exact=True).click()
            expect(page.get_by_text("Проверены первичные данные.", exact=True)).to_be_visible()
            self.goto(page, "tasks:index")
            old = page.locator("#task-registry").element_handle()
            page.locator("#id_q").fill(title)
            with page.expect_response(lambda response: response.request.headers.get("hx-request") == "true") as swap:
                page.locator("#task-filter-submit").click()
            self.assertEqual(swap.value.status, 200)
            page.wait_for_function("(old) => !old.isConnected", arg=old)
            expect(page.locator("#task-registry .vq-record-link:visible")).to_have_count(1)
            self.screenshot(page, "g062-04-filtered-1366")
            page.locator("#task-registry .vq-record-link:visible").click()
            for width, height in ((1920, 1080), (1440, 900), (1024, 768), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                if width == 320:
                    actions = page.locator("main header > .flex-shrink-0")
                    self.assertTrue(actions.evaluate("""el => (
                        el.getBoundingClientRect().right <= el.parentElement.getBoundingClientRect().right + 1
                    )"""))
                    expect(actions.get_by_role("link", name="Изменить сведения")).to_be_visible()
                    expect(actions.get_by_role("link", name="Завершение")).to_be_visible()
                self.no_overflow(page)
                expect(page.get_by_role("heading", name=title)).to_be_visible()
                self.screenshot(page, f"g062-05-card-{width}x{height}")
            page.set_viewport_size({"width": 1366, "height": 768})
            form = self.open_command(page, task_id, "completed")
            form.locator("textarea").fill("Расхождения устранены, данные сверены.")
            form.get_by_role("button", name="Завершить", exact=True).click()
            self.assert_task_state(page, "Завершена")
            expect(page.get_by_text("Расхождения устранены, данные сверены.", exact=True)).to_be_visible()
            self.screenshot(page, "g062-06-completed-1366")
            page.get_by_role("link", name="К задачам").click()
            expect(page.locator("#id_q")).to_have_value(title)

    def test_tasks_responsibility_and_waiting(self):
        from playwright.sync_api import expect

        actor, other, password, direction = self.tasks_users()
        task = register_task(**registration(actor, direction, title="Запрос исправленного табеля"))
        control = timezone.localtime(timezone.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
        with self.browser_page("tasks-waiting") as page:
            self.login(page, actor, password)
            self.goto(page, "tasks:detail", [task.pk])
            page.get_by_role("button", name="Принять в работу").click()
            self.assert_task_state(page, "В работе")
            form = self.open_command(page, task.pk, "assigned")
            form.locator("select").select_option(str(other.pk))
            form.locator("textarea").fill("Передача дневной смене.")
            form.get_by_role("button", name="Передать", exact=True).click()
            expect(page.get_by_text("Передача дневной смене.", exact=True)).to_be_visible()
            expect(page.get_by_role("link", name="Изменить сведения")).to_have_count(0)
            expect(page.locator(f'form[action*="/tasks/{task.pk}/commands/completed/"]')).to_have_count(0)
            self.login(page, other, password)
            self.goto(page, "tasks:detail", [task.pk])
            form = self.open_command(page, task.pk, "waiting")
            form.locator('input[name="text"]').fill("Ожидаем исправленный оригинал")
            form.locator('input[name="wait_until"]').fill(control)
            form.get_by_role("button", name="Назначить следующий контроль").click()
            self.assert_task_state(page, "Ожидание")
            expect(page.locator("aside").filter(has=page.get_by_role("heading", name="Сведения о работе"))).to_contain_text("Следующий контроль")
            self.screenshot(page, "g062-07-waiting-1366")
            page.locator(f'form[action*="/tasks/{task.pk}/commands/resumed/"]').get_by_role("button", name="Продолжить работу").click()
            self.assert_task_state(page, "В работе")

    def test_tasks_document_context(self):
        from playwright.sync_api import expect

        actor, _other, password, direction = self.tasks_users(documents=True)
        kind = DocumentType.objects.create(code="report", name="Отчёт")
        originals = []
        for index, title in enumerate(("Служебная записка участка", "Акт сверки")):
            originals.append(Document.objects.create(
                title=title, document_type=kind, direction=direction, organization_scope="common",
                document_date=timezone.localdate(), registered_by=actor, original_filename="source.txt",
                relative_path=f"Путевые листы/Общие/2026/original-{index}.txt",
                sha256=str(index + 1) * 64, size_bytes=8,
            ))
        task = register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS,
                                            title="Исправление путевых листов по СЗ"))
        change_task_document(
            task_id=task.pk, actor=actor, kind=TaskEvent.Kind.DOCUMENT_ATTACHED, version=task.version,
            command_key=uuid4(), document_id=originals[0].pk, role=DocumentRole.BASIS,
        )
        with self.browser_page("tasks-documents") as page:
            self.login(page, actor, password)
            self.goto(page, "tasks:detail", [task.pk])
            expect(page.get_by_role("link", name=re.compile(originals[0].title)).first).to_be_visible()
            page.get_by_role("link", name="Прикрепить из архива").click()
            page.locator(f'input[name="document_id"][value="{originals[1].pk}"]').check()
            page.locator('select[name="role"]').select_option("result")
            page.get_by_role("button", name="Прикрепить", exact=True).click()
            form = self.open_command(page, task.pk, "completed")
            form.get_by_text("Выбрать из прикреплённых результатов", exact=False).click()
            form.locator(f'button[name="result_pick"][value="{originals[1].pk}"]').click()
            expect(page.locator('input[name="result_document_ids"]')).to_have_value(str(originals[1].pk))
            page.locator(f'form[action*="/tasks/{task.pk}/commands/completed/"]').get_by_role("button", name="Завершить", exact=True).click()
            self.assert_task_state(page, "Завершена")
            self.screenshot(page, "g062-08-document-result-1366")
            result_link = page.get_by_role("link", name=re.compile(originals[1].title)).first
            result_link.click()
            expect(page).to_have_url(re.compile(r"/documents/\d+/"))
            expect(page.get_by_text(f"З-{task.pk}", exact=False).first).to_be_visible()
        task.refresh_from_db()
        self.assertEqual(task.events.get(kind=TaskEvent.Kind.COMPLETED).details["result_document_ids"], [originals[1].pk])

    def test_tasks_alternative_states(self):
        from playwright.sync_api import expect

        actor, _other, password, direction = self.tasks_users(management=True)
        task = register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS, title="Контрольный акт"))
        cancel_task = register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS, title="Лишний запрос"))
        url = self.live_server_url + reverse("tasks:command", args=[task.pk, "completed"])
        with self.browser_page("tasks-alternatives", expected_http=((400, "POST", url), (409, "POST", url))) as page:
            self.login(page, actor, password)
            self.goto(page, "tasks:detail", [task.pk])
            complete = self.open_command(page, task.pk, "completed")
            complete.get_by_role("button", name="Завершить", exact=True).click()
            expect(page.get_by_text("Укажите фактический результат текстом или выберите документ.", exact=True)).to_be_visible()
            self.screenshot(page, "g062-09-validation-1366")
            # Concurrent update through another real browser tab; same authenticated session.
            self.goto(page, "tasks:detail", [task.pk])
            second = page.context.new_page()
            try:
                self.goto(second, "tasks:edit", [task.pk])
                second.locator("#id_priority").select_option("2")
                second.get_by_role("button", name="Сохранить").click()
                expect(second).to_have_url(self.live_server_url + reverse("tasks:detail", args=[task.pk]))
                expect(second.get_by_text("Высокий", exact=True)).to_be_visible()
            finally:
                second.close()
            complete = self.open_command(page, task.pk, "completed")
            complete.locator("textarea").fill("Сохранить введённый результат")
            complete.get_by_role("button", name="Завершить", exact=True).click()
            expect(page.get_by_role("alert").filter(has_text="Задача изменилась")).to_be_visible()
            expect(page.locator(f'form[action*="/tasks/{task.pk}/commands/completed/"] textarea')).to_have_value("Сохранить введённый результат")
            self.screenshot(page, "g062-10-conflict-1366")
            self.open_command(page, task.pk, "completed").get_by_role("button", name="Завершить", exact=True).click()
            self.assert_task_state(page, "Завершена")
            expect(page.get_by_text("Сохранить введённый результат", exact=True)).to_be_visible()
            form = self.open_command(page, task.pk, "reopened")
            form.locator("textarea").fill("Нужно уточнение")
            form.get_by_role("button", name="Возобновить", exact=True).click()
            self.assert_task_state(page, "В работе")
            self.goto(page, "tasks:detail", [cancel_task.pk])
            form = self.open_command(page, cancel_task.pk, "cancelled")
            form.locator("textarea").fill("Запрос утративший актуальность")
            form.get_by_role("button", name="Отменить задачу", exact=True).click()
            self.assert_task_state(page, "Отменена")
            self.goto(page, "tasks:detail", [task.pk])
            form = self.open_command(page, task.pk, "deleted")
            form.locator("textarea").fill("Ошибочная регистрация")
            form.get_by_role("button", name="Удалить регистрацию", exact=True).click()
            expect(page.get_by_text("Регистрация удалена.", exact=False)).to_be_visible()
            form = self.open_command(page, task.pk, "restored")
            form.locator("textarea").fill("Восстановить для контроля")
            form.get_by_role("button", name="Восстановить", exact=True).click()
            self.assert_task_state(page, "В работе")
            self.goto(page, "tasks:index")
            page.locator("#id_q").fill("Нет такого поручения")
            page.locator("#task-filter-submit").click()
            expect(page.get_by_text("В этой выборке нет задач.", exact=True)).to_be_visible()
