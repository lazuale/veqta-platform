# VEQTA Platform — independent foundation

Рабочая ветка `veqta-to-be-foundation`: чистое строительство в существующей DEV-базе, действующий PROD Workwear не обновляется. Прежняя реализация Tasks/Workwear и её тесты сохранены в [Git-снимке](https://github.com/lazuale/veqta-platform/tree/f9197b90e54232ba2c50a9e7208d9adecc3f439e), не входят в новую сборку.

Текущий срез: Portal, Accounts на Django Auth, Directories (Department, Organization, Direction). Нет предметных приложений или их миграций. Не применять на действующей базе Workwear. DEV-схема должна быть переинициализирована отдельным согласованным действием после проверки кандидата.

- [Канон](docs/veqta-canon.md)
- [Дорожная карта](docs/backend-roadmap.md)
- [Генеральный проект данных](docs/data-foundation.md)
- [Целевая архитектура](docs/platform-architecture.md)
- [Reference 04 и Foundation](docs/to-be/README.md)

Python и зависимости закреплены в `.python-version`, `requirements.lock`; PostgreSQL 19. CI проверяет чистую установку, роли и восстановление в одноразовом кластере. Серверные процедуры старого выпуска приведены в Git-снимке, не являются инструкцией по миграции новой сборки. Действующие DEV-роли/конфигурация сохраняются; серверный сброс не входит в этот коммит.
