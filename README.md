# VEQTA Platform

VEQTA — внутренний портал на Django и PostgreSQL. Portal отвечает за вход и навигацию. Workwear позволяет оформлять заявки на спецодежду, подбирать сотрудников из 1С, назначать СИЗ, проверять повторы и просматривать историю заявок. Складской учёт и фактическая выдача в модуль не входят.

## Быстрый старт

Нужны Git, Python 3.14 с `venv`, серверные и клиентские утилиты PostgreSQL 19. Базовые версии закреплены в `.python-version` и CI. Клонируйте проект и установите зависимости.

```bash
git clone https://github.com/lazuale/veqta-platform.git
cd veqta-platform
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
```

Далее [создайте локальный кластер PostgreSQL и запустите Django](docs/getting-started.md). Инструкция включает пример первой заявки с вымышленным сотрудником. После входа откройте [/admin/](http://127.0.0.1:8000/admin/) для настройки организаций и СИЗ и [/workwear/](http://127.0.0.1:8000/workwear/) для заявок.

Первая миграция создаёт схему Workwear. Последующие миграции закрепляют права, защищают журналы и кадровый справочник и уточняют сообщения PostgreSQL. Чистая установка применяет всю цепочку миграций. Для действующих баз предусмотрено штатное обновление. [Серверная установка](docs/deployment.md) описывает независимые DEV и PROD с Gunicorn, Nginx и systemd.

## Архитектура

[Архитектура проекта](docs/architecture.md) описывает реализованные Portal и Workwear, API и PostgreSQL. [VEQTA Foundation 1.0](docs/platform-architecture.md) задаёт целевые контракты Tasks, Documents и рабочего пространства. [Дизайн-референс](docs/workspace-ux-specification.md) показывает их пользовательские сценарии на демонстрационных данных.

## Документация

- [Организационно-функциональная модель департамента AS-IS](docs/department-process-map.md)
- [Операционные сценарии](docs/operational-flow-scenarios.md)
- [Целевая спецификация рабочего пространства](docs/workspace-ux-specification.md)

- [Локальный запуск и первый вход](docs/getting-started.md)
- [Архитектура, HTTP API и PostgreSQL](docs/architecture.md)
- [Обязательный технологический и архитектурный стандарт интерфейса](docs/ui-platform-standard.md)
- [Работа с заявками](docs/workwear.md)
- [Результат первоначальной загрузки исторических заявок](docs/historical-import.md)
- [Организации и каталог СИЗ](docs/directories.md)
- [Приём справочника 1С](docs/import-1c.md)
- [Установка, конфигурация и обновление сервера](docs/deployment.md)
- [Диагностика, резервное копирование и восстановление](docs/operations.md)
- [Команды тестирования и CI](docs/testing.md)
