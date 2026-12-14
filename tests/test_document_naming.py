from datetime import date
from pathlib import PureWindowsPath
from uuid import UUID

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from documents.models import Document, DocumentType
from documents.naming import REPLACED_PREFIX, build_archive_path


class DocumentNamingTests(SimpleTestCase):
    def setUp(self):
        self.document = Document(
            title="Расход ГСМ", document_type=DocumentType(name="Отчёт"),
            organization_scope="organizations", document_date=date(2026, 12, 14),
            original_filename="исходник.XLSX",
        )
        self.root = r"\\server\share\archive"

    def path(self, organizations=None, **options):
        return build_archive_path(
            self.document, ["АВМ"] if organizations is None else organizations,
            **({"direction_folder": "02. ГСМ", "monthly": True, "unc_root": self.root}
               | options),
        )

    def test_date_month_and_year_layout(self):
        self.assertEqual(
            self.path(), "02. ГСМ/АВМ/2026/12. Декабрь/2026-12-14 — Отчёт — Расход ГСМ.XLSX"
        )
        self.document.period_start = date(2026, 11, 1)
        self.document.period_end = date(2026, 11, 30)
        self.assertEqual(
            self.path(), "02. ГСМ/АВМ/2026/11. Ноябрь/2026-11 — Отчёт — Расход ГСМ.XLSX"
        )
        self.assertEqual(
            self.path(monthly=False), "02. ГСМ/АВМ/2026/2026-11 — Отчёт — Расход ГСМ.XLSX"
        )
        self.document.period_start = date(2025, 12, 1)
        self.assertEqual(
            self.path(), "02. ГСМ/АВМ/2026/2025-12_2026-11 — Отчёт — Расход ГСМ.XLSX"
        )

    def test_scope_and_no_redundant_kind(self):
        self.document.title = "Отчёт по ГСМ"
        self.assertIn("/Межорганизационные/", self.path(["АВМ", "АЛМАЗ"]))
        self.assertTrue(self.path().endswith("2026-12-14 — Отчёт по ГСМ.XLSX"))
        self.document.organization_scope = "common"
        self.assertIn("/Общие/", self.path([]))
        with self.assertRaises(ValidationError):
            self.path()
        self.document.organization_scope = "organizations"
        for names in ([], ["Общие"], ["../outside"], ["CON"]):
            with self.subTest(names=names), self.assertRaises(ValidationError):
                self.path(names)

    def test_no_invented_date_or_untrusted_folder(self):
        for folder in ("../outside", "A/B", "CON", "A\\B", "A."):
            with self.subTest(folder=folder), self.assertRaises(ValidationError):
                self.path(direction_folder=folder)
        self.document.document_date = None
        with self.assertRaises(ValidationError):
            self.path()
        self.document.period_start = date(2026, 12, 2)
        with self.assertRaises(ValidationError):
            self.path()
        self.document.period_end = date(2026, 12, 1)
        with self.assertRaises(ValidationError):
            self.path()

    def test_name_budget_and_collision_suffix(self):
        self.document.title = "Сведения / " + "Я" * 230
        key = UUID("333729b7-ad4f-4e21-ab8c-1fdb1b1c3f05")
        relative = self.path(collision_key=key)
        path = PureWindowsPath(self.root, relative)
        renamed = path.with_name(REPLACED_PREFIX + path.name)
        self.assertLessEqual(len(str(renamed).encode("utf-16-le")) // 2, 259)
        self.assertLessEqual(len(renamed.name.encode("utf-8")), 255)
        self.assertTrue(path.name.endswith(f" — {key.hex}.XLSX"))
        self.assertNotEqual(relative, self.path())
        self.assertNotIn("/", path.name)
        with self.assertRaises(ValidationError):
            self.path(unc_root=self.root + "\\" + "x" * 240)

    def test_original_extension_is_preserved_or_rejected(self):
        self.document.original_filename = "без расширения"
        self.assertTrue(self.path().endswith("Расход ГСМ"))
        self.document.original_filename = "file.bad?"
        with self.assertRaises(ValidationError):
            self.path()
        self.document.original_filename = "../file.xlsx"
        with self.assertRaises(ValidationError):
            self.path()
