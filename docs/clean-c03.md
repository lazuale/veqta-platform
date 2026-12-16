# C03 — Clean Django Foundation

C02 принят владельцем («Продолжаем»). Исходная ревизия 347936b437dea8188f54f44a0718eec9a2d83936. Ветка veqta-clean-foundation. C03 PASS: CI #673, 8 tests, runtime isolation PASS. Accepted revision 74c71863bf1e5cd9e53eeba904a4d0d22581421f.

## Объём

Чистая схема с нативными Django auth/admin/session/contenttypes; accounts.User (AbstractUser, без Department), пять справочников с общими полями, первоначальные миграции и миграция 12 направлений, 13 операций, 14 видов документов. Organization/Site пустые, реальные данные не подставляются. Коды стабильны при редактировании в Admin; SQL CHECK и unique. Нет Work/Document/Request/Reminder, пока нет соответствующего среза. Нет старых миграций, deploy-скриптов, тестов, стилей, vendor assets и предметного кода в активном дереве. Их источник сохранён в старой ветке. C04 выборочно вернёт нужные проверенные локальные assets, новый дизайн не наследует старый.

Минимальный Portal предоставляет настоящий штатный вход, выход POST/CSRF и страницу учётной записи. Это не визуальный референс, полноценная оболочка C04. Admin аккаунтов доступен для управления только superuser; удаления пользователей и справочников нет в Admin. Роли сотрудников и предметные permissions появятся с Work. Не добавлены WebSocket, Redis, Celery, новый RBAC и внешние пакеты. Версии не обновлялись; совместимость подтверждает текущий CI, не прежние отчёты.

## Изоляция и запуск

Только локальный disposable cluster; `tests/postgresql_ci.sh` создаёт временный каталог, запускает PostgreSQL на 127.0.0.1:55432, генерирует случайные credentials, создаёт veqta_clean_ci и test_veqta_clean_ci, выполняет миграции, тесты и проверку runtime. Нужны закреплённые Python/requirements-dev.lock, PostgreSQL tools в PATH, openssl и свободный порт. Не запускать под root. Скрипт не подключается к DEV/PROD. Контур clean-ci фиксирован в настройках, требует явные переменные, нет fallback на SQLite и нет production профиля. WSGI не принимает migration settings. Runtime не владеет БД/схемой, не может DDL, удалять пользователей/справочники или изменять django_migrations. Права заданы только для существующего среза, расширять вместе с новыми таблицами; это проверка CI, не итоговый эксплуатационный ACL.

## Критерии

Установка lock с hashes и pip check; Ruff; синтаксис shell; fresh migrate, makemigrations --check, migrate --check; Django tests на PostgreSQL, действительные seeds, CHECK/UNIQUE, вход/выход/CSRF, неактивный аккаунт и права Admin; реальный runtime вход и отказ запрещённого SQL. Не заявлять PASS до фактического CI. Тестовый контур минимальный, без браузерного/performance и старых предметных сценариев. DEV/PROD untouched; IT-SMB и D08 остаются открытыми. После C03 PASS — C04 Design System, без предметных заглушек.
