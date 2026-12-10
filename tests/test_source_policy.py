"""Проверяем состав индекса Git и ограничения публикуемых SVG."""

import ast
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase

from scripts.check_source import inspect, inspect_index


class ApplicationSourcePolicyTests(SimpleTestCase):
    def test_application_imports_respect_module_ownership(self):
        for path, source, unexpected_imports in (
            (
                "portal/views.py",
                "import re, workwear.services as services\n",
                ("workwear.services",),
            ),
            ("workwear/pages.py", "from portal import views\n", ("portal",)),
            (
                "workwear/importers/acceptance.py",
                "from .. import models\nfrom config.database import verify_connection\n",
                (),
            ),
            (
                "workwear/pages.py",
                '"""from portal import views"""\nfrom workwear import services\n',
                (),
            ),
        ):
            with self.subTest(path=path, source=source):
                problems = inspect(Path(path), source.encode())
                self.assertEqual(len(problems), len(unexpected_imports))
                for module, problem in zip(unexpected_imports, problems):
                    self.assertIn(f"Прямой импорт {module}", problem)

    def test_workwear_api_adapters_use_shared_http_support(self):
        root = Path(__file__).resolve().parents[1]
        api_source = (root / "workwear/api.py").read_text(encoding="utf-8")
        ui_api_source = (root / "workwear/ui_api.py").read_text(encoding="utf-8")
        http_source = (root / "workwear/http.py").read_text(encoding="utf-8")

        def relative_imports(source):
            tree = ast.parse(source)
            return {
                (node.level, node.module)
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
            }

        self.assertIn((1, "http"), relative_imports(api_source))
        self.assertIn((1, "http"), relative_imports(ui_api_source))
        self.assertNotIn((1, "api"), relative_imports(ui_api_source))
        self.assertNotIn((1, "ui_api"), relative_imports(http_source))

    def test_workwear_query_layer_uses_shared_filters_not_post_forms(self):
        root = Path(__file__).resolve().parents[1]
        queries = ast.parse((root / "workwear/queries.py").read_text(encoding="utf-8"))
        forms = ast.parse((root / "workwear/forms.py").read_text(encoding="utf-8"))
        filters = ast.parse((root / "workwear/filters.py").read_text(encoding="utf-8"))
        query_imports = {
            (node.level, node.module)
            for node in ast.walk(queries)
            if isinstance(node, ast.ImportFrom)
        }
        form_classes = {node.name for node in forms.body if isinstance(node, ast.ClassDef)}
        filter_classes = {node.name for node in filters.body if isinstance(node, ast.ClassDef)}

        self.assertIn((1, "filters"), query_imports)
        self.assertNotIn((1, "forms"), query_imports)
        self.assertEqual(form_classes, {"CreateRequestForm", "BulkLookupForm"})
        self.assertEqual(filter_classes, {"RegistryFiltersForm"})

    def test_employee_read_workflows_are_outside_general_queries(self):
        root = Path(__file__).resolve().parents[1]
        queries = ast.parse((root / "workwear/queries.py").read_text(encoding="utf-8"))
        employee_queries = ast.parse(
            (root / "workwear/employee_queries.py").read_text(encoding="utf-8")
        )

        def imports(tree):
            return {
                (node.level, node.module)
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
            }

        def functions(tree):
            return {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}

        query_imports = imports(queries)
        employee_query_imports = imports(employee_queries)
        query_functions = functions(queries)
        employee_query_functions = functions(employee_queries)

        self.assertNotIn((1, "employee_lookup"), query_imports)
        self.assertNotIn((1, "ingest_lock"), query_imports)
        self.assertNotIn((0, "django.db"), query_imports)
        self.assertNotIn("find_employees", query_functions)
        self.assertNotIn("resolve_employees", query_functions)
        self.assertIn((1, "employee_lookup"), employee_query_imports)
        self.assertIn((1, "ingest_lock"), employee_query_imports)
        self.assertIn((0, "django.db"), employee_query_imports)
        self.assertIn("find_employees", employee_query_functions)
        self.assertIn("resolve_employees", employee_query_functions)

    def test_presentation_adapters_delegate_orm_reads_to_query_modules(self):
        root = Path(__file__).resolve().parents[1]
        for path in ("workwear/api.py", "workwear/pages.py", "workwear/ui_api.py"):
            tree = ast.parse((root / path).read_text(encoding="utf-8"))
            manager_accesses = [
                f"{node.lineno}:{ast.unparse(node)}"
                for node in ast.walk(tree)
                if isinstance(node, ast.Attribute) and node.attr == "objects"
            ]
            shortcuts = [
                alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module == "django.shortcuts"
                for alias in node.names
            ]
            with self.subTest(path=path):
                self.assertEqual(manager_accesses, [])
                self.assertNotIn("get_object_or_404", shortcuts)
                self.assertNotIn("get_list_or_404", shortcuts)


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
                match.group(1),
                re.M,
            )
        }
        paths = [
            *root.joinpath("workwear/static/workwear").rglob("*.js"),
            *root.joinpath("portal/static/portal").rglob("*.js"),
            *root.joinpath("portal/templates").rglob("*.html"),
            *root.joinpath("workwear/templates").rglob("*.html"),
            root / "config/base.py",
        ]
        sources = "\n".join(path.read_text(encoding="utf-8") for path in paths)
        sources += icon_source
        used = set(re.findall(r"""(?:icon|iconSvg)\(\s*['"]([^'"]+)['"]""", sources))
        used.update(
            name
            for name in re.findall(r"""data-vq-icon=["']([^"']+)["']""", sources)
            if "{" not in name and "}" not in name
        )
        used.update(re.findall(r"""['"]icon['"]\s*:\s*['"]([^'"]+)['"]""", sources))
        self.assertEqual(defined, used)

    def test_simple_svg_is_allowed_in_static_resources(self):
        content = (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M2 2h20"/></svg>'
        )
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
        content = (
            b'<svg xmlns="http://www.w3.org/2000/svg"><path onclick="alert(1)" d="M2 2h20"/></svg>'
        )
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


class GitSourcePolicyTests(SimpleTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "--quiet")

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Тест",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=self.root,
            stderr=subprocess.PIPE,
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
        names = (
            ".env",
            "private/local.txt",
            "data/local.txt",
            "backups/local.txt",
            "test-results/local.txt",
            ".venv/local.py",
        )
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
        self.assertIn("В публикацию включён локальный файл", self.audit()[Path("private/old.txt")])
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
                self.assertIn(
                    "Допускаются только обычные файлы Git",
                    self.audit(staged=staged)[Path("app.py")],
                )

    def test_deletion_is_not_a_published_file(self):
        self.stage("private/old.txt", b"synthetic")
        self.git("commit", "--quiet", "-m", "Тестовый файл")
        self.git("rm", "--quiet", "--", "private/old.txt")
        self.assertEqual(self.audit(), {})
        self.assertEqual(self.audit(staged=True), {})
