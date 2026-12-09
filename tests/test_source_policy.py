"""Проверяем состав индекса Git и ограничения публикуемых SVG."""
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase

from scripts.check_source import inspect, inspect_index


class SvgSourcePolicyTests(SimpleTestCase):
    """Разрешаем только простой SVG в каталогах статических ресурсов."""

    def test_every_registered_icon_has_a_real_use(self):
        """Не оставляем в общем SVG-наборе неиспользуемые значки."""
        root = Path(__file__).resolve().parents[1]
        icon_source = (root / "portal/static/portal/icons.js").read_text(encoding="utf-8")
        match = re.search(r"""const ICONS = \{(.*?)\n\};""", icon_source, re.S)
        self.assertIsNotNone(match)
        defined = {
            next(value for value in pair if value)
            for pair in re.findall(
                r"""^\s*(?:'([^']+)'|([A-Za-z][A-Za-z0-9-]*)):\s*'""",
                match.group(1), re.M,
            )
        }
        paths = [
            *root.joinpath("workwear/static/workwear/js").rglob("*.js"),
            *root.joinpath("portal/static/portal").rglob("*.js"),
            *root.joinpath("portal/templates").rglob("*.html"),
            *root.joinpath("prototype").rglob("*.html"),
            root / "config/base.py",
        ]
        sources = "\n".join(path.read_text(encoding="utf-8") for path in paths)
        sources += icon_source
        used = set(re.findall(r"""(?:icon|iconSvg)\(\s*['"]([^'"]+)['"]""", sources))
        used.update(
            name for name in re.findall(r"""data-vq-icon=["']([^"']+)["']""", sources)
            if "{" not in name and "}" not in name
        )
        used.update(
            name for name in re.findall(r"""data-lucide=["']([^"']+)["']""", sources)
            if "{" not in name and "}" not in name
        )
        used.update(re.findall(r"""['"]icon['"]\s*:\s*['"]([^'"]+)['"]""", sources))
        token_icons = re.search(r"""for \(const name of \[(.*?)\]\)""", icon_source, re.S)
        self.assertIsNotNone(token_icons)
        used.update(re.findall(r"""['"]([^'"]+)['"]""", token_icons.group(1)))
        self.assertEqual(defined, used)

    def test_simple_svg_is_allowed_in_static_resources(self):
        content = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M2 2h20"/></svg>'
        self.assertEqual(inspect(Path("portal/static/portal/icons/example.svg"), content), [])

    def test_svg_is_rejected_outside_static_resources(self):
        content = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"/>'
        problems = inspect(Path("docs/example.svg"), content)
        self.assertIn("SVG разрешён только в каталогах статических ресурсов", problems)

    def test_svg_rejects_script_elements(self):
        content = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        problems = inspect(Path("portal/static/portal/icons/example.svg"), content)
        self.assertIn("SVG содержит недопустимый элемент", problems)

    def test_svg_rejects_event_attributes(self):
        content = b'<svg xmlns="http://www.w3.org/2000/svg"><path onclick="alert(1)" d="M2 2h20"/></svg>'
        problems = inspect(Path("portal/static/portal/icons/example.svg"), content)
        self.assertIn("SVG содержит недопустимый атрибут", problems)

    def test_svg_rejects_invalid_xml(self):
        problems = inspect(Path("portal/static/portal/icons/example.svg"), b"<svg>")
        self.assertIn("Некорректная структура SVG", problems)

    def test_svg_rejects_document_type_declarations(self):
        content = b'<!DOCTYPE svg [<!ENTITY x "bad">]><svg xmlns="http://www.w3.org/2000/svg"/>'
        problems = inspect(Path("portal/static/portal/icons/example.svg"), content)
        self.assertIn("SVG не должен содержать DTD или объявления сущностей", problems)

    def test_svg_rejects_external_references(self):
        content = b'<svg xmlns="http://www.w3.org/2000/svg"><path fill="url(http://example.invalid/a)" d="M2 2h20"/></svg>'
        problems = inspect(Path("portal/static/portal/icons/example.svg"), content)
        self.assertIn("SVG не должен содержать ссылки или исполняемые значения", problems)


