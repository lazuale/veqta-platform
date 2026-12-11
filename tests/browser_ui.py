"""Проверяем Portal и Workwear через браузер на общей контрольной выборке."""

import json
from pathlib import Path
from time import perf_counter

from .browser_support import live_server, sign_in


def axe_report(page, script):
    if not page.evaluate("typeof axe !== 'undefined'"):
        page.add_script_tag(path=str(Path(script).resolve()))
    return page.evaluate("""async () => {
        const {violations, incomplete, passes} = await axe.run(document, {
            runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22a', 'wcag22aa']}
        });
        const describe = ({id, impact, nodes}) => ({
            id, impact, nodes: nodes.map(({target, failureSummary}) => ({target, failureSummary}))
        });
        return {
            version: axe.version,
            violations: violations.map(describe),
            incomplete: incomplete.map(describe),
            passed: passes.length
        };
    }""")


def bootstrap_transition(element, event_name, action):
    from playwright.sync_api import expect

    element.evaluate(
        """(element, name) => {
        delete element.dataset.veqtaTestTransition;
        element.addEventListener(name, () => { element.dataset.veqtaTestTransition = name; }, {once: true});
    }""",
        event_name,
    )
    action()
    expect(element).to_have_attribute("data-veqta-test-transition", event_name)


def check_focus(page, trigger, target, component):
    from playwright.sync_api import expect

    overlay = page.locator(target)
    target_type = f"bs.{component}"
    trigger.focus()
    bootstrap_transition(overlay, f"shown.{target_type}", lambda: trigger.press("Enter"))
    expect(overlay).to_be_visible()
    expect(page.locator(f".{component}-backdrop")).to_have_count(1)
    if component == "offcanvas":
        assert page.locator("#member-filter").evaluate(
            "element => element.closest('[inert]') !== null"
        ), "Фоновый фильтр состава остаётся доступным при открытой карточке сотрудника"
        assert page.locator("header").evaluate("element => element.inert"), "Шапка не изолирована от карточки сотрудника"
        assert page.locator("#platform-navigation").evaluate("element => element.inert"), "Навигация не изолирована от карточки сотрудника"
        assert page.locator("#main").evaluate("element => element.inert"), "Основное содержимое не изолировано от карточки сотрудника"
        assert page.locator("#employee-detail").evaluate("element => !element.inert && element.closest('[inert]') === null"), "Карточка сотрудника сама оказалась внутри inert"
    if component == "modal":
        assert page.locator("body").evaluate('body => body.classList.contains("modal-open")')
    controls = overlay.locator(
        ":is(a[href],button,input,select,textarea,[tabindex='0']):not(:disabled):not([tabindex='-1']):visible"
    )
    for origin, key, destination in (
        (controls.last, "Tab", controls.first),
        (controls.first, "Shift+Tab", controls.last),
    ):
        origin.focus()
        page.keyboard.press(key)
        expect(destination).to_be_focused()
    bootstrap_transition(overlay, f"hidden.{target_type}", lambda: page.keyboard.press("Escape"))
    expect(page.locator(f".{component}-backdrop")).to_have_count(0)
    if component == "offcanvas":
        assert page.locator("#member-filter").evaluate(
            "element => element.closest('[inert]') === null"
        ), "Фоновый фильтр не восстановлен после закрытия карточки сотрудника"
        assert not page.locator("header").evaluate("element => element.inert"), "Шапка осталась inert после закрытия карточки"
        assert not page.locator("#platform-navigation").evaluate("element => element.inert"), "Навигация осталась inert после закрытия карточки"
        assert not page.locator("#main").evaluate("element => element.inert"), "Основное содержимое осталось inert после закрытия карточки"
    expect(trigger).to_be_focused()


