# VEQTA — технологический baseline

Дата сверки: 14.12.2026. Только стабильные совместимые версии; без beta/alpha/RC, без автоматического изменения работающего PROD. Версии прикладных зависимостей закрепляются в lock-файлах с SHA-256, UI-ресурсы — в vendor-assets.json. Доступность дистрибутивных пакетов и фактическую совместимость доказываем CI и DEV, не только номером релиза.

| Компонент | Принятый кандидат | Источник и решение |
|---|---|---|
| Django | 6.1.4 | [Security release 02.12.2026](https://www.djangoproject.com/weblog/2026/dec/02/security-releases/); обязательное обновление |
| PostgreSQL | 19.0 | [Versioning](https://www.postgresql.org/support/versioning/); уже актуален |
| Psycopg / binary | 3.3.10 | [PyPI](https://pypi.org/project/psycopg/3.3.10/); binary lock для Linux CPython 3.14 x86-64/ARM64, 3.15 x86-64; дополнительные платформы только по потребности |
| Gunicorn | 27.0.1 | [PyPI](https://pypi.org/project/gunicorn/27.0.1/) |
| asgiref / sqlparse / typing-extensions | 3.13.0 / 0.6.1 / 4.16.0 | Последние стабильные на дату сверки; сохраняем |
| Bootstrap | 5.3.9 | [Stable release](https://blog.getbootstrap.com/2026/11/11/bootstrap-5-3-9/); 6 alpha не применяется |
| HTMX | 4.0.2 | [Документация ветки 4](https://four.htmx.org/docs/); GitHub release v4.0.2 не помечен prerelease, npm использует канал next; существующая закреплённая версия сохраняется, не переключаемся на beta |
| Lucide | 1.91.0 | [Release](https://github.com/lucide-icons/lucide/releases/tag/1.91.0); шесть используемых SVG и LICENSE побайтно совпадают с 1.89.0 по blob SHA, контуры не изменены |
| Ruff | 0.17.7 | [PyPI](https://pypi.org/project/ruff/); только Linux x86-64 в текущем CI |
| Playwright | 1.66.0 (кандидат) | [PyPI](https://pypi.org/project/playwright/1.66.0/); не устанавливаем в текущем CI, вернём с браузерными сценариями и совместимыми транзитивными зависимостями |
| Python | 3.14, системная ветка Ubuntu 26.04 | [Upstream 3.15.3 / 3.14.11](https://www.python.org/doc/versions/); Django 6.1 поддерживает 3.15. Пока сохраняем штатный Python 3.14.4 и дистрибутивные обновления безопасности: Ubuntu LTS backports могут сохранять upstream номер. Переход на 3.15.3 — кандидат после проверки штатной доступности, ABI, CI и независимого DEV venv; не менять системный интерпретатор, используемый PROD, ради номера. |
| Ubuntu / Nginx / Samba / OpenSSL | Пакеты поддерживаемого дистрибутива | Инвентаризировать установленные и candidate версии до развёртывания. Не заменять системные пакеты или общий PostgreSQL/Nginx на работающем PROD без отдельной операции. |

Физическое обновление DEV выполняется только после CI и проверки фактической среды. `.python-version` и текущий серверный интерпретатор пока не изменяются. Playwright/coverage/greenlet/pyee не являются runtime-зависимостями и не устанавливаются в первом срезе. Прежний browser lock доступен в Git-истории.

CI предыдущего среза 49238352801: чистые миграции и проверка ACL прошли; итог failure из-за 11 ошибок адаптированных deploy-фикстур и 3 ошибок тестового контура (Mock без context manager, удалённый helper). Исправляем фикстуры, не ослабляем проверки. Повторный запуск должен подтвердить полный результат, включая восстановление. Статус обновлённого набора до CI: NOT TESTED.
