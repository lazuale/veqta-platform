# VEQTA — N05 / Code Canon v1.0

**PROJECT / OWNER REVIEW.** Нормативный проект для N08; реальные эталонные реализации принимаются только N09. A08/P01 PROVISIONAL; никаких новых runtime-файлов, зависимостей, моделей, настроек или миграций на N05. Правила обязательны после утверждения, за исключением явно открытых технических контрактов N06/N07. Это не Python-фреймворк.

## 1. DNA-01 — структура и границы

| ID | Правило | Проверка/исключение |
|---|---|---|
| CC-01 | Предметная структура A08: один activity, Accounts без изменений; 14 функциональных модулей. | N04; A14/A11 обратимые альтернативы, не параллельные реализации. |
| CC-02 | Файл имеет смысловое назначение; не дробить по количеству строк и не объединять ради минимального числа файлов. | При изменении границы — повтор GR02/GR03/CH, DEC. |
| CC-03 | `models.py` декларативен: поля, отношения, нативные constraints, простые read-only представления. | Никаких save()/delete()/signals для предметных переходов; штатные инфраструктурные hooks допустимы только без скрытой записи. |
| CC-04 | `forms` разбирает, `views` адаптирует HTTP, `access` проверяет, subject owner решает, `history` фиксирует, `queries/search` читают, `storage` работает с байтами. | Не переносить бизнес-правило в template/JS/form/model hook. |
| CC-05 | Единственная разрешённая область записи каждого физического предмета. | GR03 N04. Внутренние обусловленные эффекты вызываются только в той же success boundary. |
| CC-06 | Не вводить `services/`, `repositories/`, `base`, `utils`, общий workflow/event bus, command dispatcher, registry, UoW или CQRS-движок без отдельного доказательства. | Общая функция разрешена при одинаковой семантике и независимой ответственности. |
| CC-07 | `admin`, management commands, shell и fixtures не образуют альтернативный production writer. | Admin предметного ядра read-only или вовсе не регистрируется; пользовательские действия проходят тот же публичный OP. Мигратор отдельно; аварийное IT-администрирование не штатный процесс. |

## 2. DNA-02 — именование и представление

| ID | Правило | Пример / запрет |
|---|---|---|
| CC-08 | Python module/file/function/field — английский snake_case; class/enum — PascalCase; постоянные значения — UPPER_CASE. | `complete_work`, `performed_date`, `Work`, `WorkState`; не `process`, `handle_data`, `obj2`. |
| CC-09 | Имена следуют словарю N01/N02: work, document, request, reminder, assignment, fact. | `request` в obligations — предмет, в views `request` — HttpRequest; не смешивать `task/job/action` для Work. |
| CC-10 | Команды — глагол+предмет, читающие функции — явный предмет и форма (`work_page`, `latest_closure`, `valid_assignments`). | Не `execute`, `get_data`, `do`, `process_event`; переменная `work_id` — число, `work` — экземпляр. |
| CC-11 | `*_id`, `*_ids`, `*_date`, `*_at`, `*_count`, `is_*`, `has_*` отражают тип и семантику. | `due_date` DATE, `attention_at` aware datetime, `recorded_at` не performed_date. Не кодировать предметный номер числом. |
| CC-12 | Русский — пользовательский текст и предметная документация, английский — код/стабильные machine codes. | Сообщения переводимы через native gettext где нужно. Код ошибки не равен тексту. |
| CC-13 | PEP 8, 4 пробела, единый форматтер Ruff, double quotes если стандарт formatter, 88 символов как цель не повод ломать выражения. | Версии и точная конфигурация lock на N07, не новая зависимость сейчас; import order stdlib → third-party → local; без wildcard, импортируем модуль для ясного владельца. |
| CC-14 | Комментарии объясняют причину/инвариант, не пересказывают строку; docstring для публичных контрактов и неочевидного эффекта. | TODO только с идентификатором открытого решения и сроком этапа, не заглушка в production. Не комментировать мёртвый код. |

## 3. DNA-03/04 — функции, сигнатуры, значения и контракты