def check_touch_controls(browser, server, data, destination):
    from playwright.sync_api import expect

    measured = {}
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        has_touch=True,
        locale="ru-RU",
        reduced_motion="reduce",
        ignore_https_errors=True,
    )
    page = context.new_page()

    def check(name, selector, *, minimum=44, input_control=False):
        control = page.locator(selector).first
        expect(control).to_be_visible()
        height, font = control.evaluate(
            "el => [el.getBoundingClientRect().height, getComputedStyle(el).fontSize]"
        )
        assert height >= minimum, {name: height}
        if input_control:
            assert font == "16px", {name: font}
        measured[name] = {"height": height, "font_size": font}

    try:
        page.goto(server.url + "/login/")
        assert page.evaluate("matchMedia('(pointer: coarse)').matches")
        check("login_input", '[name="username"]', input_control=True)
        check("login_submit", "main button[type=submit]")
        sign_in(page, server.url, data["username"], data["password"])
        check("navigation_user_menu", "header .dropdown-toggle")
        navigation_toggle = page.get_by_role("button", name="Открыть навигацию")
        check("navigation_toggle", 'header [data-bs-target="#platform-navigation"]')
        navigation = page.locator("#platform-navigation")
        navigation_toggle.tap()
        expect(navigation).to_be_visible()
        page.screenshot(path=destination / "touch-navigation.png", animations="disabled")
        navigation.get_by_role("link", name="Спецодежда").tap()
        expect(page).to_have_url(server.url + "/workwear/")
        expect(navigation).to_be_hidden()
        page.goto(server.url + "/workwear/")
        check("registry_search", "#registry-q", input_control=True)
        check("registry_select", "#registry-status", input_control=True)
        check("registry_date", "#registry-date-from", input_control=True)
        check("registry_submit", "#workwear-registry button[type=submit]")
        page.goto(server.url + f"/workwear/requests/{data['request']}/")
        picker = page.get_by_role("button", name="Добавить сотрудников")
        picker.tap()
        expect(page.get_by_role("dialog")).to_be_visible()
        check("picker_search", "#directory-q", input_control=True)
        page.get_by_role("tab", name="По списку").tap()
        check("bulk_input", "#bulk-lines", input_control=True)
        assert page.locator("#employee-picker .modal-body").evaluate(
            "el => el.scrollWidth <= el.clientWidth + 1"
        )
        page.get_by_role("tab", name="Поиск").tap()
        page.locator("#directory-q").fill("RC-0300")
        page.get_by_role("button", name="Найти").tap()
        candidate = page.locator("#directory-results [data-candidate]")
        expect(candidate).to_be_enabled()
        candidate.tap()
        expect(page.locator("#picker-selection")).to_have_text("Выбрано: 1")
        page.screenshot(path=destination / "touch-picker.png", animations="disabled")
    finally:
        (destination / "touch.json").write_text(json.dumps(measured, ensure_ascii=False, indent=2))
        context.close()


def compare_openings(browser, server, data, reference, server_options):
    from playwright.sync_api import expect

    def capture(app, old=False):
        context = browser.new_context(
            viewport={"width": 1440, "height": 900}, ignore_https_errors=True
        )
        page = context.new_page()
        page.set_default_timeout(10000)
        data_requests, sql = [], []
        page.on(
            "response",
            lambda response: sql.append(int(response.headers.get("x-veqta-test-sql", 0))),
        )
        page.on(
            "request",
            lambda request: (
                data_requests.append(request.url) if "/workwear/api/" in request.url else None
            ),
        )
        sign_in(page, app.url, data["username"], data["password"])
        capture = {}
        for case, url, selector in (
            ("registry", "/workwear/", "tr.registry-row" if old else "#registry-results tbody tr"),
            (
                "request",
                f"/workwear/?request={data['request']}"
                if old
                else f"/workwear/requests/{data['request']}/",
                "tr[data-row]" if old else "tr[data-member-id]",
            ),
        ):
            data_requests.clear()
            sql.clear()
            start = perf_counter()
            response = page.goto(app.url + url)
            expect(page.locator(selector).first).to_be_visible()
            capture[case] = {
                "seconds": round(perf_counter() - start, 3),
                "api_requests": len(data_requests),
                "sql": sum(sql),
                "document_bytes": len(response.body()),
            }
        context.close()
        return capture

    current = capture(server)
    with live_server(
        source_root=reference, nginx_executable=(server_options or {}).get("nginx_executable")
    ) as original:
        # До перехода использовался единственный маршрут с параметром request.
        old = not (Path(reference) / "workwear/templates/workwear/detail.html").exists()
        before = capture(original, old=old)
    return {"before": before, "after": current}


