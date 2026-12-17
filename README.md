# VEQTA — Clean Foundation

Рабочая ветка `veqta-clean-foundation`. **Действующая контрольная отметка (17.12.2026).** C09.4-A — ACCEPTED в границах представленной доказательной базы; Engineering Standard v1.2, EP-01–EP-18, словарь и CQ-01–CQ-26 утверждены владельцем. C09.4-B01 — AUTHORIZED / IN PROGRESS; форматирование, AST и итоговый CI ещё не подтверждены. B02–B04, C09.4-C и C10 — HOLD. ENGINEERING SIMPLICITY FIRST, BORING ENGINEERING, NATIVE FIRST и FUNCTIONAL FREEZE — ACTIVE. Проверенная прикладная база SF: `048c8120d19f2df3f1c36c4b21bc58bb05d61eb7`, [CI №723](https://github.com/lazuale/veqta-platform/actions/runs/50043208329) SUCCESS (142 теста, 14 Runtime, 36 Chromium, 8 конкурентных сценариев, 32 таблицы, 0 расхождений). SF-03 принят как инженерное основание нормализации; предыдущие отметки относятся к историческим ревизиям. Production Readiness — BLOCKED; DEV / PROD — FROZEN. [Engineering Standard v1.2](docs/engineering-standard.md) — единый инженерный стандарт. [SF-02.4](docs/clean-foundation.md#sf-024--minimal-publication).

Действующие источники:
- [Продуктовый канон](docs/target-canon.md)
- [Семантика и дорожная карта C00–C10](docs/clean-foundation.md)
- [Физическая модель](docs/clean-data-model.md)
- [C03: запуск и приёмка](docs/clean-c03.md)
- [C04: дизайн-система](docs/clean-c04.md)
- [C05: операционное ядро](docs/clean-c05.md)
- [Операторская сверка архива](docs/operations.md)

Старые код, UI, миграции, серверные скрипты и проверки сохранены в [исходной ветке](https://github.com/lazuale/veqta-platform/tree/veqta-to-be-foundation) и [снимке перед C03](https://github.com/lazuale/veqta-platform/tree/347936b437dea8188f54f44a0718eec9a2d83936). Они удалены из активного дерева чистой реализации; исторические документы не являются инструкциями по запуску нового проекта. Workwear и серверы не затронуты.

Текущий контур: Accounts (AbstractUser), Directories (пять справочников), Portal (штатный вход/выход, учётная запись и изменение пароля), Django Admin. Работы реализованы на C05, архив и документальное завершение — на C06. Исходящие запросы, ответы и контроль сроков входят в C07.1. Дополнительные контрольные действия в карточке Work и её запросах реализованы в C07.2. Python и пакеты сохранены по проверяемым lock-файлам; новые зависимости не добавлены.

CI: временный локальный кластер PostgreSQL, миграции от migrator, проверки приложения от runtime, Django tests. См. `tests/postgresql_ci.sh`. Настройки намеренно допускают только `clean-ci`; реальный deployment не разрешён.