| ID | Правило | Пример / исключение |
|---|---|---|
| CC-15 | Публичная предметная команда именована по OP, принимает actor как явный доверенный аргумент, ID предмета и очищенные типизированные значения. Keyword-only для значимых необязательных входов. | `complete_work(*, actor, work_id, performed_date, result_text, original_ids, expected)` — проектный shape; `expected` уточняет N06. Не HttpRequest или dict произвольных полей. |
| CC-16 | Не передавать ID текущего actor из POST, не использовать thread-local actor/clock. | Actor из Accounts/сессии; повторное чтение актуальных прав в protected boundary. |
| CC-17 | Не передавать ORM экземпляр из формы как доказательство актуальности. Владелец получает нужную строку в собственной границе. | Form ModelChoiceField — только разобранный выбор; owner повторно проверяет. |
| CC-18 | `None` обозначает осмысленное отсутствие, empty set — пустой набор, absent — поле не меняют; пустая строка не фиктивный идентификатор. | Для формы изменений явный набор изменяемых полей либо фиксированная полная форма; не вводить универсальный PATCH sentinel при отсутствии нужды. |
| CC-19 | Результат — минимально нужное typed значение: id, идентификатор факта, changed/unchanged где имеет смысл, структурированный результат файла при частичности. | Не общий `Result(success, payload, error, ...)` для всех; нет произвольных tuples с 6 значениями. Dataclass только для реально составного результата и с обоснованием. |
| CC-20 | Нормальные и ожидаемо отклонённые исходы явно различаются. | Native PermissionDenied; именованные доменные ValidationError-коды; unexpected exception остаётся 500. Не return False/None на сбой, не bare except. |
| CC-21 | Извлекать функцию по одному смысловому правилу, общему независимому эффекту либо самостоятельной читаемой ответственности, а не ради строки/микрометрики. | `stop_active_reminders` общий эффект OP06/07/16/18/23; не `execute_operation(op_name, kwargs)`. |
| CC-22 | Public OP не вызывается другим public OP для композиции независимых commits. | Нужен scoped internal effect владельца (без собственного commit, не callable из views/forms/readers). Условные effects принимают causal fact and actor/time; защищённая граница проверена N06. |

## 4. DNA-05/06 — зависимости, ветвление и ошибки

| ID | Правило | Пример / исключение |
|---|---|---|
| CC-23 | GR02 — allowlist модульных зависимостей, GR03 — allowlist символов. | Допустимый импорт search→assignments не разрешает вызов writer. Новый edge — DEC и проверка SCC. |
| CC-24 | Плоские guard clauses и явный основной путь. Проверка метода/CSRF middleware, actor/scope/auth, input, protected recheck, confirmed retry, stale, state/business, no-op, effect, result. | Никаких вложенных `if authorized: if valid: ...` для отказов. Порядок конкретного guard зависит от семантики OP, указан в паспорте. |
| CC-25 | Guard не вызывает скрытый writer, не вычисляет весь реестр. Не переносить проверки после первого необратимого эффекта. | Файловая публикация исключение с отдельным протоколом N06: auth before I/O, protected recheck before visibility. |
| CC-26 | Ветвь различает true new occurrence, exact retry, no-op, state conflict и unknown outcome. | Same content != same fact; уже completed не значит успешный повтор. |
| CC-27 | Явный ожидаемый отказ при устаревшем существенном намерении; блокировка не заменяет stale guard. | Механизм expected/current/ABA N06. Не blanket revision или catch all. |
| CC-28 | Исключения ловятся максимально узко и только там, где их семантика понятна. | IntegrityError вне atomic: только известный constraint и доказанный conflict, остальное вверх; storage failures переводятся владельцем после различения known/unknown. |
| CC-29 | Не использовать `assert` для валидации входа/авторизации/долговечной целостности; `assert` тестового уровня допустим. | Неизвестная форма исторического payload от собственного writer — ошибка реализации, не пользовательская 400. |
| CC-30 | Список разрешённых ветвей в паспорте OP не обязан стать enum или registry в runtime. | Решения и таблицы ошибок — документация, не universal policy engine. |

## 5. DNA-07/09 — ORM, целостность, транзакции