def check_ui(browser, server, data, viewports, artifacts, axe_script, reference, server_options):
    from playwright.sync_api import expect

    target = artifacts / "ui"
    target.mkdir(exist_ok=True)
    context = browser.new_context(
        locale="ru-RU",
        timezone_id="Europe/Moscow",
        reduced_motion="reduce",
        ignore_https_errors=True,
    )
    page = context.new_page()
    page.set_default_timeout(10000)
    js_errors = []
    page.on("pageerror", lambda error: js_errors.append(str(error)))
    base = server.url
    audits, geometry = {}, {}
    width = 1440

    def capture(name):
        key = f"{width}-{name}"
        geometry[key] = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert geometry[key] <= 1, {key: geometry[key]}
        page.screenshot(path=target / f"{key}.png", animations="disabled")
        if axe_script and width in (1440, 390, 320):
            audits[key] = axe_report(page, axe_script)

    try:
        page.goto(base + "/login/")
        page.locator('[name="username"]').fill(data["username"])
        page.locator('[name="password"]').fill("Неверный пароль")
        page.get_by_role("button", name="Войти").click()
        expect(page.get_by_role("alert")).to_contain_text("Проверьте логин и пароль")
        capture("login-error")
        sign_in(page, base, data["username"], data["password"])
        expect(page.locator(".vq-app-entry svg").first).to_have_attribute("aria-hidden", "true")
        skip_link = page.locator("a.vq-skip")
        assert skip_link.evaluate(
            "el => { const rect = el.getBoundingClientRect(); const css = getComputedStyle(el); return rect.width <= 1 && rect.height <= 1 && css.overflow === 'hidden'; }"
        )
        skip_link.focus()
        expect(skip_link).to_be_visible()
        sidebar = page.locator("#platform-navigation")
        expect(sidebar).to_be_visible()
        expect(sidebar.get_by_role("link", name="Главная")).to_have_attribute("aria-current", "page")
        expect(sidebar.get_by_role("link", name="Спецодежда")).to_be_visible()
        menu = page.locator("header .dropdown-toggle").first
        menu.focus()
        page.keyboard.press("Tab")
        page.keyboard.press("Shift+Tab")
        expect(menu).to_be_focused()
        assert menu.evaluate(
            "el => el.matches(':focus-visible') && getComputedStyle(el).outlineStyle !== 'none'"
        )
        menu.press("Enter")
        expect(menu).to_have_attribute("aria-expanded", "true")
        capture("portal-menu")
        page.keyboard.press("Escape")
        expect(menu).to_be_focused()
        expect(menu).to_have_attribute("aria-expanded", "false")

        for width, height in viewports:
            page.set_viewport_size({"width": width, "height": height})
            page.goto(base + "/workwear/")
            expect(page.get_by_role("heading", name="Заявки на спецодежду")).to_be_visible()
            if width >= 992:
                expect(sidebar).to_be_visible()
                service_link = sidebar.get_by_role("link", name="Спецодежда")
                expect(service_link).to_have_attribute("aria-current", "page")
                assert round(sidebar.evaluate("el => el.getBoundingClientRect().width")) == 236
            else:
                expect(sidebar).to_be_hidden()
                navigation_toggle = page.get_by_role("button", name="Открыть навигацию")
                expect(navigation_toggle).to_be_visible()
                if width == 390:
                    bootstrap_transition(sidebar, "shown.bs.offcanvas", navigation_toggle.click)
                    capture("navigation-open")
                    bootstrap_transition(sidebar, "hidden.bs.offcanvas", lambda: page.keyboard.press("Escape"))
                    expect(navigation_toggle).to_be_focused()
            svg = page.get_by_role("link", name="Новая заявка").locator("svg")
            expect(svg).to_have_attribute("aria-hidden", "true")
            expect(svg).to_have_attribute("stroke-width", "2")
            capture("registry")
            if width in (1440, 390):
                submit = page.locator("#workwear-registry button[type=submit]")
                page.locator("#registry-q").fill("999999999")
                submit.press("Enter")
                expect(page.locator("#registry-results").get_by_role("status")).to_have_text(
                    "Найдено: 0"
                )
                capture("registry-empty")
                page.locator("#registry-date-from").fill("2026-03-01")
                page.locator("#registry-date-to").fill("2026-02-01")
                submit.press("Enter")
                expect(page.locator("#registry-results").get_by_role("alert")).to_have_text(
                    "Начало периода позже окончания"
                )
                capture("registry-invalid")
                page.get_by_role("link", name="Новая заявка").click()
                expect(page.get_by_role("heading", name="Новая заявка")).to_be_visible()
                capture("new-request")
                page.get_by_role("button", name="Создать заявку").press("Enter")
                organization = page.get_by_label("Организация", exact=True)
                expect(organization).to_be_focused()
                assert organization.evaluate("el => el.validity.valueMissing")
                capture("new-request-validation")
            page.goto(base + f"/workwear/requests/{data['request']}/")
            expect(page.locator("#member-rows th[scope=row]")).to_have_count(40)
            capture("composition")
            button = page.get_by_role("button", name="Добавить сотрудников")
            employee = page.locator("[data-member-detail]").first
            if width == 1440:
                check_focus(page, button, "#employee-picker", "modal")
                check_focus(page, employee, "#employee-detail", "offcanvas")

            modal = page.locator("#employee-picker")
            bootstrap_transition(modal, "shown.bs.modal", button.click)
            if width == 1440:
                capture("picker-initial")
            modal.locator("#directory-q").fill("RC-0001")
            start = perf_counter()
            with page.expect_response(lambda response: "/employees/?" in response.url) as found:
                modal.get_by_role("button", name="Найти").click()
            assert found.value.ok and 'id="directory-results"' in found.value.text()
            expect(modal.locator("#directory-results tbody tr")).to_have_count(1)
            assert perf_counter() - start < 5
            capture("picker")
            bootstrap_transition(
                modal, "hidden.bs.modal", lambda: modal.get_by_role("button", name="Отмена").click()
            )
            drawer = page.locator("#employee-detail")
            bootstrap_transition(drawer, "shown.bs.offcanvas", employee.click)
            if width == 1440:
                capture("employee-detail")
            page.locator("#load-employee-history").click()
            expect(page.locator("#employee-history")).to_contain_text(
                f"Заявка № {data['previous_request']}"
            )
            if width == 390:
                assert page.locator("#member-filter").evaluate("element => element.closest('[inert]') !== null")
            capture("employee-history")
            bootstrap_transition(
                drawer,
                "hidden.bs.offcanvas",
                lambda: drawer.get_by_role("button", name="Закрыть карточку").click(),
            )
            if width == 390:
                assert page.locator("#member-filter").evaluate("element => element.closest('[inert]') === null")

        check_touch_controls(browser, server, data, target)
    finally:
        (target / "accessibility.json").write_text(json.dumps(audits, ensure_ascii=False, indent=2))
        (target / "geometry.json").write_text(json.dumps(geometry, ensure_ascii=False, indent=2))
        context.close()
    assert not js_errors, js_errors
    violations = {
        screen: details["violations"] for screen, details in audits.items() if details["violations"]
    }
    assert not violations, {
        screen: [(item["id"], len(item["nodes"])) for item in entries]
        for screen, entries in violations.items()
    }
    if reference:
        comparison = compare_openings(browser, server, data, reference, server_options)
        (target / "opening-comparison.json").write_text(
            json.dumps(comparison, ensure_ascii=False, indent=2)
        )
