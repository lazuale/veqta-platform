# VEQTA — Clean Foundation

Рабочая ветка `veqta-clean-foundation`. **Действующая контрольная отметка (17.12.2026).** SF-01 — ACCEPTED AS ARCHITECTURAL BASELINE; SF-02.1 — ACCEPTED; SF-02.2 — кандидат Immutable Archive, приёмка после CI и решения владельца. Проверенная прикладная ревизия `cff8a04f0eaec270f739a631e44397975bd816a7`, [CI №714](https://github.com/lazuale/veqta-platform/actions/runs/50027299053) SUCCESS (135 тестов, 14 Runtime, 36 Chromium, 8 смешанных конкурентных сценариев; 33 таблицы PostgreSQL, 0 расхождений схемы). SF-02.3–SF-02.4, SF-03 и C09–C10 — HOLD. FUNCTIONAL FREEZE — ACTIVE с утверждённым изменением технического контракта; Production Readiness — BLOCKED; DEV и PROD — FROZEN. Исторические отметки относятся только к соответствующим ревизиям. [SF-02.2](docs/clean-foundation.md#sf-022--immutable-archive).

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