| ID | Правило | Пример / исключение |
|---|---|---|
| CC-31 | ORM напрямую в смысловом владельце, декларативные DB constraints; сначала native `QuerySet`, `Q`, `Exists`, `Subquery`, `F`, `select_related`, `prefetch_related`. | SQL вручную только доказанный native недостаток с oracle и EXPLAIN. |
| CC-32 | Локальные CHECK/FK/UNIQUE/NOT NULL не подменяют межстрочную семантику; `save()` не запускает `full_clean()` автоматически. | Разделить shape (forms), business guard (owner), DB constraint, runtime grants. Не считать duplicate checks лишними, если уровни независимы. |
| CC-33 | `transaction.atomic` явная граница DB-операции; точный lock graph и scope N06. | Не ловить DB exception внутри сломанного atomic; не `ATOMIC_REQUESTS` как замена контракта; не держать DB lock во время долгого upload без доказательства. |
| CC-34 | Один captured aware time на группу эффектов; clock/order N06. | `timezone.now()` + `localdate(at, ZoneInfo('Europe/Moscow'))`; не импортировать dates назад в models; не читать системное время отдельно для каждого child. |
| CC-35 | Писать только изменённые разрешённые атрибуты; для одной строки явный `save(update_fields=...)` или `update()` при доказанной эквивалентности. | update/bulk_* не вызывают обычный save/сигналы; допустимы при сохранённой точной истории, проверенных affected rows и одной DB-грани. |
| CC-36 | `get_or_create`/`update_or_create` только при истинном утверждённом ключе, DB uniqueness и подходящем контракте. | Не делать уникальными SHA/номер/текст; не ignore_conflicts для потери факта. |
| CC-37 | История immutable: append только валидного конкретного FACT, physical links FK, обязательные slots; текущий смысл не переигрывается из произвольного JSON. | Сериализация typed shape, snapshot names, actor; no generic unvalidated `append(kind, payload)` from HTTP. |
| CC-38 | Работа с набором отношений точная: добавлено/убрано по authorized semantics, non-destructive history. | Не `clear` work_document; ordinary context set diff allowed only owner+history, exact identifier equality and N06 parent guard. |
| CC-39 | DB и SMB не одна транзакция. `on_commit` не durable workflow и не гарантия внешнего эффекта. | `documents/storage` proof + recovery N06; no fallback, no overwrite or blind cleanup. |
| CC-40 | Нативные migrations проверяются на фактической схеме и runtime ACL; не использовать migrations для бизнес-переходов. | Physical design P01 provisional; Django-generated names/constraints compare N07/N09. |

## 6. DNA-08 — HTTP, формы и чтение

| ID | Правило | Пример / исключение |
|---|---|---|
| CC-41 | GET read-only в предметном ядре; POST одна публичная операция. CSRF штатный, method restriction; формы bounded и explicit fields. | Auth session infra can write session; не считать это предметной записью. |
| CC-42 | Form/FormSet validates syntax/shape, allowed choices; invalid bound form сохраняет данные и ошибки; actual object scope проверяет owner. | `CharField(strip=False)` для raw identifiers + explicit nonblank validation; `absolute_max` for FormSet; no all archive selector. |
| CC-43 | Server authority, PRG после подтверждённого успеха (302 Django redirect или явно 303 по N07), ошибки не 200. | HTMX handling 400/409 explicit, full-page same contract; CSRF and authentication middleware may precede view. |
| CC-44 | Фильтры typed, scope before query, stable sort/PK, page before hydration, bounded history and explanation. | `Paginator` или keyset по профилю; max sizes N07. No invalid filter→ALL, no list(qs) before pagination. |
| CC-45 | Count/detail используют тот же predicate/grain/as_of и отдельно согласованный snapshot. | `Exists` вместо multiplying join where applicable; одинаковый момент не равен одному DB snapshot. |
| CC-46 | Search exact raw + явные типы и документированные paths, без arbitrary JSON walk, OCR и неявной транзитивности. | Stored raw not normalized; 0001!=1; normalized convenience mode needs separate proof. No projection writes on GET. |
| CC-47 | Статусы, дедлайны и полномочия вычисляются на сервере. Bootstrap/HTMX/Django Templates; desktop-only 1024×768–1920×1080; keyboard focus & reflow. | No parallel mobile views or JS business state. Escaping by templates, safe only trusted static content. |
| CC-48 | Не раскрывать filesystem path, SQL, stacktrace, sensitive metadata, permission details to unauthorized subject. | Logging structured safe identifiers/correlation, no full document contents, no credentials. FileResponse only authorized canonical original, attachment headers safe. |

