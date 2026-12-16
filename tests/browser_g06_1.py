"""G06.1: real Django HTTP, PostgreSQL and Chromium; explicit opt-in only."""
import os
import re
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Permission
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction
from tasks.models import Task, TaskEvent, TaskStatus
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
    def browser_page(self, scenario):
        """Only browser operations in this context; fixtures are prepared before entry."""
        from playwright.sync_api import sync_playwright

        errors = []
        external = []
        failures = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            print(f"G06.1 Chromium {browser.version}; {os.getenv('GITHUB_SHA', 'local')}", flush=True)
            page = browser.new_page(viewport={"width": 1366, "height": 768}, locale="ru-RU")
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: external.append(request.url)
                    if not request.url.startswith(self.live_server_url + "/") else None)
            page.on("response", lambda response: failures.append(
                f"{response.status} {response.url}") if response.status >= 400 else None)
            try:
                yield page
                self.assertFalse(errors, errors)
                self.assertFalse(external, external)
                self.assertFalse(failures, failures)
            except Exception:
                self.screenshot(page, f"99-failure-{scenario}")
                raise
            finally:
                (self.output / f"observations-{scenario}.txt").write_text(
                    f"SHA: {os.getenv('GITHUB_SHA', 'local')}\nChromium: {browser.version}\n"
                    f"Page errors: {errors}\nExternal requests: {external}\nHTTP errors: {failures}\n",
                    encoding="utf-8",
                )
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
            expect(page.get_by_role("link", name="Уведомления, непрочитанных 1")).to_be_visible()

            for width, height in ((1920, 1080), (1366, 768), (768, 1024), (390, 844), (320, 844)):
                with self.subTest(viewport=f"{width}x{height}"):
                    page.set_viewport_size({"width": width, "height": height})
                    self.screenshot(page, f"02-workspace-{width}x{height}")
                    self.no_overflow(page)
                    if width >= 1200:
                        expect(page.locator(".vq-task-table")).to_be_visible()
                    else:
                        expect(page.locator(".vq-task-table")).to_be_hidden()
                    identity = page.locator(".vq-workspace-identity span")
                    expect(identity).to_have_text(actor.get_full_name())
                    expect(identity).to_have_attribute("title", actor.get_full_name())
                    if width >= 768:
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
            page.set_viewport_size({"width": 768, "height": 1024})
            expect(page.locator("#task-registry .vq-task-table")).to_be_hidden()
            expect(page.locator("#task-registry .vq-record-link:visible")).to_have_count(1)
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

            page.set_viewport_size({"width": 390, "height": 844})
            nav = page.locator("#platform-navigation")
            opener = page.get_by_role("button", name="Открыть навигацию")
            opener.click()
            expect(nav).to_have_class(re.compile(r"\bshow\b"))
            page.wait_for_function("document.querySelector('#main').inert")
            self.screenshot(page, "03-mobile-offcanvas")
            expect(nav).to_have_attribute("aria-modal", "true")
            background = page.locator(".vq-skip, .vq-header, #main")
            self.assertTrue(background.evaluate_all("(els) => els.every(el => el.inert)"))
            # Record actual document focus events and distinguish browser chrome from document escape.
            page.evaluate("""() => {
                window.g06Focus = [];
                document.addEventListener('focusin', event => {
                    window.g06Focus.push({
                        target: event.target.id || event.target.className || event.target.tagName,
                        inside: document.querySelector('#platform-navigation').contains(event.target)
                    });
                }, true);
            }""")

            def focus_step(key, step):
                page.keyboard.press(key)
                observed = nav.evaluate("""el => ({
                    active: document.activeElement.id || document.activeElement.tagName,
                    inside: el.contains(document.activeElement),
                    documentFocus: document.hasFocus(),
                    modal: el.getAttribute('aria-modal'),
                    transition: el.className,
                    events: window.g06Focus.splice(0)
                })""")
                print(f"focus {key} {step}: {observed}", flush=True)
                self.assertEqual(observed["modal"], "true")
                self.assertNotRegex(observed["transition"], r"\b(?:showing|hiding)\b")
                return observed

            # Reproduce the old isolation on the same real DOM, only for diagnostic comparison.
            # The FocusTrap must redirect the skip link, but cannot see browser chrome.
            page.locator(".vq-skip").evaluate("(el) => el.inert = false")
            nav.focus()
            baseline = [focus_step("Tab", i) for i in range(1, 7)]
            print(f"baseline outside document: {any(not x['documentFocus'] for x in baseline)}", flush=True)
            self.assertTrue(all(x["inside"] or (not x["documentFocus"] and x["active"] == "BODY")
                                for x in baseline), baseline)
            page.locator(".vq-skip").evaluate("(el) => el.inert = true")
            nav.focus()
            page.evaluate("window.g06Focus = []")

            for key in ("Tab", "Shift+Tab"):
                for step in range(1, 9):
                    observed = focus_step(key, step)
                    self.assertTrue(all(event["inside"] for event in observed["events"]), observed)
                    if not observed["inside"]:
                        # Only a real exit from the document is acceptable, never a focused background node.
                        self.assertFalse(observed["documentFocus"], observed)
                        self.assertEqual(observed["active"], "BODY", observed)
                        observed = focus_step(key, f"{step}-return")
                        self.assertTrue(observed["inside"] and observed["documentFocus"], observed)
                        self.assertTrue(all(event["inside"] for event in observed["events"]), observed)
            # Background focus attempts must fail even when focus is requested programmatically.
            nav.focus()
            for selector in (".vq-skip", ".vq-header button", "#main", "#main a"):
                page.locator(selector).first.evaluate("(el) => el.focus()")
                self.assertTrue(nav.evaluate("(el) => el.contains(document.activeElement)"), selector)
            self.assertTrue(background.evaluate_all("(els) => els.every(el => el.inert)"))
            page.keyboard.press("Escape")
            expect(nav).not_to_have_class(re.compile(r"\b(?:show|showing|hiding)\b"))
            expect(opener).to_be_focused()
            self.assertTrue(background.evaluate_all("(els) => els.every(el => !el.inert)"))
            page.locator("#main").evaluate("(el) => el.inert = true")
            opener.click()
            expect(nav).to_have_class(re.compile(r"\bshow\b"))
            page.wait_for_function("document.querySelector('.vq-header').inert")
            nav.get_by_role("button", name="Закрыть навигацию").click()
            expect(nav).not_to_have_class(re.compile(r"\b(?:show|showing|hiding)\b"))
            self.assertTrue(page.locator("#main").evaluate("(el) => el.inert"))
            self.assertFalse(page.locator(".vq-skip").evaluate("(el) => el.inert"))
            expect(opener).to_be_focused()
            page.locator("#main").evaluate("(el) => el.inert = false")
            opener.click()
            page.wait_for_function("document.querySelector('#main').inert")
            page.set_viewport_size({"width": 1366, "height": 768})
            page.wait_for_function("!document.querySelector('#main').inert")
            self.assertTrue(background.evaluate_all("(els) => els.every(el => !el.inert)"))
            expect(nav).not_to_have_class(re.compile(r"\b(?:show|showing|hiding)\b"))
            expect(page.locator(".offcanvas-backdrop")).to_have_count(0)

            self.login(page, manager, password)
            self.screenshot(page, "04-manager-1366")
            self.no_overflow(page)
            expect(page.locator(".vq-workspace-identity")).to_contain_text("Сергей Иванов")
            expect(page.get_by_role("link", name="Задача руководителя", exact=True)).to_be_visible()
            page.get_by_role("link", name="Сводка", exact=True).click()
            expect(page.locator("nav[aria-label='Основная навигация'] a[aria-current='page']")).to_have_text("Сводка")
            print("G06.1 browser scenarios: PASS", flush=True)
