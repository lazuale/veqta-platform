# VEQTA — Clean Foundation

Рабочая ветка: `veqta-clean-foundation`. Новый независимый контур, не рефакторинг старой схемы. C00–C02 приняты; C03 PASS (CI №673); C04 CI PASS (#674), визуальная приёмка OPEN; C05 — операционное ядро, CI REVIEW. Не развёртывать на существующих DEV/PROD.

Действующие источники:
- [Продуктовый канон](docs/target-canon.md)
- [Семантика и дорожная карта C00–C10](docs/clean-foundation.md)
- [Физическая модель](docs/clean-data-model.md)
- [C03: запуск и приёмка](docs/clean-c03.md)
- [C04: дизайн-система](docs/clean-c04.md)
- [C05: операционное ядро](docs/clean-c05.md)

Старые код, UI, миграции, серверные скрипты и проверки сохранены в [исходной ветке](https://github.com/lazuale/veqta-platform/tree/veqta-to-be-foundation) и [снимке перед C03](https://github.com/lazuale/veqta-platform/tree/347936b437dea8188f54f44a0718eec9a2d83936). Они удалены из активного дерева чистой реализации; исторические документы не являются инструкциями по запуску нового проекта. Workwear и серверы не затронуты.

Текущий контур: Accounts (AbstractUser), Directories (пять справочников), Portal (штатный вход/выход, учётная запись и изменение пароля), Django Admin. Работы реализованы на C05; архив и запросы появятся по принятым этапам. Python и пакеты сохранены по проверяемым lock-файлам; новые зависимости не добавлены.

CI: временный локальный кластер PostgreSQL, миграции от migrator, проверки приложения от runtime, Django tests. См. `tests/postgresql_ci.sh`. Настройки намеренно допускают только `clean-ci`; реальный deployment не разрешён.
