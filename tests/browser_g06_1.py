"""G06: desktop Django HTTP, PostgreSQL, Chromium and accessibility reflow."""
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group, Permission
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.defaults import server_error

from directories.models import Department, Direction
from documents.models import ArchivePolicy, Document, DocumentEvent, DocumentType
from documents.registration import register_employee_original
from documents.storage import stage_upload
from tasks.document_operations import change_task_document
from tasks.models import DocumentRole, Notification, Task, TaskEvent, TaskPriority, TaskStatus
from tasks.notifications import available_notifications
from tasks.queries import workspace_counts
from tasks.services import apply_command, register_task
from tests.test_document_views import PNG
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
        if name in {
            "02-workspace-1366x768", "g062-01-registry-1366", "g062-02-register-1366",
            "g062-03-in-progress-1366", "g062-09-validation-1366", "g063-01-register-1366",
            "g063-02-validation-1366", "g063-03-detail-1366x768", "g063-04-registry-1366",
            "g063-09-batch-1366", "g064-02-summary-1366x768", "g064-05-notifications-1366x768",
            "g064-07-login-1366", "g064-09-profile-1366", "g064-11-password-error-1366",
            "f13-01-mixed-handoff", "f13-02-original-picker",
        }:
            self.accessibility_report(page, name)

    def accessibility_report(self, page, name):
        """CI-only axe injection; no runtime resource or network request."""
        path = os.environ.get("VEQTA_AXE_PATH")
        if not path:
            return
        if not page.evaluate("() => Boolean(window.axe)"):
            page.add_script_tag(path=path)
        report = page.evaluate(r"""async () => {
            const result = await axe.run(document, {
                runOnly: {type: 'tag', values: [
                    'wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22a', 'wcag22aa'
                ]}
            });
            const rules = items => items.map(rule => ({
                id: rule.id, impact: rule.impact, help: rule.help,
                nodes: rule.nodes.map(node => ({
                    target: node.target, failureSummary: node.failureSummary,
                    checks: [...node.any, ...node.all, ...node.none].map(check => ({
                        id: check.id, data: check.id === 'color-contrast' ? check.data : undefined
                    }))
                }))
            }));
            // Computed colours for unresolved axe checks and representative controls.
            const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
            const rgb = value => (value.match(/[\d.]+/g) || []).map(Number);
            const blend = (front, back) => {
                const a = front.length === 4 ? front[3] : 1;
                return front.slice(0, 3).map((c, i) => c * a + back[i] * (1 - a));
            };
            const background = el => {
                const layers = [];
                for (let node = el; node; node = node.parentElement) {
                    layers.push(rgb(getComputedStyle(node).backgroundColor));
                }
                return layers.reverse().reduce((back, front) => blend(front, back), [255, 255, 255]);
            };
            const lum = color => color.slice(0, 3).map(v => {
                const c = v / 255;
                return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
            }).reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
            const ratio = (a, b) => {
                const values = [lum(a), lum(b)].sort((x, y) => y - x);
                return (values[0] + 0.05) / (values[1] + 0.05);
            };
            const inspect = (selector, el) => {
                const css = getComputedStyle(el);
                const bg = background(el);
                const fg = blend(rgb(css.color), bg);
                const rect = el.getBoundingClientRect();
                return {selector, fg: css.color, bg, fontSize: css.fontSize,
                    fontWeight: css.fontWeight, ratio: ratio(fg, bg),
                    border: css.borderTopColor, borderRatio: ratio(
                        blend(rgb(css.borderTopColor), background(el.parentElement)), background(el.parentElement)
                    ),
                    backgroundImage: css.backgroundImage === 'none' ? 'none' : 'present',
                    top: rect.top, bottom: rect.bottom};
            };
            const unresolved = result.incomplete.filter(rule => rule.id === 'color-contrast')
                .flatMap(rule => rule.nodes.map(node => node.target))
                .filter(target => target.length === 1 && typeof target[0] === 'string')
                .map(target => target[0]);
            const representative = ['.nav-link.active', '.btn-primary', '.btn-outline-secondary',
                '.vq-record-link', '.text-danger', '.alert', '.form-select', '.form-control',
                '.badge', '.text-body-secondary'];
            const computed = [...new Set([...unresolved, ...representative])].flatMap(selector => {
                const el = [...document.querySelectorAll(selector)].find(visible);
                return el ? [inspect(selector, el)] : [];
            });
            const brokenReferences = [...document.querySelectorAll('[aria-describedby], [aria-labelledby]')]
                .flatMap(el => ['aria-describedby', 'aria-labelledby'].flatMap(attr =>
                    (el.getAttribute(attr) || '').split(/\s+/).filter(Boolean)
                        .filter(id => !document.getElementById(id))
                        .map(id => ({element: el.id || el.tagName, attr, id}))));
            return {version: axe.version, violations: rules(result.violations),
                incomplete: rules(result.incomplete),
                passedRules: result.passes.map(rule => rule.id),
                contrast: rules(result.passes.filter(rule => rule.id === 'color-contrast')),
                computed, brokenReferences, scrollY: window.scrollY};
        }""")
        (self.output / f"axe-{name}.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        print(f"F13 AXE {name}: {report['version']}; "
              f"violations={len(report['violations'])}; incomplete={len(report['incomplete'])}", flush=True)
        self.assertFalse(report["violations"], f"axe violations in {name}")
        self.assertFalse(report["brokenReferences"], report["brokenReferences"])


    def no_overflow(self, page):
        sizes = page.evaluate("""() => ({
            viewport: document.documentElement.clientWidth,
            document: document.documentElement.scrollWidth,
            body: document.body.scrollWidth
        })""")
        print(f"reflow {sizes}", flush=True)
        self.assertLessEqual(max(sizes["document"], sizes["body"]), sizes["viewport"])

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

        with self.browser_page("workspace") as page:
            self.login(page, actor, password)
            expect(page.get_by_text("Срок контроля истёк")).to_be_visible()
            expect(page.get_by_role("link", name="Зарегистрировать")).to_be_visible()
            expect(page.get_by_role("link", name="Сводка", exact=True)).to_have_count(0)
            expect(page.get_by_role("link", name="Уведомления 1 непрочитанных")).to_be_visible()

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
                        sidebar = page.locator("#platform-navigation")
                        self.assertTrue(sidebar.evaluate("(el) => getComputedStyle(el).position === 'sticky'"))
                        self.assertTrue(sidebar.evaluate("""el => Math.abs(
                            el.getBoundingClientRect().height
                            - (window.innerHeight - document.querySelector('.vq-header').getBoundingClientRect().height)
                        ) <= 1"""))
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
            page.get_by_role("link", name="Уведомления 1 непрочитанных").click()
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
            details.locator(":scope > summary").click()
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
                    expect(page.locator("#completion > summary")).to_be_visible()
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

    def document_fixture(self):
        # The existing integration test convention: real files, isolated roots, no runtime CIFS fallback.
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        archive, staging = root / "archive", root / "staging"
        for directory in (archive, staging, root / "trash"):
            directory.mkdir()
        config = override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
        config.enable()
        self.addCleanup(config.disable)
        for module in ("views", "registration", "reclassification"):
            guard = patch(f"documents.{module}.storage_roots", return_value=(archive, staging))
            guard.start()
            self.addCleanup(guard.stop)
        actor, reader, password, direction = self.tasks_users(documents=True)
        actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("add_document", "change_document"),
        ))
        reader.user_permissions.remove(Permission.objects.get(
            content_type__app_label="tasks", codename="add_task",
        ))
        kind = DocumentType.objects.create(code="report", name="Отчёт")
        ArchivePolicy.objects.create(direction=direction, folder="01. Путевые листы", monthly=True)
        return actor, reader, password, direction, kind, archive, staging

    def seed_original(self, actor, direction, kind, staging, title, filename, content):
        return register_employee_original(
            actor=actor, document=Document(
                title=title, document_type=kind, direction=direction, organization_scope="common",
                document_date=date(2026, 12, 14), registered_by=actor, original_filename=filename,
            ), staged=stage_upload(staging, [content]),
        )

    def fill_document(self, page, direction, kind, title):
        page.locator("#id_document_type").select_option(str(kind.pk))
        page.locator("#id_title").fill(title)
        page.locator("#id_direction").select_option(str(direction.pk))
        page.locator("#id_organization_scope").select_option("common")
        page.locator("#id_document_date").fill("2026-12-14")

    def upload_bytes(self, page, selector, name, content, mime="application/octet-stream"):
        page.locator(selector).set_input_files({"name": name, "mimeType": mime, "buffer": content})

    def assert_download(self, page, name, content):
        with page.expect_download() as pending:
            page.get_by_role("link", name=name, exact=True).click()
        self.assertEqual(Path(pending.value.path()).read_bytes(), content)

    def test_documents_registration_and_download(self):
        from playwright.sync_api import expect

        actor, _reader, password, direction, kind, archive, staging = self.document_fixture()
        title = "Акт проверки оригинала"
        url = self.live_server_url + reverse("documents:register")
        with self.browser_page("documents-registration", expected_http=((400, "POST", url),)) as page:
            self.login(page, actor, password)
            self.goto(page, "documents:index")
            page.get_by_role("link", name="Добавить документ", exact=True).click()
            self.screenshot(page, "g063-01-register-1366")
            self.fill_document(page, direction, kind, title)
            page.locator("#id_document_date").fill("")
            self.upload_bytes(page, "#id_original", "scan.png", PNG, "image/png")
            page.get_by_role("button", name="Зарегистрировать", exact=True).click()
            expect(page.get_by_text("Укажите дату документа или отчётный период.", exact=True)).to_be_visible()
            expect(page.locator("#id_title")).to_have_value(title)
            self.screenshot(page, "g063-02-validation-1366")
            page.locator("#id_document_date").fill("2026-12-14")
            self.upload_bytes(page, "#id_original", "scan.png", PNG, "image/png")
            page.get_by_role("button", name="Зарегистрировать", exact=True).click()
            expect(page.get_by_role("heading", name=title)).to_be_visible()
            document_id = int(re.search(r"/documents/(\d+)/", page.url).group(1))
            expect(page.get_by_text("scan.png", exact=True)).to_be_visible()
            page.get_by_text("Контроль целостности · SHA-256").click()
            expect(page.get_by_text(hashlib.sha256(PNG).hexdigest(), exact=True)).to_be_visible()
            self.assert_download(page, "Скачать оригинал", PNG)
            with page.expect_popup() as opened:
                page.get_by_role("link", name="Просмотреть", exact=True).click()
            preview = opened.value
            try:
                expect(preview.locator("img")).to_be_visible()
                self.assertTrue(preview.locator("img").evaluate("(el) => el.complete && el.naturalWidth > 0"))
            finally:
                preview.close()
            for width, height in ((1920, 1080), (1440, 900), (1366, 768), (1024, 768), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                self.no_overflow(page)
                self.screenshot(page, f"g063-03-detail-{width}x{height}")
            page.set_viewport_size({"width": 1366, "height": 768})
            page.get_by_role("link", name="К документам", exact=True).click()
            expect(page.get_by_role("link", name=title, exact=True)).to_be_visible()
        doc = Document.objects.get(pk=document_id)
        self.assertEqual((archive / doc.relative_path).read_bytes(), PNG)
        self.assertEqual(doc.sha256, hashlib.sha256(PNG).hexdigest())
        self.assertFalse(list(staging.iterdir()))

    def test_documents_search_and_archive(self):
        from playwright.sync_api import expect

        actor, _reader, password, direction, kind, archive, staging = self.document_fixture()
        documents = [
            self.seed_original(actor, direction, kind, staging, f"Сверка за смену {i:02}",
                               f"report-{i:02}.txt", f"original {i}".encode())
            for i in range(27)
        ]
        target = documents[0]
        parts = target.relative_path.split("/")[:-1]
        with self.browser_page("documents-search") as page:
            self.login(page, actor, password)
            self.goto(page, "documents:index")
            expect(page.get_by_role("status").filter(has_text="Найдено документов")).to_have_text("Найдено документов: 27")
            self.screenshot(page, "g063-04-registry-1366")
            page.get_by_role("link", name="Следующая").click()
            expect(page.get_by_role("navigation", name="Страницы документов")).to_contain_text("26–27 из 27")
            page.get_by_role("link", name=target.title, exact=True).click()
            page.get_by_role("link", name="К документам", exact=True).click()
            expect(page.get_by_role("navigation", name="Страницы документов")).to_contain_text("26–27 из 27")
            old = page.locator("#document-registry").element_handle()
            page.locator("#id_q").fill(target.title)
            page.locator("#id_direction").select_option(str(direction.pk))
            with page.expect_response(lambda response: response.request.headers.get("hx-request") == "true") as swap:
                page.get_by_role("button", name="Применить", exact=True).click()
            self.assertEqual(swap.value.status, 200)
            page.wait_for_function("(old) => !old.isConnected", arg=old)
            expect(page.locator("#document-registry tbody tr")).to_have_count(1)
            self.screenshot(page, "g063-05-filtered-1366")
            page.get_by_role("link", name=target.title, exact=True).click()
            page.get_by_role("link", name="К документам", exact=True).click()
            expect(page.locator("#id_q")).to_have_value(target.title)
            expect(page.locator("#id_direction")).to_have_value(str(direction.pk))
            page.get_by_role("link", name="Каталоги", exact=True).click()
            for part in parts:
                page.get_by_role("link", name=part, exact=True).click()
            self.screenshot(page, "g063-06-archive-1366")
            # Original pages are independently paginated; choose a real listed original.
            first = page.locator('[aria-labelledby="archive-originals"] .list-group-item').first
            href = first.get_attribute("href")
            first.click()
            expect(page).to_have_url(self.live_server_url + href)
            page.get_by_role("link", name="К каталогу", exact=True).click()
            expect(page.get_by_role("navigation", name="Путь в архиве")).to_contain_text(parts[-1])
            page.get_by_role("link", name="К родительскому каталогу").click()
            expect(page.get_by_role("link", name=parts[-1], exact=True)).to_be_visible()
            page.get_by_role("link", name="Реестр", exact=True).click()
            page.locator("#id_q").fill("Нет такого оригинала")
            page.get_by_role("button", name="Применить", exact=True).click()
            expect(page.get_by_text("В этой выборке нет документов.", exact=True)).to_be_visible()
        self.assertEqual(len([p for p in archive.rglob("*") if p.is_file()]), 27)
        self.assertFalse(list(staging.iterdir()))

    def test_documents_lifecycle(self):
        from playwright.sync_api import expect

        actor, _reader, password, direction, kind, archive, staging = self.document_fixture()
        original = self.seed_original(actor, direction, kind, staging, "Исходный акт", "act.txt", b"original")
        old_path = archive / original.relative_path
        with self.browser_page("documents-lifecycle") as page:
            self.login(page, actor, password)
            self.goto(page, "documents:detail", [original.pk])
            page.get_by_role("link", name="Изменить классификацию").click()
            page.locator("#id_title").fill("Уточнённый акт")
            page.get_by_role("button", name="Сохранить изменения").click()
            expect(page.get_by_role("heading", name="Уточнённый акт")).to_be_visible()
            expect(page.get_by_text("Классификация изменена", exact=True)).to_be_visible()
            self.assert_download(page, "Скачать оригинал", b"original")
            page.get_by_role("link", name="Заменить оригинал").click()
            self.upload_bytes(page, "#id_original", "act-new.txt", b"corrected")
            page.locator("#id_reason").fill("Уточнённый оригинал участка")
            page.get_by_role("button", name="Заменить", exact=True).click()
            expect(page.get_by_text("Взамен документа", exact=False)).to_be_visible()
            replacement_id = int(re.search(r"/documents/(\d+)/", page.url).group(1))
            self.assertNotEqual(replacement_id, original.pk)
            self.assert_download(page, "Скачать оригинал", b"corrected")
            self.goto(page, "documents:detail", [original.pk])
            expect(page.get_by_text("Оригинал заменён.", exact=False)).to_be_visible()
            self.screenshot(page, "g063-07-replaced-1366")
            page.get_by_role("link", name=re.compile(f"№ {replacement_id} —")).click()
            page.get_by_role("link", name="Удалить", exact=True).click()
            page.locator("#id_reason").fill("Ошибочное размещение")
            page.get_by_role("button", name="Удалить", exact=True).click()
            expect(page.get_by_text("Документ удалён. Оригинал сохранён", exact=False)).to_be_visible()
            self.screenshot(page, "g063-08-deleted-1366")
            self.assert_download(page, "Скачать удалённый оригинал", b"corrected")
            page.get_by_role("link", name="Восстановить", exact=True).click()
            page.locator("#id_reason").fill("Возвращён для использования")
            page.get_by_role("button", name="Восстановить", exact=True).click()
            expect(page.get_by_text("Документ восстановлен", exact=True)).to_be_visible()
            self.assert_download(page, "Скачать оригинал", b"corrected")
        original.refresh_from_db()
        replacement = Document.objects.get(pk=replacement_id)
        self.assertEqual(original.replaced_by_id, replacement.pk)
        self.assertFalse(old_path.exists())
        self.assertEqual((archive / original.relative_path).read_bytes(), b"original")
        self.assertEqual((archive / replacement.relative_path).read_bytes(), b"corrected")
        self.assertFalse(replacement.is_deleted)
        self.assertEqual(set(replacement.events.values_list("kind", flat=True)),
                         {DocumentEvent.Kind.REGISTERED, DocumentEvent.Kind.DELETED, DocumentEvent.Kind.RESTORED})
        self.assertFalse(list(staging.iterdir()))

    def test_documents_batch_and_tasks(self):
        from playwright.sync_api import expect

        actor, reader, password, direction, kind, archive, staging = self.document_fixture()
        task = register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS,
                                            title="Сверка комплекта оригиналов"))
        batch_url = self.live_server_url + reverse("task_document_register_batch", args=[task.pk])
        denied_url = self.live_server_url + reverse("documents:register")
        with self.browser_page("documents-batch", expected_http=((409, "POST", batch_url), (403, "GET", denied_url))) as page:
            self.login(page, actor, password)
            self.goto(page, "tasks:detail", [task.pk])
            page.get_by_role("link", name="Добавить несколько", exact=True).click()
            self.fill_document(page, direction, kind, "Комплект сверки")
            self.upload_bytes(page, "#id_form-0-original", "first.txt", b"same")
            self.upload_bytes(page, "#id_form-1-original", "second.txt", b"same")
            self.screenshot(page, "g063-09-batch-1366")
            page.get_by_role("button", name="Зарегистрировать выбранные оригиналы").click()
            expect(page.get_by_text("Совпадает содержимое.", exact=False)).to_be_visible()
            first = page.locator("fieldset").filter(has=page.locator("#id_form-0-original"))
            first_link = first.get_by_role("link", name=re.compile("документ №")).first
            expect(first_link).to_be_visible()
            first_href = first_link.get_attribute("href")
            self.screenshot(page, "g063-10-batch-partial-1366")
            self.upload_bytes(page, "#id_form-1-original", "second.txt", b"same")
            page.get_by_role("button", name="Зарегистрировать выбранные оригиналы").click()
            registered = page.get_by_role("link", name=re.compile("^документ №"))
            expect(registered).to_have_count(2)
            hrefs = registered.evaluate_all("(els) => els.map(el => el.getAttribute('href'))")
            self.assertIn(first_href, hrefs)
            self.upload_bytes(page, "#id_form-1-original", "second.txt", b"same")
            page.get_by_role("button", name="Зарегистрировать выбранные оригиналы").click()
            expect(registered).to_have_count(2)
            self.assertEqual(registered.evaluate_all("(els) => els.map(el => el.getAttribute('href'))"), hrefs)
            self.screenshot(page, "g063-11-batch-result-1366")
            page.get_by_role("link", name="К задаче", exact=True).click()
            expect(page.locator('[aria-labelledby="task-documents"] a').filter(has_text="Комплект сверки")).to_have_count(2)
            page.locator('[aria-labelledby="task-documents"] a').filter(has_text="Комплект сверки").first.click()
            expect(page.get_by_role("link", name=re.compile(f"З-{task.pk} —"))).to_be_visible()
            self.screenshot(page, "g063-12-task-link-1366")
            page.get_by_role("link", name="Создать задачу", exact=True).click()
            expect(page.get_by_text("Основание:", exact=False)).to_be_visible()
            page.locator("#id_title").fill("Работа из архивного оригинала")
            page.locator("#id_description").fill("Проверить документальное основание.")
            page.get_by_role("button", name="Зарегистрировать и взять в работу").click()
            expect(page.get_by_role("heading", name="Работа из архивного оригинала")).to_be_visible()
            self.login(page, reader, password)
            page.goto(self.live_server_url + hrefs[0])
            expect(page.get_by_role("link", name="Создать задачу")).to_have_count(0)
            expect(page.get_by_role("link", name="Изменить классификацию")).to_have_count(0)
            expect(page.get_by_role("link", name="Удалить", exact=True)).to_have_count(0)
            self.assert_download(page, "Скачать оригинал", b"same")
            self.assertEqual(page.goto(denied_url).status, 403)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(Document.objects.filter(task_links__task=task).count(), 2)
        for doc in Document.objects.all():
            self.assertEqual((archive / doc.relative_path).read_bytes(), b"same")
        self.assertFalse(list(staging.iterdir()))

    def test_management_summary(self):
        from playwright.sync_api import expect

        manager, actor, password, direction = self.tasks_users(management=True)
        actor.username = "analyst_" + "longname" * 12
        actor.save(update_fields=["username"])
        additional = Direction.objects.create(code="timesheet", name="Табель")
        url = self.live_server_url + reverse("tasks:summary")
        today = timezone.localdate()
        previous = today - timedelta(days=2)
        period = f"?date_from={today.isoformat()}&date_to={today.isoformat()}"
        with self.browser_page("management-empty") as page:
            self.login(page, manager, password)
            self.goto(page, "tasks:summary")
            expect(page.locator("#current-title + div strong")).to_have_count(8)
            self.assertEqual(page.locator("#current-title + div strong").all_inner_texts(), ["0"] * 8)
            expect(page.get_by_text("Нет открытых задач.", exact=True)).to_have_count(2)
            self.screenshot(page, "g064-01-summary-empty-1366")

        now = timezone.now()
        register_task(**registration(actor, direction, title="Свободная задача"))
        register_task(**registration(
            actor, direction, status=TaskStatus.IN_PROGRESS, title="Смешанная критическая",
            additional_direction=additional, priority=TaskPriority.CRITICAL,
            due_at=now - timedelta(hours=1),
        ))
        with patch.object(Task._meta.get_field("created_at"), "get_default",
                          return_value=now - timedelta(days=1)):
            register_task(**registration(
                actor, direction, status=TaskStatus.WAITING, title="Истёкшее ожидание",
                wait_reason="Ответ участка", wait_until=now - timedelta(minutes=5),
                due_at=now - timedelta(hours=2), priority=TaskPriority.CRITICAL,
            ))
        register_task(**registration(
            manager, direction, status=TaskStatus.IN_PROGRESS, title="Работа руководителя",
        ))
        completed = register_task(**registration(
            actor, direction, status=TaskStatus.COMPLETED, title="Повторное завершение", result="Готово",
        ))
        apply_command(task_id=completed.pk, actor=manager, kind=TaskEvent.Kind.REOPENED,
                      version=completed.version, command_key=uuid4(), text="Уточнить")
        completed.refresh_from_db()
        apply_command(task_id=completed.pk, actor=actor, kind=TaskEvent.Kind.COMPLETED,
                      version=completed.version, command_key=uuid4(), text="Уточнено")
        cancelled = register_task(**registration(actor, direction, title="Отменённая"))
        apply_command(task_id=cancelled.pk, actor=manager, kind=TaskEvent.Kind.CANCELLED,
                      version=cancelled.version, command_key=uuid4(), text="Не требуется")
        deleted = register_task(**registration(actor, direction, title="Удалённая",
                                               status=TaskStatus.IN_PROGRESS, priority=TaskPriority.CRITICAL))
        apply_command(task_id=deleted.pk, actor=actor, kind=TaskEvent.Kind.DELETED,
                      version=deleted.version, command_key=uuid4(), text="Дубликат")
        with patch.object(Task._meta.get_field("created_at"), "get_default",
                          return_value=now - timedelta(days=2)):
            register_task(**registration(actor, direction, title="Ранее завершённая",
                                        status=TaskStatus.COMPLETED, result="Готово ранее"))
        # Counts derived from the fixtures, not from management_summary or registry_tasks.
        expected = {
            "Открытые": 4, "Новые": 1, "В работе": 2, "В ожидании": 1,
            "Просроченные": 2, "Истекло ожидание": 1, "Критические": 2, "Без ответственного": 1,
        }
        with self.browser_page("management", expected_http=((403, "GET", url),)) as page:
            self.login(page, manager, password)
            page.goto(url + period)
            for width, height in ((1920, 1080), (1440, 900), (1366, 768), (1024, 768), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                self.no_overflow(page)
                self.screenshot(page, f"g064-02-summary-{width}x{height}")
            page.set_viewport_size({"width": 1366, "height": 768})
            for section, counts in (
                ("current-title", expected),
                ("assignees-title", {actor.username: 2, manager.username: 1, "Без ответственного": 1}),
                ("directions-title", {direction.name: 4, additional.name: 1}),
                ("movement-title", {"Поступило": 5, "Завершалось": 1}),
            ):
                for label, count in counts.items():
                    region = page.locator(f'[aria-labelledby="{section}"]')
                    link = region.get_by_role("link", name=re.compile(r"^" + re.escape(label) + r"(?:\s|$)"))
                    # Metric cards contain both label and count; list rows have a separate count.
                    item = link if section == "current-title" else link.locator("xpath=..")
                    expect(item.locator("strong")).to_have_text(str(count))
                    link.click()
                    expect(page.locator("#task-registry").get_by_role("status")).to_have_text(f"Найдено задач: {count}")
                    page.goto(url + period)
            expect(page.get_by_text("Смешанная задача входит в оба направления", exact=False)).to_be_visible()
            page.locator("#id_date_from").fill(previous.isoformat())
            page.locator("#id_date_to").fill(previous.isoformat())
            page.get_by_role("button", name="Применить", exact=True).click()
            expect(page.locator('[aria-labelledby="movement-title"] strong')).to_have_text(["1", "1"])
            expect(page.locator('[aria-labelledby="current-title"] strong')).to_have_text(
                [str(value) for value in expected.values()]
            )
            self.screenshot(page, "g064-03-summary-period-1366")
            self.login(page, actor, password)
            expect(page.get_by_role("link", name="Сводка", exact=True)).to_have_count(0)
            self.assertEqual(page.goto(url).status, 403)
            expect(page.get_by_role("heading", name="Нет доступа")).to_be_visible()
            self.screenshot(page, "g064-04-forbidden-1366")

    def test_notifications_read_and_visibility(self):
        from playwright.sync_api import expect

        actor, other, password, direction = self.tasks_users()
        reader = worker("reader")
        reader.set_password(password)
        reader.save(update_fields=["password"])
        title = "Проверка " + "ДлинноеНаименованиеБезПробелов" * 6
        task = register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS, title=title))
        foreign = register_task(**registration(other, direction, status=TaskStatus.IN_PROGRESS,
                                               title="Чужое уведомление"))
        for i in range(27):
            apply_command(task_id=task.pk, actor=other, kind=TaskEvent.Kind.COMMENT,
                          version=task.version, command_key=uuid4(), text=f"Комментарий {i}")
        apply_command(task_id=foreign.pk, actor=actor, kind=TaskEvent.Kind.COMMENT,
                      version=foreign.version, command_key=uuid4(), text="Чужой факт")
        notice = Notification.objects.filter(recipient=actor).first()
        foreign_notice = Notification.objects.get(recipient=other)
        self.assertEqual(Notification.objects.filter(recipient=actor).count(), 27)
        read_url = self.live_server_url + reverse("tasks:notification_read", args=[notice.pk])
        foreign_url = self.live_server_url + reverse("tasks:notification_read", args=[foreign_notice.pk])
        with self.browser_page("notifications", expected_http=((404, "POST", foreign_url),)) as page:
            self.login(page, actor, password)
            page.get_by_role("link", name="Уведомления 27 непрочитанных").click()
            expect(page.get_by_text("Всего уведомлений: 27", exact=True)).to_be_visible()
            expect(page.get_by_role("link", name=re.compile("Чужое уведомление"))).to_have_count(0)
            expect(page.get_by_role("navigation", name="Страницы уведомлений")).to_contain_text("1–25 из 27")
            page.get_by_role("link", name="Следующая").click()
            expect(page.get_by_role("navigation", name="Страницы уведомлений")).to_contain_text("26–27 из 27")
            page.get_by_role("link", name="Предыдущая").click()
            row = page.locator("li.list-group-item").filter(
                has=page.get_by_role("button", name=f"Отметить прочитанным уведомление {notice.pk}")
            )
            row.get_by_role("link", name=re.compile(f"З-{task.pk} ·")).click()
            self.assert_task_state(page, "В работе")
            page.get_by_role("link", name="Уведомления 27 непрочитанных").click()
            form = page.locator(f'form[action="{reverse("tasks:notification_read", args=[notice.pk])}"]')
            token = form.locator('[name="csrfmiddlewaretoken"]').input_value()
            form.get_by_role("button").click()
            expect(page.get_by_role("link", name="Уведомления 26 непрочитанных")).to_be_visible()
            first = page.locator(".list-group-item").first
            read_time = first.locator("time").last.get_attribute("datetime")
            expect(first.get_by_text("Прочитано", exact=False)).to_be_visible()
            for url, status in ((read_url, 200), (foreign_url, 404)):
                response_status = page.evaluate("""async ([url, token]) => {
                    const response = await fetch(url, {method: 'POST',
                        headers: {'X-CSRFToken': token}, credentials: 'same-origin'});
                    return response.status;
                }""", [url, token])
                self.assertEqual(response_status, status)
            self.goto(page, "tasks:notifications")
            self.assertEqual(first.locator("time").last.get_attribute("datetime"), read_time)
            for width, height in ((1366, 768), (1024, 768), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                self.no_overflow(page)
                self.screenshot(page, f"g064-05-notifications-{width}x{height}")
            page.set_viewport_size({"width": 1366, "height": 768})
            page.get_by_role("button", name="Отметить все прочитанными").click()
            expect(page.get_by_role("link", name="Уведомления 0 непрочитанных")).to_be_visible()
            expect(page.get_by_role("button", name=re.compile("Отметить прочитанным уведомление"))).to_have_count(0)
            self.login(page, reader, password)
            self.goto(page, "tasks:notifications")
            expect(page.get_by_text("Уведомлений пока нет.", exact=True)).to_be_visible()
            self.screenshot(page, "g064-06-notifications-empty-1366")
        notice.refresh_from_db()
        self.assertEqual(notice.read_at, parse_datetime(read_time))
        self.assertEqual(Notification.objects.filter(recipient=actor, read_at__isnull=True).count(), 0)
        foreign_notice.refresh_from_db()
        self.assertIsNone(foreign_notice.read_at)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)

    @override_settings(DEBUG=False)
    def test_accounts_authentication_and_errors(self):
        from playwright.sync_api import expect

        actor, _other, password, _direction = self.tasks_users(documents=True)
        group = Group.objects.create(name="Аналитики")
        actor.groups.add(group)
        new_password = uuid4().hex
        profile_url = self.live_server_url + reverse("profile")
        login_url = self.live_server_url + reverse("login")
        missing_url = self.live_server_url + "/missing-g064/"
        synthetic_url = self.live_server_url + "/g064-error-preview/"
        # Render the actual Django default error handler without a failing application request.
        error = server_error(RequestFactory().get("/"))
        self.assertEqual(error.status_code, 500)
        error_html = error.content
        self.assertNotIn(b"platform-navigation", error_html)
        with self.browser_page("accounts", expected_http=(
            (404, "GET", missing_url), (500, "GET", synthetic_url),
        )) as page:
            page.goto(profile_url)
            expect(page).to_have_url(re.compile(r"/login/\?next="))
            self.screenshot(page, "g064-07-login-1366")
            page.locator('[name="username"]').fill(actor.username)
            page.locator('[name="password"]').fill("incorrect-password")
            page.get_by_role("button", name="Войти").click()
            expect(page.get_by_role("alert")).to_have_text("Проверьте логин и пароль.")
            self.screenshot(page, "g064-08-login-error-1366")
            page.locator('[name="password"]').fill(password)
            page.get_by_role("button", name="Войти").click()
            expect(page).to_have_url(profile_url)
            expect(page.get_by_role("heading", name="Профиль")).to_be_visible()
            expect(page.get_by_text(actor.get_full_name(), exact=True)).to_be_visible()
            expect(page.get_by_text("Аналитики", exact=True)).to_be_visible()
            expect(page.locator('[aria-labelledby="apps-title"]').get_by_role("link")).to_have_count(2)
            self.screenshot(page, "g064-09-profile-1366")
            page.get_by_role("link", name="Сменить пароль", exact=True).click()
            for width, height in ((1366, 768), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                self.no_overflow(page)
                self.screenshot(page, f"g064-10-password-{width}x{height}")
            page.set_viewport_size({"width": 1366, "height": 768})
            page.locator("#id_old_password").fill("incorrect-password")
            page.locator("#id_new_password1").fill(new_password)
            page.locator("#id_new_password2").fill(new_password)
            page.get_by_role("button", name="Сохранить новый пароль").click()
            expect(page.get_by_role("alert")).to_be_visible()
            self.screenshot(page, "g064-11-password-error-1366")
            page.locator("#id_old_password").fill(password)
            page.locator("#id_new_password1").fill(new_password)
            page.locator("#id_new_password2").fill(new_password)
            page.get_by_role("button", name="Сохранить новый пароль").click()
            expect(page.get_by_role("heading", name="Пароль изменён")).to_be_visible()
            self.screenshot(page, "g064-12-password-done-1366")
            page.get_by_role("link", name="К профилю", exact=True).click()
            expect(page).to_have_url(profile_url)
            menu = page.get_by_role("button", name=re.compile("Меню пользователя"))
            menu.click()
            page.get_by_role("button", name="Выйти", exact=True).click()
            expect(page.get_by_role("heading", name="Вход в систему")).to_be_visible()
            page.goto(profile_url)
            expect(page).to_have_url(re.compile(r"/login/\?next="))
            page.goto(login_url + "?next=https%3A%2F%2Fexample.invalid%2F")
            page.locator('[name="username"]').fill(actor.username)
            page.locator('[name="password"]').fill(password)
            page.get_by_role("button", name="Войти").click()
            expect(page.get_by_role("alert")).to_be_visible()
            page.locator('[name="password"]').fill(new_password)
            page.get_by_role("button", name="Войти").click()
            expect(page.get_by_role("heading", name="Рабочий центр")).to_be_visible()
            menu = page.get_by_role("button", name=re.compile("Меню пользователя"))
            menu.click()
            page.get_by_role("link", name="Профиль").click()
            expect(page).to_have_url(profile_url)
            self.assertEqual(page.goto(missing_url).status, 404)
            expect(page.get_by_role("heading", name="Страница не найдена")).to_be_visible()
            self.screenshot(page, "g064-13-not-found-1366")
            page.route(synthetic_url, lambda route: route.fulfill(
                status=500, content_type="text/html; charset=utf-8", body=error_html,
            ))
            self.assertEqual(page.goto(synthetic_url).status, 500)
            expect(page.get_by_role("heading", name="Не удалось открыть страницу")).to_be_visible()
            expect(page.locator("#platform-navigation")).to_have_count(0)
            self.screenshot(page, "g064-14-server-error-preview-1366")
            page.get_by_role("link", name="К рабочему центру").click()
            expect(page.get_by_role("heading", name="Рабочий центр")).to_be_visible()
        actor.refresh_from_db()
        self.assertTrue(actor.check_password(new_password))
        self.assertFalse(actor.check_password(password))

    def test_f13_mixed_work_and_original_reuse(self):
        from playwright.sync_api import expect

        actor, other, password, direction, kind, archive, staging = self.document_fixture()
        department = Department.objects.create(code="timesheet", name="Отдел табеля")
        other.department = department
        other.save(update_fields=["department"])
        additional = Direction.objects.create(code="timesheet", name="Табель")
        manager = worker("manager")
        manager.set_password(password)
        manager.save(update_fields=["password"])
        manager.user_permissions.add(Permission.objects.get(
            content_type__app_label="tasks", codename="change_task",
        ))
        original = self.seed_original(actor, direction, kind, staging, "СЗ по ПЛ и табелю",
                                      "basis.txt", b"Original source and result")
        title = "Единая работа по ПЛ и табелю"
        due = timezone.localtime(timezone.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        control = timezone.localtime(timezone.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        with self.browser_page("f13-mixed") as page:
            self.login(page, actor, password)
            page.get_by_role("link", name="Зарегистрировать").click()
            page.locator("#id_title").fill(title)
            page.locator("#id_description").fill("Исправить ПЛ и табель по единому основанию.")
            page.locator("#id_direction").select_option(str(direction.pk))
            page.locator("#id_additional_direction").select_option(str(additional.pk))
            page.locator("#id_due_at").fill(due)
            page.get_by_role("button", name="Оставить без ответственного").click()
            task_id = int(re.search(r"/tasks/(\d+)/", page.url).group(1))
            self.assert_task_state(page, "Новая")
            take = page.get_by_role("button", name="Принять в работу")
            take.focus()
            page.keyboard.press("Shift+Tab")
            page.keyboard.press("Tab")
            expect(take).to_be_focused()
            focus = take.evaluate("""el => {
                const css = getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return {style: css.outlineStyle, width: css.outlineWidth, color: css.outlineColor,
                    background: getComputedStyle(document.body).backgroundColor,
                    visible: document.elementFromPoint(rect.left + rect.width / 2,
                        rect.top + rect.height / 2) === el};
            }""")
            self.assertNotEqual(focus["style"], "none")
            self.assertTrue(focus["visible"])
            (self.output / "f13-keyboard-focus.json").write_text(
                json.dumps(focus, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            page.keyboard.press("Enter")
            self.assert_task_state(page, "В работе")
            page.get_by_role("link", name="Прикрепить из архива").click()
            self.screenshot(page, "f13-02-original-picker")
            page.locator(f'input[name="document_id"][value="{original.pk}"]').check()
            page.locator('select[name="role"]').select_option("basis")
            page.get_by_role("button", name="Прикрепить", exact=True).click()
            form = self.open_command(page, task_id, "primary_completed")
            form.locator("select").select_option(str(department.pk))
            form.locator("textarea").fill("ПЛ исправлены, требуется исправить табель")
            form.get_by_role("button", name="Зафиксировать результат первой части").click()
            expect(page.get_by_role("heading", name="Последняя запись по основному направлению")).to_be_visible()
            self.assert_task_state(page, "В работе")
            expect(page.locator("aside").filter(
                has=page.get_by_role("heading", name="Сведения о работе")
            )).to_contain_text(actor.get_full_name())
            self.screenshot(page, "f13-01-mixed-handoff")
            self.login(page, other, password)
            self.goto(page, "tasks:index")
            page.get_by_role("link", name=title, exact=True).click()
            form = self.open_command(page, task_id, "claimed")
            form.locator("textarea").fill("Принимаю исправление табеля")
            form.get_by_role("button", name="Принять ответственность").click()
            expect(page.locator("aside").filter(
                has=page.get_by_role("heading", name="Сведения о работе")
            )).to_contain_text(other.get_full_name())
            expect(page.get_by_text("ПЛ исправлены, требуется исправить табель", exact=True).first).to_be_visible()
            form = self.open_command(page, task_id, "waiting")
            form.locator('input[name="text"]').fill("Ожидаем табель")
            form.locator('input[name="wait_until"]').fill(control)
            form.get_by_role("button", name="Назначить следующий контроль").click()
            self.assert_task_state(page, "Ожидание")
            self.login(page, manager, password)
            page.get_by_role("link", name="Сводка", exact=True).click()
            page.locator('[aria-labelledby="current-title"]').get_by_role(
                "link", name=re.compile("^Просроченные")
            ).click()
            expect(page.locator("#task-registry").get_by_role("status")).to_have_text("Найдено задач: 1")
            page.get_by_role("link", name=title, exact=True).click()
            form = self.open_command(page, task_id, "comment")
            form.locator("textarea").fill("Проверить итоговую сверку")
            form.get_by_role("button", name="Добавить", exact=True).click()
            self.login(page, other, password)
            page.get_by_role("link", name="Уведомления 1 непрочитанных").click()
            page.get_by_role("link", name=re.compile(f"З-{task_id} ·")).click()
            self.assert_task_state(page, "Ожидание")
            self.open_command(page, task_id, "resumed").get_by_role(
                "button", name="Продолжить работу"
            ).click()
            self.assert_task_state(page, "В работе")
            page.get_by_role("link", name="Прикрепить из архива").click()
            page.locator(f'input[name="document_id"][value="{original.pk}"]').check()
            page.locator('select[name="role"]').select_option("result")
            page.get_by_role("button", name="Прикрепить", exact=True).click()
            form = self.open_command(page, task_id, "completed")
            form.get_by_text("Выбрать из прикреплённых результатов", exact=False).click()
            form.locator(f'button[name="result_pick"][value="{original.pk}"]').click()
            form = self.open_command(page, task_id, "completed")
            form.locator("textarea").fill("ПЛ и табель исправлены")
            form.get_by_role("button", name="Завершить", exact=True).click()
            self.assert_task_state(page, "Завершена")
            self.screenshot(page, "f13-03-completed")
            page.get_by_role("link", name="Уведомления 1 непрочитанных").click()
            page.get_by_role("button", name="Отметить все прочитанными").click()
            expect(page.get_by_role("link", name="Уведомления 0 непрочитанных")).to_be_visible()
            page.get_by_role("link", name=re.compile(f"З-{task_id} ·")).click()
            self.assert_task_state(page, "Завершена")
        task = Task.objects.get(pk=task_id)
        self.assertEqual(Task.objects.count(), 1)
        self.assertEqual(task.assignee_id, other.pk)
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(timezone.localtime(task.due_at).strftime("%Y-%m-%dT%H:%M"), due)
        self.assertEqual(task.additional_direction_id, additional.pk)
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.PRIMARY_COMPLETED).count(), 1)
        self.assertEqual(task.events.get(kind=TaskEvent.Kind.COMPLETED).details["result_document_ids"], [original.pk])
        self.assertEqual(set(task.document_links.values_list("role", flat=True)), {"basis", "result"})
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual([p for p in archive.rglob("*") if p.is_file()], [archive / original.relative_path])
        self.assertEqual((archive / original.relative_path).read_bytes(), b"Original source and result")
        self.assertFalse(list(staging.iterdir()))
        self.assertFalse(Notification.objects.filter(recipient=other, read_at__isnull=True).exists())

    def test_fe02_workflow_evidence(self):
        """Isolated evidence: desktop geometry and batch sizes 1, 5 and 20."""
        from playwright.sync_api import expect

        actor, _other, password, direction, kind, archive, staging = self.document_fixture()
        task = register_task(**registration(
            actor, direction, status=TaskStatus.IN_PROGRESS,
            title="Сверка путевых листов участка Северный",
            description="Проверить оригиналы путевых листов и устранить расхождения по рейсам.",
            due_at=timezone.now()+timedelta(days=1),
        ))
        original = self.seed_original(actor, direction, kind, staging, "Акт сверки рейсов", "act.txt", b"act")
        change_task_document(
            task_id=task.pk, actor=actor, kind=TaskEvent.Kind.DOCUMENT_ATTACHED, version=task.version,
            command_key=uuid4(), document_id=original.pk, role=DocumentRole.BASIS,
        )
        sizes = ((1024, 768), (1366, 768), (1440, 900), (1920, 1080))
        with self.browser_page("fe02-workflow") as page:
            self.login(page, actor, password)
            for route, args, label in (
                ("tasks:detail", [task.pk], "task"),
                ("documents:detail", [original.pk], "original"),
                ("documents:register", None, "register"),
                ("documents:register_batch", None, "batch"),
            ):
                self.goto(page, route, args)
                for width, height in sizes:
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("window.scrollTo(0,0)")
                    self.no_overflow(page)
                    page.screenshot(path=self.output / f"fe02-{label}-{width}x{height}.png",
                                    full_page=False, animations="disabled")
                    report = page.evaluate("""() => {
                        const box = e => {
                            if (!e) return null;
                            const r = e.getBoundingClientRect();
                            return {x:r.x,y:r.y,width:r.width,height:r.height,bottom:r.bottom};
                        };
                        return {viewport:[innerWidth,innerHeight],height:document.documentElement.scrollHeight,
                            header:box(document.querySelector('main header')),
                            main:box(document.querySelector('main')),
                            description:box([...document.querySelectorAll('main h2')]
                                .find(e=>e.textContent.includes('Содержание и основание'))),
                            completion:box(document.querySelector('#completion')),
                            batchRows:[...document.querySelectorAll('fieldset')]
                                .filter(e=>e.querySelector('input[type=file]')).map(box),
                            submit:box(document.querySelector('button[type=submit].btn-primary')),
                            closedDetails:document.querySelectorAll('main details:not([open])').length};
                    }""")
                    (self.output / f"fe02-{label}-{width}x{height}.json").write_text(
                        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8",
                    )
            page.set_viewport_size({"width": 1366, "height": 768})
            self.goto(page, "tasks:detail", [task.pk])
            self.open_command(page, task.pk, "completed")
            page.locator("#completion").scroll_into_view_if_needed()
            self.screenshot(page, "fe02-command-completion")
            for count in (1, 5, 20):
                self.goto(page, "documents:register_batch")
                self.fill_document(page, direction, kind, f"Проверка комплекта {count}")
                expect(page.locator('input[type="file"]')).to_have_count(20)
                for index in range(count):
                    self.upload_bytes(
                        page, f"#id_form-{index}-original", f"batch-{count}-{index}.txt",
                        f"fe02 synthetic original {count}/{index}".encode(),
                    )
                self.screenshot(page, f"fe02-batch-{count}-before")
                page.get_by_role("button", name="Зарегистрировать выбранные оригиналы").click()
                expect(page.get_by_role("link", name=re.compile("^документ №"))).to_have_count(count)
                self.screenshot(page, f"fe02-batch-{count}-result")
                self.no_overflow(page)
        self.assertEqual(Document.objects.count(), 27)
        self.assertFalse(list(staging.iterdir()))
        self.assertEqual(len([p for p in archive.rglob("*") if p.is_file()]), 27)
