#!/usr/bin/env python3
"""Браузерная проверка изолированного прототипа VEQTA UI Foundation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
PAGE = ROOT / "index.html"
STATIC = ROOT.parents[1] / "portal" / "static" / "portal"
BOOTSTRAP_CSS = STATIC / "vendor" / "bootstrap" / "5.3.9" / "bootstrap.min.css"
BOOTSTRAP_JS = STATIC / "vendor" / "bootstrap" / "5.3.9" / "bootstrap.bundle.min.js"
THEME_CSS = STATIC / "theme.css"
CHROMIUM = os.environ.get("CHROMIUM_PATH", "/usr/bin/chromium")


def require(condition: bool, message: str, results: list[dict]) -> None:
    results.append({"check": message, "result": "PASS" if condition else "FAIL"})
    print(f"{'PASS' if condition else 'FAIL'}: {message}", flush=True)
    if not condition:
        raise AssertionError(message)


def main() -> int:
    results: list[dict] = []
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=CHROMIUM if Path(CHROMIUM).exists() else None,
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("pageerror", lambda error: errors.append(str(error)))
        html = PAGE.read_text(encoding="utf-8")
        html = re.sub(r'<link rel="stylesheet" href="/portal/static/portal/vendor/bootstrap/5\.3\.9/bootstrap\.min\.css">', "", html)
        html = re.sub(r'<link rel="stylesheet" href="/portal/static/portal/theme\.css">', "", html)
        html = re.sub(r'<script defer src="/portal/static/portal/vendor/bootstrap/5\.3\.9/bootstrap\.bundle\.min\.js"></script>', "", html)
        html = re.sub(r'<script defer src="demo\.js"></script>', "", html)
        page.set_content(html, wait_until="domcontentloaded")
        page.add_style_tag(content=BOOTSTRAP_CSS.read_text(encoding="utf-8"))
        page.add_style_tag(content=THEME_CSS.read_text(encoding="utf-8"))
        page.add_script_tag(content=BOOTSTRAP_JS.read_text(encoding="utf-8"))
        page.add_script_tag(content=(ROOT / "demo.js").read_text(encoding="utf-8"))
        page.wait_for_timeout(100)
        require(page.title() == "VEQTA — UI Foundation", "Заголовок страницы", results)
        css_header = BOOTSTRAP_CSS.read_text(encoding="utf-8")[:180]
        expected_version = os.environ.get("VEQTA_BOOTSTRAP_VERSION", "5.3.9")
        version_match = re.search(r"Bootstrap\s+v([0-9]+\.[0-9]+\.[0-9]+)", css_header)
        require(version_match is not None and version_match.group(1) == expected_version,
                f"Используется закреплённый Bootstrap {expected_version}", results)
        require(page.locator(".navbar").count() == 1, "Единая верхняя навигация", results)
        require(page.locator(".table-responsive table tbody tr").count() == 5, "Реестр отображает пять строк", results)
        require(page.locator(".vq-btn, .vq-card, .vq-modal, .vq-drawer").count() == 0, "Нет параллельных универсальных vq-компонентов", results)

        # Dropdown: открытие, Escape и закрытие.
        dropdown_button = page.locator(".navbar .dropdown-toggle").first
        dropdown_button.click()
        dropdown_menu = page.locator(".navbar .dropdown-menu").first
        require(dropdown_menu.is_visible(), "Dropdown открывается", results)
        page.keyboard.press("Escape")
        require(not dropdown_menu.is_visible(), "Dropdown закрывается через Escape", results)

        # Modal: show, focus trap, validation, hide, cleanup и возврат фокуса.
        open_modal = page.get_by_role("button", name="Создать задачу").first
        modal = page.locator("#taskModal")
        page.evaluate("""() => { window.modalShown = new Promise(resolve => document.querySelector('#taskModal').addEventListener('shown.bs.modal', resolve, { once: true })); }""")
        open_modal.click()
        modal.wait_for(state="visible")
        page.evaluate("() => window.modalShown")
        require("show" in (modal.get_attribute("class") or ""), "Modal открывается штатным API", results)
        require(page.locator("body").evaluate("el => el.classList.contains('modal-open')"), "Modal блокирует прокрутку фона", results)
        page.locator("#taskModal .btn-close").focus()
        page.keyboard.press("Shift+Tab")
        page.wait_for_timeout(50)
        require(modal.evaluate("el => el.contains(document.activeElement)"), "Modal удерживает клавиатурный фокус", results)
        require(modal.locator(".btn-close").get_attribute("type") == "button", "Кнопка закрытия Modal не отправляет форму", results)
        require(page.get_by_role("button", name="Отмена").get_attribute("type") == "button", "Кнопка отмены не отправляет форму", results)
        task_name = page.locator("#taskName")
        require(not task_name.evaluate("el => el.checkValidity()"), "Обязательное поле действительно обязательно", results)
        task_name.fill("Проверка прототипа")
        require(task_name.evaluate("el => el.checkValidity()"), "Валидное значение проходит проверку", results)
        page.keyboard.press("Escape")
        page.locator("#taskModal").wait_for(state="hidden")
        page.wait_for_timeout(600)
        require(page.locator(".modal-backdrop").count() == 0, "После закрытия Modal не остаётся подложка", results)
        require(not page.locator("body").evaluate("el => el.classList.contains('modal-open')"), "После закрытия Modal восстанавливается прокрутка", results)
        require(open_modal.evaluate("el => el === document.activeElement"), "После закрытия Modal восстанаавливается фокус", results)

        # Offcanvas: куудемоные, фокус, закрытие и очистка.
        open_drawer = page.get_by_role("button", name="Открыть пример задачи")
        drawer = page.locator("#taskDetails")
        page.evaluate("""() => { window.drawerShown = new Promise(resolve => document.querySelector('#taskDetails').addEventListener('shown.bs.offcanvas', resolve, { once: true })); }""")
        open_drawer.click()
        drawer.wait_for(state="visible")
        page.evaluate("() => window.drawerShown")
        require("show" in (drawer.get_attribute("class") or ""), "Offcanvas открывается штатным API", results)
        page.locator("#taskDetails .btn-close").focus()
        page.keyboard.press("Tab")
        page.wait_for_timeout(50)
        require(drawer.evaluate("el => el.contains(document.activeElement)"), "Offcanvas удерживает клавиатурный фокус", results)
        page.keyboard.press("Escape")
        drawer.wait_for(state="hidden")
        page.wait_for_timeout(600)
        require(page.locator(".offcanvas-backdrop").count() == 0, "После закрытия Offcanvas не остаётся подложка", results)
        require(open_drawer.evaluate("el => el === document.activeElement"), "После закрытия Offcanvas восстанавливается фокус", results)

        # Toast.
        page.get_by_role("button", name="Показать уведомление").click()
        toast = page.locator("#demoToast")
        toast.wait_for(state="visible")
        require("show" in (toast.get_attribute("class") or ""), "Toast отображается", results)
        page.locator("#demoToast .btn-close").click()
        toast.wait_for(state="hidden")
        require("show" not in (toast.get_attribute("class") or ""), "Toast закрывается", results)

        # Responsive widths: no horizontal overflow; mobile navigation and offcanvas.
        for width, height in ((1920, 1080), (1440, 900), (1366, 768), (1024, 768), (768, 1024), (390, 844), (320, 740)):
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(350)
            no_overflow = page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            require(no_overflow, f"Нет горизонтальной прокрутки при ширине {width}px", results)

        page.set_viewport_size({"width": 390, "height": 844})
        mobile_sidebar_toggle = page.locator(".navbar-toggler")
        mobile_sidebar_toggle.click()
        sidebar = page.locator("#appSidebar")
        sidebar.wait_for(state="visible")
        require("show" in (sidebar.get_attribute("class") or ""), "Мобильная навигация открывается", results)
        page.locator("#appSidebar .btn-close").click()
        page.wait_for_timeout(600)
        require("show" not in (sidebar.get_attribute("class") or ""), "Мобильная навигация закрывается штатной кнопкой", results)
        require(page.locator(".offcanvas-backdrop").count() == 0, "Мобильная навигация очищает подложку", results)

        # Accessibility: optional axe-core injected by CI.
        axe_path = os.environ.get("VEQTA_TEST_AXE")
        if axe_path and Path(axe_path).is_file():
            page.set_viewport_size({"width": 1440, "height": 900})
            page.add_script_tag(path=axe_path)
            axe = page.evaluate("""async () => {
              const result = await axe.run(document, {
                runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22a', 'wcag22aa'] }
              });
              return { violations: result.violations.map(item => ({
                id: item.id, impact: item.impact, description: item.description,
                nodes: item.nodes.map(node => ({ target: node.target, summary: node.failureSummary }))
              })) };
            }""")
            results.append({"check": "axe-core WCAG 2.2 AA", "result": "PASS" if not axe["violations"] else "FAIL", "details": axe["violations"]})
            if axe["violations"]:
                print(json.dumps(axe["violations"], ensure_ascii=False, indent=2), flush=True)
                raise AssertionError("axe-core обнаружил нарушения доступности")
        else:
            results.append({"check": "axe-core WCAG 2.2 AA", "result": "SKIP", "details": "VEQTA_TEST_AXE не задан"})

        require(not errors, "Нет ошибок JavaScript в браузере", results)
        browser.close()

    print(json.dumps({"checks": len(results), "passed": sum(r["result"] == "PASS" for r in results), "failed": sum(r["result"] == "FAIL" for r in results), "skipped": sum(r["result"] == "SKIP" for r in results), "results": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"ОШИБКА ПРОВЕРКИ: {error}", file=sys.stderr)
        raise