## 7. DNA-10 — тестирование и review

| ID | Правило | Проверка |
|---|---|---|
| CC-49 | Тест назван по сценарию и результату (`test_complete_work_rejects_pending_request`); arrange/act/assert. | Не `test_1`, не один тест на весь CRUD без явного oracle. |
| CC-50 | Оракул из REQ/SC/INV, независимый от проверяемого predicate; фиксировать before/after state + history + allowed and forbidden effects. | SQL/Python equality compare distinct scopes, no test just mock called. |
| CC-51 | `TestCase` для обычных DB scenarios, `TransactionTestCase`/separate sessions для real locks/commit, PostgreSQL target for physical constraints. | SQLite/mock cannot prove target SQL semantics; time mocking deterministic only. |
| CC-52 | Failure injection before/after critical effects, actual rollback, retry conflict, unauthorized and stale, partial result. | Negative test checks no forbidden facts, not just status. N06–N07 define all seams. |
| CC-53 | Static checks: formatter/linter, import graph, symbol boundary, duplicate candidates, actual schema; dynamic checks: URLs/admin/commands and real effects. | AST only flags candidates; no false proof dead code or one writer. |
| CC-54 | Project budgets are evidence-based: branch depth/complexity distribution, SQL count, hydration, latency, memory, change impact. | Do not optimize LOC or McCabe by hiding necessary branches in helpers. Fixed thresholds N07. |
| CC-55 | One engineering slice, tests and evidence at exact SHA, independent review against approved Blueprint; mechanical format separate from semantic change. | No merging diagnostic branches into new application; no scope expansion without decision. |
| CC-56 | Any deviation must identify invariant, alternatives, cost, reason, review/expiry and exact decision; not automatic code exception. | Reopen upstream DEC and recompute affected graphs before N08; actual exceptions reviewed N09. |

## 8. Native-first reference matrix (project, no imports executed)

| Need | Preferred | Not sufficient alone |
|---|---|---|
| Input | Form, ModelChoiceField, FormSet | is_valid ≠ authorization/current row |
| HTTP | require_POST, require_safe/GET, CSRF, render/redirect | UI buttons ≠ rights; middleware order verified N07 |
| Auth | Django Accounts/permissions + contextual checks | `is_staff` or group alone does not grant object action |
| Physical integrity | Model constraints, FK/UniqueConstraint/CheckConstraint | cross-row and payload not automatically protected |
| DB boundary | transaction.atomic, select_for_update where approved | lock current rows ≠ all new child insertion protected; N06 |
| Query | filter/Q/Exists/Subquery, select_related, bounded prefetch | ORM alone does not guarantee efficient plan |
| History | Explicit owner append, relational references, structured values | generic JSON is not validated by DB object type |
| Paging | Paginator or keyset, stable order | offset page may shift under concurrent changes |
| Bytes | authorized FileResponse/stream and dedicated storage adapter | filesystem path not a user-provided locator, actual SMB separate |
| CI | existing stack, native Django checks/tests + real PostgreSQL | green CI not production acceptance |

Official reference URLs checked for supported APIs (Django 6.0/6.1 docs; exact project version lock remains N07): https://docs.djangoproject.com/en/6.0/topics/db/transactions/ ; https://docs.djangoproject.com/en/6.0/ref/models/querysets/ ; https://docs.djangoproject.com/en/6.0/topics/auth/default/ ; https://docs.djangoproject.com/en/6.1/ref/forms/validation/ ; https://docs.djangoproject.com/en/6.1/topics/forms/formsets/ ; https://docs.djangoproject.com/en/6.0/ref/models/instances/ .
