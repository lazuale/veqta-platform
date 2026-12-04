"""Проверяем разбор и точные соответствия исторического CSV без обращения к БД."""

from django.test import SimpleTestCase

from scripts.import_historical_workwear import (
    ImportRejected,
    parse_catalog_text,
    parse_source_text,
    resolve_item_code,
)


class HistoricalSourceTests(SimpleTestCase):
    def test_exact_duplicate_is_marked_once(self):
        source = (
            "Табельный номер;Спец. Одежда;Дата заявки\n"
            "00123;Каска;01.01.2026\n"
            "00123;Каска;01.01.2026\n"
            "A-001;Костюм летний;2026-01-02\n"
        )
        parsed = parse_source_text(source)
        self.assertEqual(len(parsed.rows), 3)
        self.assertEqual(parsed.duplicate_count, 1)
        self.assertFalse(parsed.rows[0].duplicate)
        self.assertTrue(parsed.rows[1].duplicate)
        self.assertEqual(parsed.rows[2].request_date.isoformat(), "2026-01-02")

    def test_empty_required_value_is_rejected(self):
        source = (
            "Табельный номер;Спец. Одежда;Дата заявки\n"
            "00123;;01.01.2026\n"
        )
        with self.assertRaises(ImportRejected):
            parse_source_text(source)

    def test_unknown_date_format_is_rejected(self):
        source = (
            "Табельный номер;Спец. Одежда;Дата заявки\n"
            "00123;Каска;01/01/2026\n"
        )
        with self.assertRaises(ImportRejected):
            parse_source_text(source)

    def test_header_order_is_part_of_the_contract(self):
        source = (
            "Спец. Одежда;Табельный номер;Дата заявки\n"
            "Каска;00123;01.01.2026\n"
        )
        with self.assertRaises(ImportRejected):
            parse_source_text(source)

    def test_kaska_alias_maps_to_protective_helmet(self):
        rows = [
            ("SUIT_SUMMER", "Костюм летний", "Костюмы"),
            ("SUIT_WINTER", "Костюм зимний", "Костюмы"),
            ("SUIT_SPECIAL", "Костюм специальный", "Костюмы"),
            ("SHOES_SUMMER", "Обувь летняя", "Обувь"),
            ("SHOES_WINTER", "Обувь зимняя", "Обувь"),
            ("SHOES_SPECIAL", "Обувь специальная", "Обувь"),
            ("BOOTS_RUBBER", "Сапоги резиновые", "Обувь"),
            ("VEST_SIGNAL", "Жилет сигнальный", "Сигнальная одежда"),
            ("RAINCOAT", "Плащ влагозащитный", "Влагозащитная одежда"),
            ("HEADWEAR_SUMMER", "Головной убор летний", "Головные уборы"),
            ("HEADWEAR_WINTER", "Головной убор зимний", "Головные уборы"),
            ("HELMET_PROTECTIVE", "Каска защитная", "Защита головы"),
        ]
        source = "code;name;category;validity_days;sort_order;is_active\n" + "".join(
            f"{code};{name};{category};365;{index};1\n"
            for index, (code, name, category) in enumerate(rows)
        )
        catalog = parse_catalog_text(source)
        self.assertEqual(resolve_item_code("Каска", catalog), "HELMET_PROTECTIVE")
        self.assertEqual(resolve_item_code("Каска защитная", catalog), "HELMET_PROTECTIVE")

    def test_unknown_item_name_is_rejected(self):
        rows = [
            ("HELMET_PROTECTIVE", "Каска защитная", "Защита головы"),
            ("A", "Позиция А", "Категория"),
            ("B", "Позиция Б", "Категория"),
            ("C", "Позиция В", "Категория"),
            ("D", "Позиция Г", "Категория"),
            ("E", "Позиция Д", "Категория"),
            ("F", "Позиция Е", "Категория"),
            ("G", "Позиция Ж", "Категория"),
            ("H", "Позиция З", "Категория"),
            ("I", "Позиция И", "Категория"),
            ("J", "Позиция К", "Категория"),
            ("K", "Позиция Л", "Категория"),
        ]
        source = "code;name;category;validity_days;sort_order;is_active\n" + "".join(
            f"{code};{name};{category};365;{index};1\n"
            for index, (code, name, category) in enumerate(rows)
        )
        catalog = parse_catalog_text(source)
        with self.assertRaises(ImportRejected):
            resolve_item_code("Неизвестная позиция", catalog)