class FrontendModuleBoundaryTests(SimpleTestCase):
    """Проверяем границы общей оболочки и прикладного интерфейса."""

    def test_workwear_uses_shared_accessibility_module(self):
        root = Path(__file__).resolve().parents[1]
        controller = (root / "workwear/static/workwear/js/controller.js").read_text(encoding="utf-8")
        overlays = (root / "workwear/static/workwear/js/overlays.js").read_text(encoding="utf-8")
        for source in (controller, overlays):
            self.assertIn("../../portal/accessibility.js", source)
            self.assertNotIn("../../portal/ui.js", source)

    def test_shell_does_not_own_shared_accessibility_helpers(self):
        root = Path(__file__).resolve().parents[1]
        shell = (root / "portal/static/portal/ui.js").read_text(encoding="utf-8")
        shared = (root / "portal/static/portal/accessibility.js").read_text(encoding="utf-8")
        self.assertNotIn("function cycleFocus", shell)
        self.assertNotIn("function syncModalInert", shell)
        self.assertIn("export function cycleFocus", shared)
        self.assertIn("export function syncModalInert", shared)


class GitSourcePolicyTests(SimpleTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "--quiet")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Тест", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root, stderr=subprocess.PIPE,
        )

    def stage(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.git("add", "--force", "--", name)
        return path

    def audit(self, *, staged=False):
        return dict(inspect_index(self.root, staged=staged))

    def test_untracked_local_files_are_not_published(self):
        self.stage("app.py", b"print(1)\n")
        (self.root / ".env").write_text("SYNTHETIC=true", encoding="utf-8")
        (self.root / "backups").mkdir()
        (self.root / "backups" / "local.txt").write_text("local", encoding="utf-8")
        self.assertEqual(self.audit(), {Path("app.py"): []})

    def test_local_files_in_index_are_rejected_in_both_modes(self):
        names = (".env", "private/local.txt", "data/local.txt", "backups/local.txt",
                 "test-results/local.txt", ".venv/local.py")
        for name in names:
            self.stage(name, b"synthetic")
        for staged in (False, True):
            with self.subTest(staged=staged):
                found = self.audit(staged=staged)
                self.assertEqual(set(found), {Path(name) for name in names})
                for problems in found.values():
                    self.assertIn("В публикацию включён локальный файл", problems)

    def test_full_audit_checks_committed_files_and_staged_checks_changes(self):
        self.stage("private/old.txt", b"synthetic")
        self.stage("app.py", b"print(1)\n")
        self.git("commit", "--quiet", "-m", "Тестовый исходный состав")
        self.assertIn("В публикацию включён локальный файл",
                      self.audit()[Path("private/old.txt")])
        self.assertEqual(self.audit(staged=True), {})
        self.stage("app.py", b"print(2)\n")
        self.assertEqual(self.audit(staged=True), {Path("app.py"): []})

    def test_checks_index_not_unstaged_content(self):
        path = self.stage("app.py", b"print(1)\n")
        path.write_bytes(b"\xff")
        self.assertEqual(self.audit(), {Path("app.py"): []})
        self.git("add", "--", "app.py")
        self.assertIn("Ожидался текст UTF-8", self.audit()[Path("app.py")])

    def test_rejects_symlink_including_type_change(self):
        path = self.stage("app.py", b"print(1)\n")
        self.git("commit", "--quiet", "-m", "Обычный файл")
        path.unlink()
        path.symlink_to("target.py")
        self.git("add", "--", "app.py")
        for staged in (False, True):
            with self.subTest(staged=staged):
                self.assertIn("Допускаются только обычные файлы Git",
                              self.audit(staged=staged)[Path("app.py")])

    def test_deletion_is_not_a_published_file(self):
        self.stage("private/old.txt", b"synthetic")
        self.git("commit", "--quiet", "-m", "Тестовый файл")
        self.git("rm", "--quiet", "--", "private/old.txt")
        self.assertEqual(self.audit(), {})
        self.assertEqual(self.audit(staged=True), {})
