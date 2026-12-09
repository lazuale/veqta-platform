"""Браузерная проверка Bootstrap, HTMX и Lucide на изолированном тестовом сервере."""
import json
import os
from pathlib import Path
from threading import Thread

from playwright.sync_api import sync_playwright

from server import make_server

ROOT = Path(__file__).resolve().parent
REPOSITORY_ROOT = ROOT.parents[1]
AXE = os.environ.get("VEQTA_TEST_AXE", "")


def require(condition, message, results):
    results.append({"check": message, "result": "PASS" if condition else "FAIL"})
    print(f"{'PASS' if condition else 'FAIL'}: {message}", flush=True)
    if not condition:
        raise AssertionError(message)


def main():
    bootstrap = REPOSITORY_ROOT / "portal" / "static" / "portal" / "vendor" / "bootstrap" / "5.3.9"
    htmx = REPOSITORY_ROOT / "portal" / "static" / "portal" / "vendor" / "htmx" / "4.0.2" / "htmx.min.js"
    if not (bootstrap / "bootstrap.min.css").is_file() or not (bootstrap / "bootstrap.bundle.min.js").is_file():
        raise SystemExit("Не найдены локальные файлы Bootstrap.")
    if not htmx.is_file():
        raise SystemExit("Не найден локальный файл HTMX.")

    server = make_server(port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}/prototype/htmx-lucide/"
    origin = f"http://{host}:{port}"
    results = []
    errors = []
    requests = []

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(
                viewport={"width": 1440, "height": 900},
                locale="ru-RU",
                timezone_id="Europe/Moscow",
                reduced_motion="reduce",
            )
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: requests.append(request.url))
            page.goto(base, wait_until="load")
            page.wait_for_function("typeof window.htmx === 'object'")
            page.wait_for_function("typeof window.bootstrap === 'object'")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 4")
            page.wait_for_function("document.querySelectorAll('#summary [data-summary-value]').length === 4")

            require(page.title() == "VEQTA — Bootstrap, HTMX и Lucide", "Страница загружена", results)
            require(page.evaluate("typeof htmx.process === 'function'"), "HTMX загружен из локального файла", results)
            require(page.evaluate("typeof bootstrap.Modal === 'function' && typeof bootstrap.Offcanvas === 'function'"),
                    "Bootstrap загружен из локального файла", results)
            require(page.locator("#taskRows tr[data-task-row]").count() == 4, "Список получен HTML-фрагментом с сервера", results)
            require(page.locator("[data-lucide]").count() == 0, "Все значки обработаны общим SVG-реестром", results)
            icon_metrics = page.locator("svg.icon-svg").evaluate_all(
                "els => els.map(el => ({viewBox:el.getAttribute('viewBox'), stroke:el.getAttribute('stroke-width'), cap:el.getAttribute('stroke-linecap'), join:el.getAttribute('stroke-linejoin')}))"
            )
            require(bool(icon_metrics) and all(
                item == {"viewBox": "0 0 24 24", "stroke": "2", "cap": "round", "join": "round"}
                for item in icon_metrics
            ), "Lucide: единая геометрия и толщина линий", results)

            dropdown_button = page.locator("#accountDropdown [data-bs-toggle='dropdown']")
            dropdown_button.click()
            dropdown_menu = page.locator("#accountDropdown .dropdown-menu")
            page.wait_for_function("document.querySelector('#accountDropdown .dropdown-menu').classList.contains('show')")
            require(dropdown_menu.is_visible(), "Bootstrap Dropdown открывается", results)
            page.keyboard.press("Escape")
            page.wait_for_function("!document.querySelector('#accountDropdown .dropdown-menu').classList.contains('show')")
            require(dropdown_button.evaluate("el => el === document.activeElement"), "Dropdown возвращает фокус после Escape", results)

            search = page.locator("#taskSearch")
            search.fill("путевых")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 1")
            require("путевых" in page.locator("#taskRows").inner_text().casefold(),
                    "Поиск выполняется сервером и обновляет только строки таблицы", results)
            require(page.locator("#taskRows [data-lucide]").count() == 0,
                    "Значки после поискового HTMX swap обработаны", results)

            row = page.locator("#taskRows tr[data-task-row]").first
            open_details = row.locator("[data-bs-toggle='offcanvas']")
            for cycle in range(2):
                page.evaluate("""() => { window.drawerShown = new Promise(resolve => document.querySelector('#taskDetails').addEventListener('shown.bs.offcanvas', resolve, { once: true })); }""")
                open_details.click()
                page.evaluate("() => window.drawerShown")
                drawer = page.locator("#taskDetails")
                require(drawer.is_visible(), f"Bootstrap Offcanvas открывается после HTMX swap ({cycle + 1})", results)
                require(page.locator("#taskDetailsTitle").inner_text() == "Сверка путевых листов",
                        "Карточка получает данные выбранной строки", results)
                require(page.locator(".offcanvas-backdrop").count() == 1, "Offcanvas создаёт одну подложку", results)
                page.locator("#taskDetails .btn-close").focus()
                page.keyboard.press("Tab")
                page.wait_for_timeout(50)
                require(drawer.evaluate("el => el.contains(document.activeElement)"),
                        "Offcanvas удерживает клавиатурный фокус", results)
                page.keyboard.press("Tab")
                page.wait_for_timeout(50)
                require(drawer.evaluate("el => el.contains(document.activeElement)"),
                        "Offcanvas возвращает Tab на начало карточки", results)
                page.keyboard.press("Escape")
                page.wait_for_function("!document.querySelector('#taskDetails').classList.contains('show')")
                page.wait_for_function("document.querySelectorAll('.offcanvas-backdrop').length === 0")
                page.wait_for_timeout(600)
                require(open_details.evaluate("el => el === document.activeElement"),
                        "Offcanvas возвращает фокус после закрытия", results)

            action = row.locator("[data-bs-toggle='modal']")
            for cycle in range(2):
                page.evaluate("""() => { window.actionModalShown = new Promise(resolve => document.querySelector('#taskActionModal').addEventListener('shown.bs.modal', resolve, { once: true })); }""")
                action.click()
                page.evaluate("() => window.actionModalShown")
                modal = page.locator("#taskActionModal")
                require(modal.is_visible(), f"Bootstrap Modal открывается после HTMX swap ({cycle + 1})", results)
                require(page.locator(".modal-backdrop").count() == 1, "Modal создаёт одну подложку", results)
                require(page.locator("#actionTaskTitle").inner_text() == "Сверка путевых листов",
                        "Modal получает данные выбранной строки", results)
                page.locator("#taskActionModal .btn-close").focus()
                page.keyboard.press("Tab")
                page.wait_for_timeout(50)
                require(modal.evaluate("el => el.contains(document.activeElement)"),
                        "Modal удерживает клавиатурный фокус", results)
                page.keyboard.press("Tab")
                page.wait_for_timeout(50)
                require(modal.evaluate("el => el.contains(document.activeElement)"),
                        "Modal возвращает Tab на начало окна", results)
                page.keyboard.press("Escape")
                page.wait_for_function("!document.querySelector('#taskActionModal').classList.contains('show')")
                page.wait_for_function("document.querySelectorAll('.modal-backdrop').length === 0")
                page.wait_for_timeout(600)
                require(action.evaluate("el => el === document.activeElement"),
                        "Modal возвращает фокус после закрытия", results)

            search.fill("")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 4")
            page.locator("#statusFilter").select_option("waiting")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 1")
            require("Ожидание" in page.locator("#taskRows").inner_text(),
                    "Фильтр состояния выполняется сервером", results)
            page.locator("#statusFilter").select_option("")
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 4")

            create_button = page.locator("#createTask")
            page.evaluate("""() => { window.createModalShown = new Promise(resolve => document.querySelector('#taskModal').addEventListener('shown.bs.modal', resolve, { once: true })); }""")
            create_button.click()
            page.evaluate("() => window.createModalShown")
            create_modal = page.locator("#taskModal")
            require(create_modal.is_visible(), "Форма создания открывается штатным Bootstrap Modal", results)
            require(page.locator(".modal-backdrop").count() == 1, "Форма создания создаёт одну подложку", results)
            page.keyboard.press("Escape")
            page.wait_for_function("!document.querySelector('#taskModal').classList.contains('show')")
            page.wait_for_function("document.querySelectorAll('.modal-backdrop').length === 0")
            require(create_button.evaluate("el => el === document.activeElement"),
                    "Форма создания возвращает фокус после закрытия", results)

            page.evaluate("""() => { window.createModalShown = new Promise(resolve => document.querySelector('#taskModal').addEventListener('shown.bs.modal', resolve, { once: true })); }""")
            create_button.click()
            page.evaluate("() => window.createModalShown")
            page.locator("#taskName").fill("Проверка <script>alert(1)</script>")
            page.locator("#taskSource").select_option(label="Внутренняя задача")
            page.locator("#taskDue").fill("2026-12-15")
            page.locator('#taskForm button[type="submit"]').click()
            page.wait_for_function("document.querySelectorAll('#taskRows tr[data-task-row]').length === 5")
            page.wait_for_function("document.querySelector('#summary').dataset.totalCount === '5'")
            page.wait_for_function("!document.querySelector('#taskModal').classList.contains('show')")
            page.wait_for_function("document.querySelector('#taskToast').classList.contains('show')")
            require(page.locator("#taskRows").inner_text().count("Проверка <script>alert(1)</script>") == 1,
                    "Новая строка добавлена сервером без потери текста", results)
            require(page.locator("#taskRows script").count() == 0,
                    "Пользовательский текст экранируется, HTML не исполняется", results)
            require(page.locator("#taskRows [data-lucide]").count() == 0,
                    "Значки в новой строке обработаны после HTMX swap", results)
            require(page.locator("#toastMessage").inner_text() == "Задача создана.",
                    "Пользователь получает подтверждение через Bootstrap Toast", results)
            require(page.locator(".modal-backdrop").count() == 0,
                    "После сохранения Modal очищает подложку", results)

            page.locator("#taskToast .btn-close").click()
            page.wait_for_function("!document.querySelector('#taskToast').classList.contains('show')")

            for width, height in ((1920, 1080), (1440, 900), (1366, 768), (1024, 768), (768, 1024), (390, 844), (320, 740)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(40)
                overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
                require(not overflow, f"Нет горизонтальной прокрутки при ширине {width}px", results)

            require(all(url.startswith(origin) for url in requests),
                    "Все ресурсы загружаются с локального сервера, CDN не используется", results)

            if AXE and Path(AXE).is_file():
                page.set_viewport_size({"width": 1440, "height": 900})
                page.add_script_tag(path=str(Path(AXE).resolve()))
                axe = page.evaluate("""async () => {
                    const result = await axe.run(document, {
                        runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22a', 'wcag22aa']}
                    });
                    return {
                        violations: result.violations.map(item => ({
                            id: item.id, impact: item.impact,
                            nodes: item.nodes.map(node => ({target: node.target, summary: node.failureSummary}))
                        })),
                        passes: result.passes.length
                    };
                }""")
                require(not axe["violations"], "axe-core: нарушений WCAG 2.2 AA нет", results)
            else:
                results.append({"check": "axe-core WCAG 2.2 AA", "result": "SKIP"})

            require(not errors, "Нет ошибок JavaScript в браузере", results)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    print(json.dumps({
        "total": len(results),
        "passed": sum(item["result"] == "PASS" for item in results),
        "failed": sum(item["result"] == "FAIL" for item in results),
        "skipped": sum(item["result"] == "SKIP" for item in results),
        "results": results,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
