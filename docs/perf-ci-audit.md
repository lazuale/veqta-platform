# PERF-CI — аудит инженерной эффективности VEQTA

Дата 15.12.2026. Прикладная база `e124364c7824d5aa9fe05ddf64de9efa691fa35b`,
CI №606 SUCCESS, 234 теста. G05-N принят владельцем. Foundation Freeze сохранён.
Настоящий документ — измерительный аудит, не разрешение на оптимизации
или промышленный допуск. Изменений в прикладных моделях, сервисах,
предметных правилах и миграциях нет.

> Текущий эксплуатационный итог — [§16](#16-perf-dev--эксплуатационная-приёмка). Разделы 1–15 сохраняют исторические профили, планы и границы решений; управляющие статусы — в [§0 roadmap](backend-roadmap.md#0-актуальная-точка-и-обязательный-порядок-продолжения-d57).

## 1. Воспроизводимость и границы

- [CI №608 / полный журнал](https://github.com/lazuale/veqta-platform/actions/runs/49590102495/job/152704806208),
  диагностическая ревизия `6396d351766535205341ebfa9d8e554ad18fb863`.
  PostgreSQL 19.0, Python 3.14.4, штатный CI 234 теста / 38,646 с,
  физические гарантии и restore PASS.
- `tests/perf_ci.py` запускается только из `tests/postgresql_release.sh`
  после штатного restore, в одноразовом кластере. Проверяются identity
  migrator, имя БД, порт, окружение DEV, путь лаборатории. Синтетические
  записи коммитятся для фактических транзакций; кластер уничтожается
  штатным trap. Не запускать на сервере.
- Воспроизведение: workflow Verify VEQTA Foundation, ручной запуск
  с perf_ci=true; штатный push без диагностики. Профили накапливаются
  по 1 тыс., 30 тыс., 100 тыс. задач и метаданных, 12 сотрудников,
  растущее число руководителей, смешанные направления, удалённые и
  закрытые задачи, 1/3 непрочитанных уведомлений у одного получателя.
  Профили намеренно сильно перекошены по получателю; не прогноз
  департаментской нагрузки. Синтетические записи создаются bulk_create,
  не изображают реальную цепочку рабочих команд; события сроков
  согласованы с текущими реквизитами. Метаданные не имеют оригиналов SMB.
- HTTP — Django Client с действующими разрешениями, шаблонами, контекстом
  и пагинатором. Время first после seed/ANALYZE, warm — медиана 3 повторов.
  SQL — execute_wrapper (включая явно исполняемые savepoints; не
  неявные BEGIN/COMMIT протокола). SQL time — сумма execute wall time,
  не только время сервера. EXPLAIN ANALYZE BUFFERS FORMAT JSON на точных
  SQL/параметрах ORM после HTTP, включая COUNT. 251 полный план в журнале
  №608, строки PERF PLAN. Все Shared Read Blocks=0: строго холодный
  кэш не моделировался; не делать выводов об I/O диска из hit blocks.
- tracemalloc — отдельный вызов HTTP, пик Python allocations, включая
  тестовый клиент и инструментацию; RSS — накопленный максимум процесса,
  не приращение одной операции. Память PostgreSQL — наблюдаемые Sort Space
  Used и temp blocks, не общий RSS сервера.
- Файлы: локальная временная ФС, 3 МиБ на оригинал, настоящий HTTP для
  регистрации/замены/группы/скачивания; сервисы для перемещений,
  штатная команда восстановления. Подменён только storage_roots
  (проверки реального CIFS нельзя воспроизвести), подсчитаны его вызовы,
  фактические hash reads, staging writes, fsync, link, path primitives.
  Ожидаемые findmnt = 4 на каждый storage_roots, а не измеренные
  сетевые запросы. Дополнительный локальный findmnt benchmark
  (20 повторов) измеряет накладные расходы процесса, не SMB.
- Метрики не являются SLA и не вводят временных порогов в CI.

## 2. Преемственность S5 и G05

S5a: 64 МиБ полный read 67 109 034 B tracemalloc против 131 510 B
при блоках 64 КиБ, одинаковый SHA. S5b: 4 findmnt на storage_roots.
S5c: 4 count → 1 условная агрегация. S5d/e: пагинация истории и связей.
[S5f](https://github.com/lazuale/veqta-platform/actions/runs/49468771860):
30 тыс. задач/документов без полноценной истории, агрегация 1,404 мс,
персональный поток 1,381 мс, общий поток 14,036 мс, Tasks 32,067 мс,
поиск Tasks 11,267 мс, Documents 23,058 мс, поиск Documents 17,206 мс.
Текущий medium: main select Tasks 26,908 мс, поиск 28,073 мс,
Documents 13,910 мс, поиск 27,038 мс; агрегация рабочего центра
1,661 мс. Сравнение ориентировочное: выборки, распределения и объём
истории отличаются, причинную регрессию из этих цифр не выводить.

G05-M (историческая база до P3): 5 предметных SQL; HTTP 9 на №596, 11 на №606 после счётчика. P3: 6 / 12, без корректного периода 4 / 10; подтверждение №624 ниже.
G05-N №606: 51 задача, 21 кандидат, 41 anchor SQL, первый 249 SQL/0,178 с,
повтор 189 SQL/0,163 с, список 9 SQL. Новый профиль измеряет масштаб.
CI №606 upload profile (локальный WSGI multipart): 100 МиБ
parse+fixture 0,298 с / регистрация 1,117 с; 250 МиБ 0,388 / 2,765 с.
Лимит+1 отвергнут без регистрации, процесс peak RSS 136040 КиБ.
S5a/G04-D.4 не повторять ради повторения; реальный SMB/HTTP proxy — DEV.

## 3. Состав данных

| Профиль | Tasks | Documents | TaskEvent | DocumentEvent | Связи | Notices до проверки | Registrations | События/связи hot Task |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| small | 1005 | 1007 | 2520 | 1311 | 1603 | 1005 | 1027 | 302/301 |
| medium | 30005 | 30007 | 69300 | 33311 | 33603 | 30074 | 30607 | 3002/1501 |
| stress | 100005 | 100007 | 233220 | 113311 | 106603 | 101168 | 102007 | 10002/1501 |

Статусы stress: cancelled=19898, completed=19900, in_progress=20155, new=19898, waiting=20154.
У каждой длинной задачи свой длинный журнал; у stress 10002 событий,
у длинного документа 10001. Глубокая страница stress — 2000-я (OFFSET 49975
для Tasks/Documents, аналогичная для уведомлений, если доступна).

## 4. HTTP

В каждой ячейке: first/warm мс; SQL; HTML bytes. Фактические значения №608.

| Маршрут | small | medium | stress |
|---|---|---|---|
| tasks | 26.245/22.957; 11; 53508 | 73.206/73.848; 11; 62027 | 138.818/135.254; 11; 62125 |
| tasks_search | 23.899/20.716; 11; 29225 | 97.584/99.355; 11; 52755 | 179.798/181.668; 11; 52137 |
| tasks_direction | 23.903/23.601; 12; 53854 | 48.66/47.523; 12; 55677 | 117.997/91.823; 12; 60886 |
| task_deep | 27.207/27.361; 11; 52395 | 135.839/138.265; 11; 55194 | 349.386/345.817; 11; 55251 |
| home | 17.836/15.511; 10; 12937 | 52.746/42.02; 10; 14549 | 89.157/84.956; 10; 16179 |
| flow | 18.518/16.249; 10; 24200 | 66.051/61.257; 10; 24751 | 132.27/137.359; 10; 24804 |
| documents | 17.664/15.036; 12; 37177 | 51.274/48.626; 12; 37265 | 104.342/104.51; 12; 37262 |
| documents_search | 16.45/16.075; 12; 20666 | 87.956/87.24; 12; 37361 | 179.528/184.711; 12; 37378 |
| doc_deep | 15.368/15.48; 12; 37440 | 60.711/63.691; 12; 37611 | 129.85/127.259; 12; 37615 |
| archive_root | 13.41/10.997; 9; 7502 | 90.196/87.391; 9; 7504 | 201.024/200.266; 9; 7506 |
| archive_leaf | 10.55/9.041; 9; 13977 | 55.823/42.04; 9; 18150 | 91.519/88.541; 9; 18153 |
| picker | 19.859/19.05; 13; 17413 | 91.13/90.749; 13; 31016 | 183.657/180.667; 13; 31041 |
| task_card | 57.797/53.399; 17; 160323 | 204.363/177.633; 15; 581649 | 263.259/269.087; 17; 583929 |
| doc_card | 18.896/15.437; 13; 28423 | 32.699/31.8; 13; 28451 | 61.713/61.321; 13; 28463 |
| summary | 15.993/14.379; 11; 20130 | 87.745/87.01; 11; 20176 | 227.981/231.119; 11; 20197 |
| notifications | 16.419/14.369; 9; 26899 | 65.133/68.343; 9; 27051 | 162.064/158.363; 9; 27074 |
| notification_deep | 14.256/14.433; 9; 26967 | 102.988/97.747; 9; 26778 | 233.665/240.868; 9; 26782 |

### Пик выделений Python, байт

| Маршрут | small | medium | stress |
|---|---:|---:|---:|
| tasks | 871150 | 908114 | 907144 |
| task_deep | 876251 | 878014 | 891936 |
| documents | 452581 | 451915 | 451397 |
| doc_deep | 453147 | 455960 | 455225 |
| archive_leaf | 161916 | 197372 | 193715 |
| task_card | 3051815 | 12708216 | 12741913 |
| doc_card | 261746 | 261992 | 261347 |
| summary | 164310 | 165114 | 165148 |
| notifications | 239339 | 239702 | 239182 |

RSS диагностического процесса: 69880 → 142764 КиБ,
накопленный максимум (включает seed/планы/HTTP). Реестры/история/уведомления
не показывают роста SQL на строку; карточка Task показывает рост HTML
160323 → 583929 B, Python peak 3051815 → 12741913 B из-за полной формы
выбора 1501 оригинала результата. Пагинация связей сама по себе не
ограничивает эту форму. Карточка Documents: около 28 КБ HTML и 0,26 МБ
Python peak при 10001 событии; пагинация работает.

## 5. PostgreSQL

Все полные планы и параметры — PERF PLAN в журнале №608.
Выдержки stress: Execution Time, логические hit blocks, temp blocks.
Actual rows у параллельных узлов — среднее на loop, не суммарное.

| Операция | мс | hit | temp read/write | План (значимый узел) |
|---|---:|---:|---|---|
| Tasks count | 18.044 | 4546 | 0/0 | Seq Scan tasks_task 96573/96475×1 |
| Tasks 25 | 54.685 | 4617 | 0/0 | Sort top-N heapsort 22.33/40198×3; Seq Scan tasks_task 32191/40198×3; Seq Scan directories_direction 12/12×3; Seq Scan directories_direction 12/12×3; Seq Scan accounts_user 30/30×3 |
| Tasks deep | 239.083 | 4629 | 3245/4560 | Sort external merge 16754.33/40198×3; Seq Scan tasks_task 32191/40198×3; Seq Scan directories_direction 12/12×3; Seq Scan directories_direction 12/12×3; Index Scan accounts_user 0.93/1×15 |
| Documents count | 12.032 | 3217 | 0/0 | Seq Scan documents_document 97304/97520×1 |
| Documents 25 | 28.889 | 3253 | 0/0 | Sort top-N heapsort 20.33/40633×3; Seq Scan documents_document 32434.67/40633×3; Seq Scan documents_documenttype 3/3×3; Seq Scan directories_direction 12/12×3 |
| Search count | 82.984 | 3220 | 0/0 | Seq Scan documents_document 97304/97520×1; Seq Scan documents_documenttype 3/3×1; Seq Scan directories_direction 12/12×1; Seq Scan directories_organization 0/1×1; Index Scan documents_documentorganization 0/50000×0 |
| Search page | 39.322 | 5729 | 1356/2804 | Sort external merge 971.67/40633×3; Seq Scan documents_document 32434.67/40633×3; Index Scan directories_direction 1/1×5; Index Scan documents_documenttype 1/1×2474; Seq Scan directories_organization 0/1×1 |
| Picker count | 86.476 | 3221 | 0/0 | Seq Scan documents_document 97304/95095×1; Seq Scan documents_documenttype 3/3×1; Seq Scan directories_direction 12/12×1; Seq Scan directories_organization 0/1×1; Index Scan documents_documentorganization 0/50000×0 |
| Root folder count | 74.315 | 3217 | 0/0 | Seq Scan documents_document 97304/96538×1 |
| Root originals count | 33.218 | 3217 | 0/0 | Seq Scan documents_document 0/4×3 |
| Root folders | 48.574 | 3293 | 0/0 | Sort quicksort 32434.67/40224×3; Seq Scan documents_document 32434.67/40224×3 |
| Leaf originals | 13.783 | 3242 | 0/0 | Sort top-N heapsort 25/1×1; Seq Scan documents_document 540.67/1×3; Seq Scan documents_documentmovement 0/1×25; Index Scan documents_documentregistration 0/1×0 |
| Historical movement | 105.961 | 486830 | 0/0 | Seq Scan tasks_task 96573/96475×1; Index Scan tasks_taskevent 0.2/1×96573 |
| Unread count | 44.632 | 79321 | 0/0 | Seq Scan tasks_taskevent 77740/97175×3; Seq Scan tasks_notification 33513/33937×3; Index Scan tasks_task 0.97/1×33513 |
| Inbox count | 62.1 | 9394 | 0/0 | Index Only Scan tasks_notification 33371/41712×3; Seq Scan tasks_taskevent 77740/97175×3; Seq Scan tasks_task 32191/40198×3 |
| Inbox page | 51.084 | 10749 | 990/1565 | Sort external merge 318/41712×3; Index Scan tasks_taskevent 74407.67/97175×3; Index Scan tasks_notification 100113/100109×3; Index Scan tasks_task 0.96/1×26 |
| Inbox deep | 136.518 | 15305 | 8452/10504 | Sort external merge 16743.33/40240×3; Index Scan tasks_taskevent 74407.67/97175×3; Index Scan tasks_notification 100113/100109×3; Seq Scan tasks_task 32191/40198×3 |
| All result choices | 12.816 | 3234 | 0/0 | Sort quicksort 1501/1467×1; Seq Scan documents_document 97304/97520×1; Index Scan tasks_taskdocument 1501/1504×1; Seq Scan documents_documentmovement 0/1×1; Index Scan documents_documentregistration 0/1×0 |
| Task history page | 0.184 | 8 | 0/0 | Index Scan tasks_taskevent 125/9655×1; Index Scan accounts_user 1/1×1; Index Scan accounts_user 0/1×1; Index Scan accounts_user 0/1×1 |
| Document history page | 0.076 | 6 | 0/0 | Index Scan documents_documentevent 125/10319×1; Index Scan accounts_user 1/1×1 |
| Pending SHA | 0.451 | 140 | 0/0 | Index Scan documents_documentregistration 0/10×1 |
| Registered SHA | 0.011 | 3 | 0/0 | Sort quicksort 0/1×1; Index Scan documents_document 0/1×1 |
| Candidate page | 30.547 | 4890 | 0/0 | Index Scan tasks_task 84/123×3 |
| Anchor source | 0.024 | 4 | 0/0 | Sort quicksort 1/1×1; Index Scan tasks_taskevent 1/1×1 |

Выводы:
- Tasks dynamic order (Case/Least/now) не поддерживается простым статическим
  индексом. Top-N ограничивает первую страницу; OFFSET 49975 обрабатывает
  50000 строк, external merge, 3245/4560 temp blocks. Не менять порядок,
  не повышать work_mem глобально. Keyset требует отдельного согласования
  навигации и проверки стабильного порядка при конкурентных изменениях.
- Поиск Documents: count 964 actual против 48784 estimated (hash join),
  низкая селективность оценок OR/contains, не доказательство FTS/trigram.
  Контекстный picker использует тот же реестр и Exists для pending.
- Историческое движение G05-M: 96573 обращений к индексу TaskEvent,
  105,961 мс и 486830 hit blocks. Пять SQL — не самостоятельный KPI:
  проверяется вариант того же Exists в WHERE отдельно.
- Корень архива: DISTINCT вычисляемого SPLIT_PART, COUNT и список
  повторяют группировку; отдельный COUNT пустого списка оригиналов
  сканирует все документы. Префикс листа raw startswith не покрыт
  lower(path) unique. Не создавать таблицу папок.
- Счётчик непрочитанных: 44,632 мс, 79321 hits на одном получателе с
  100 тыс. исторических уведомлений; 2 SQL контекстного процессора после
  проверки Django auth. Список 9 SQL, но COUNT всех и непрочитанных и
  sort страницы отдельно; объём данных влияет при постоянном SQL.
- SHA: pending 2000 кандидатов через индекс document_id NULL, 0,451 мс;
  registered SHA 0,011 мс через существующий varchar_pattern_ops.
  Текущий поиск не требует дополнительного JSON-индекса.
- Планы history page 25/125 и точечные карточки эффективны, не менять
  пагинацию S5d/e. План первичного этапа на длинной смешанной Task
  просматривает 10002 строки по task_id за 0,629 мс, оценка anchor отдельно.

### Инвентаризация индексов

58 индексов, 127336448 B в stress. Уникальные/частичные индексы предметных
гарантий не трогать. Перекрытие префиксов не является доказательством
избыточности: FK индекс может быть уже составного и иметь отдельный план.
sha256 обычный и varchar_pattern_ops по 9456 КиБ; равенство использовало
второй. Нужна проверка долговременного использования и стоимости записи,
не удалять на основании одного плана. Полный инвентарь:

| Таблица | Индекс | КиБ | Определение |
|---|---|---:|---|
| documents_archivepolicy | documents_archive_folder_ci_uq | 16 | `btree (lower((folder)::text))` |
| documents_archivepolicy | documents_archivepolicy_direction_id_key | 16 | `btree (direction_id)` |
| documents_archivepolicy | documents_archivepolicy_pkey | 16 | `btree (id)` |
| documents_document | documents_doc_path_ci_uq | 8160 | `btree (lower((relative_path)::text))` |
| documents_document | documents_document_direction_id_24ed691f | 664 | `btree (direction_id)` |
| documents_document | documents_document_document_type_id_1f88b50c | 656 | `btree (document_type_id)` |
| documents_document | documents_document_pkey | 2208 | `btree (id)` |
| documents_document | documents_document_registered_by_id_a8756499 | 656 | `btree (registered_by_id)` |
| documents_document | documents_document_replaced_by_id_key | 656 | `btree (replaced_by_id)` |
| documents_document | documents_document_sha256_9c516612 | 9456 | `btree (sha256)` |
| documents_document | documents_document_sha256_9c516612_like | 9456 | `btree (sha256 varchar_pattern_ops)` |
| documents_documentevent | documents_documentevent_actor_id_fe00510a | 736 | `btree (actor_id)` |
| documents_documentevent | documents_documentevent_document_id_10c55d86 | 2336 | `btree (document_id)` |
| documents_documentevent | documents_documentevent_pkey | 2496 | `btree (id)` |
| documents_documentevent | documents_event_registration_uq | 2208 | `btree (document_id) WHERE ((kind)::text = 'registered'::text)` |
| documents_documentmovement | documents_documentmovement_replacement_registration_id_key | 16 | `btree (replacement_registration_id)` |
| documents_documentmovement | documents_documentreclassification_actor_id_b257e28d | 16 | `btree (actor_id)` |
| documents_documentmovement | documents_documentreclassification_document_id_223ca9c6 | 16 | `btree (document_id)` |
| documents_documentmovement | documents_documentreclassification_pkey | 16 | `btree (id)` |
| documents_documentmovement | documents_reclass_document_uq | 16 | `btree (document_id) WHERE (NOT completed)` |
| documents_documentmovement | documents_reclass_target_uq | 16 | `btree (lower((target_path)::text)) WHERE (NOT completed)` |
| documents_documentorganization | documents_doc_org_uq | 3088 | `btree (document_id, organization_id)` |
| documents_documentorganization | documents_documentorganization_document_id_f33af7e3 | 2208 | `btree (document_id)` |
| documents_documentorganization | documents_documentorganization_organization_id_55ac0f8c | 656 | `btree (organization_id)` |
| documents_documentorganization | documents_documentorganization_pkey | 2208 | `btree (id)` |
| documents_documentregistration | documents_documentregistration_document_id_key | 3936 | `btree (document_id)` |
| documents_documentregistration | documents_documentregistration_pkey | 4224 | `btree (id)` |
| documents_documentregistration | documents_pending_path_ci_uq | 152 | `btree (lower((relative_path)::text)) WHERE ((abandoned_at IS NULL) AND (document_id IS NULL))` |
| documents_documenttype | documents_documenttype_code_5a642277_like | 16 | `btree (code varchar_pattern_ops)` |
| documents_documenttype | documents_documenttype_code_key | 16 | `btree (code)` |
| documents_documenttype | documents_documenttype_pkey | 16 | `btree (id)` |
| tasks_notification | tasks_notification_event_id_7b04b8ae | 2336 | `btree (event_id)` |
| tasks_notification | tasks_notification_pkey | 2392 | `btree (id)` |
| tasks_notification | tasks_notification_recipient_id_63654a4a | 728 | `btree (recipient_id)` |
| tasks_notification | tasks_notification_semantic_uq | 7680 | `btree (recipient_id, event_id, kind)` |
| tasks_task | tasks_task_additional_direction_id_c9cb26f6 | 680 | `btree (additional_direction_id)` |
| tasks_task | tasks_task_assignee_id_2c3ca866 | 712 | `btree (assignee_id)` |
| tasks_task | tasks_task_created_by_id_1345568a | 656 | `btree (created_by_id)` |
| tasks_task | tasks_task_direction_id_24bcb9bb | 664 | `btree (direction_id)` |
| tasks_task | tasks_task_pkey | 2208 | `btree (id)` |
| tasks_task | tasks_task_registration_unique | 5008 | `btree (created_by_id, registration_key)` |
| tasks_taskdocument | tasks_document_role_uq | 4432 | `btree (task_id, document_id, role)` |
| tasks_taskdocument | tasks_taskdocument_document_id_7e296197 | 2336 | `btree (document_id)` |
| tasks_taskdocument | tasks_taskdocument_pkey | 2352 | `btree (id)` |
| tasks_taskdocument | tasks_taskdocument_task_id_4025a66d | 2344 | `btree (task_id)` |
| tasks_taskdocumentregistration | tasks_taskdocumentregistration_pkey | 16 | `btree (registration_id)` |
| tasks_taskdocumentregistration | tasks_taskdocumentregistration_task_id_be168d2e | 16 | `btree (task_id)` |
| tasks_taskevent | tasks_event_command_unique | 8384 | `btree (task_id, actor_id, command_key)` |
| tasks_taskevent | tasks_event_registration_unique | 2208 | `btree (task_id) WHERE ((kind)::text = 'registered'::text)` |
| tasks_taskevent | tasks_taskevent_actor_id_20d7cf66 | 1480 | `btree (actor_id)` |
| tasks_taskevent | tasks_taskevent_next_assignee_id_740d6265 | 1632 | `btree (next_assignee_id)` |
| tasks_taskevent | tasks_taskevent_pkey | 5136 | `btree (id)` |
| tasks_taskevent | tasks_taskevent_previous_assignee_id_19317587 | 1480 | `btree (previous_assignee_id)` |
| tasks_taskevent | tasks_taskevent_task_id_bfe419b4 | 4960 | `btree (task_id)` |
| tasks_taskorganization | tasks_task_organization_unique | 3088 | `btree (task_id, organization_id)` |
| tasks_taskorganization | tasks_taskorganization_organization_id_6819487c | 656 | `btree (organization_id)` |
| tasks_taskorganization | tasks_taskorganization_pkey | 2208 | `btree (id)` |
| tasks_taskorganization | tasks_taskorganization_task_id_64daaf72 | 2208 | `btree (task_id)` |

## 6. Временная команда и оболочка

| Профиль/проход | Кандидаты | Created | Existing | SQL | ms | Task/identity/event/notification/savepoint SQL |
|---|---:|---:|---:|---:|---:|---|
| small/first | 11 | 58 | 1 | 322 | 138.49 | 13/39/37/117/116 |
| small/repeat | 11 | 0 | 59 | 148 | 89.115 | 13/39/37/59/0 |
| small/extra_manager | 11 | 11 | 59 | 192 | 124.094 | 13/39/37/81/22 |
| small/repeat_extra_manager | 11 | 0 | 70 | 159 | 100.54 | 13/39/37/70/0 |
| medium/first | 111 | 1094 | 70 | 5335 | 1678.33 | 113/389/387/2258/2188 |
| medium/repeat | 111 | 0 | 1164 | 2053 | 1410.803 | 113/389/387/1164/0 |
| stress/first | 511 | 7266 | 1164 | 34319 | 9554.815 | 515/1789/1787/15696/14532 |
| stress/repeat | 511 | 0 | 8430 | 12521 | 6564.479 | 515/1789/1787/8430/0 |

Повтор stress: 8430 SELECT существующих Notification из 12521 SQL
(67,3%); 1789 identity/permission, 1787 event, 515 task.
Добавление одного руководителя в small при 11 кандидатах: 59 → 70
existing, 148 → 159 SQL на повторе. Это контролируемое изменение
аудитории; остальные профили меняют несколько факторов одновременно.
Короткая блокировка Task и повторное чтение anchor/permissions сохраняются.
Не исключать уже доставленные задачи из списка кандидатов по одному
признаку версии или времени: смена ответственного, эскалация и promotion
требуют актуального факта. Групповое чтение ключей одного обязательства —
кандидат без изменения модели; отсутствующие факты всё равно UNIQUE и
get_or_create под lock, не bulk_create с потерей ошибок.

| Профиль | SQL context | ms | Unread | Duplicate check SQL/ms |
|---|---:|---:|---:|---|
| small | 2 | 3.217 | 323 | 3/1.19 |
| medium | 2 | 18.163 | 9688 | 3/2.082 |
| stress | 2 | 45.016 | 32368 | 3/3.043 |

## 7. Локальный файловый контур

3 МиБ на оригинал (замена: старый и новый по 3 МиБ, batch: 2 оригинала).
Upload passes — полные проходы по уже разобранному UploadedFile,
каждый хешируется (предварительный digest и staging digest).
Full hash reads — фактические чтения файла с hashlib.file_digest.
Staging writes — записи полного нового оригинала; link — метаданные,
не вторая копия байтов. Сумма SHA = upload passes + full hash reads
(кроме неподписанных GET; иных хешей не измеряли). fsync — фактические
вызовы, включая file fsync и синхронизацию каталогов.

| Сценарий | ms | SQL | Upload passes | Full hash reads | Staging writes | fsync | link | Path checks* | Roots | Expected findmnt |
|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| register | 58.679 | 83 | 2 | 3 | 1 | 7 | 1 | 11/2 | 3 | 12 |
| register_retry | 17.125 | 16 | 1 | 0 | 0 | 0 | 0 | 1/1 | 2 | 8 |
| linked_register | 57.518 | 99 | 2 | 3 | 1 | 7 | 1 | 11/2 | 3 | 12 |
| batch_two | 122.658 | 183 | 4 | 6 | 2 | 18 | 2 | 27/4 | 6 | 24 |
| replace | 77.415 | 133 | 2 | 7 | 1 | 9 | 2 | 15/6 | 3 | 12 |
| reclassify | 26.768 | 77 | 0 | 3 | 0 | 6 | 1 | 9/4 | 2 | 8 |
| deleted | 23.893 | 73 | 0 | 3 | 0 | 2 | 1 | 7/4 | 2 | 8 |
| restored | 25.722 | 76 | 0 | 3 | 0 | 6 | 1 | 12/4 | 2 | 8 |
| download | 3.885 | 5 | 0 | 0 | 0 | 0 | 0 | 1/1 | 1 | 4 |
| interrupted_registration | 56.571 | 86 | 2 | 3 | 1 | 7 | 1 | 9/0 | 3 | 12 |
| operator_resume | 12.427 | 32 | 0 | 2 | 0 | 1 | 1 | 5/2 | 1 | 4 |
| operator_repeat | 4.471 | 5 | 0 | 1 | 0 | 0 | 0 | 2/2 | 1 | 4 |

* Path checks — только вызовы _directory/archive_path_if_parent_exists;
не все syscalls и не включая внутренние проверки подменённого storage_roots.
Локальный findmnt: медиана 1.239 мс (20 вызовов).
Скачивание 3 МиБ: открытие 3,885 мс / поток 0,494 мс; нет полного
SHA-прохода при штатном download, есть проверка пути, regular file,
fstat size и открытый дескриптор до снятия lock. Не менять принятый
контракт; preview проверяет формат ограниченным чтением.

### F-09 и необходимые гарантии

Новая самостоятельная/связанная регистрация: 2 локальных чтения входа,
1 staging write, 3 полных чтения для SHA (_staged_key, staging перед
link, архив после link). Они проверяют разные границы (подтверждение
намерения, публикация, доступность по конечному пути). Не удалять.
Замена: 7 чтений SHA для старого/нового оригинала, проверка после
COMMIT и перед очисткой; это отдельные факты, а не семь одинаковых
копирований. Переклассификация/удаление/восстановление: 3 SHA —
источник, опубликованный путь, подтверждение целевого пути перед
очисткой. Повтор оператора обязан проверить существующий оригинал.
Hardlink/unlink и fsync защищают физическую публикацию/устойчивость;
ошибка после COMMIT не должна терять последний экземпляр.

F-09: 3 storage_roots → 12 ожидаемых findmnt на успешный HTTP оригинал;
группа из 2 → 24, для 20 аналогичных позиций 240 (экстраполяция по
коду, не замер 20). Около 0,30 с только локальной процессной стоимости
по медиане findmnt, не CIFS. Каждый storage_roots проверяет mount/root/
archive/staging, тип FS, device, доступность. Повторные проверки
пересекают разные транзакционные фазы; кэш между запросами и слепое
удаление проверок недопустимы. Сначала реальный DEV/F-09:
измерить вызовы процесса и метаданные, доказать эквивалентность
потенциального объединения mount-table проверки внутри одной фазы.
Сетевые SMB операции не измерялись: hardlink/unlink/stat/fsync,
чтение/запись могут вызвать запросы к серверу или быть обслужены
кэшем CIFS. findmnt сам читает mount table, не является SMB RPC.

## 8. Адресные A/B-пробы

[CI №609](https://github.com/lazuale/veqta-platform/actions/runs/49591267321/job/152709011376),
ревизия `a11633283dd2b631f330d13ba5e18a2b4c2d5158`, SUCCESS,
234 теста / 49,697 с, 290 полных планов. Все альтернативы только в
диагностике; DDL в откатываемой транзакции, после каждого опыта
проверено отсутствие perf_probe_* индексов.

### Notifications, повтор без новых уведомлений

Один и тот же stress, 511 кандидатов, 8430 существующих фактов, 766
обязательств. Под блокировкой Task сохраняются актуальные получатели,
anchor, дедупликация. Проба заменяет только индивидуальные чтения
уже существующих Notification одним SELECT на обязательство.
Она read-only: проверяет полный набор адресатов и отсутствие promotion,
не реализует вставку/обновление и не является готовым production-кодом.

| Вариант | SQL | Notification SQL | Wall ms | SQL execute ms |
|---|---:|---:|---:|---:|
| Штатный | 12521 | 8430 | 10539,246 | 3330,787 |
| Batch-read probe | 4857 | 766 | 6060,340 | 1891,991 |

- SQL −61,2%, время −42,5%; counts совпали, новых записей 0.
- Два одновременных повтора small, 11 кандидатов, 70 existing каждый:
  160 SQL на worker, 283,322/264,947 мс, общее 285,750 мс, создано 0.
  Это реальная конкуренция двух соединений, не нагрузочный SLA.
- №608 и №609: stress repeat 6564/10589 мс при одинаковых 12521 SQL;
  wall time зависит от runner, не сравнивать разные CI как A/B.

### Anchor — подтверждённая проблема плана

Под lock на конкретной Task два SQL, медиана пяти повторов:

| Профиль | Long events / ms | Сравнительная ранняя задача events / ms |
|---|---|---|
| small | 302 / 1,940 | 2 / 1,567 |
| medium | 3002 / 9,304 | 302 / 9,192 |
| stress | 10002 / 20,080 | 302 / 25,845 |

На stress source query ORDER BY id DESC LIMIT 1 использует обратный
скан глобального PK, фильтрует 163919/233197 чужих/неподходящих событий
(17,225/23,694 мс, 4811/6855 hits). Причина не только длина истории
задачи: ранняя регистрация и рост глобального журнала делают план
дорогим. Второй запрос REOPENED использует task_id, 0,899/0,051 мс.
Нужна отдельная адресная A/B-проба ограниченного индекса (task_id,id DESC)
или более селективного частичного индекса на события-основания;
не добавлять его на основании одного плана. Тестировать WAITING/REOPENED
и старые события, не вводить дубли реквизитов.

### Исторический агрегат

Тот же утверждённый предикат completed_filter (Exists), вынесенный
в WHERE отдельного count, и отдельный registered_filter count.
Данные одинаковы: поступило 16108, завершалось 19214.

| Состав | Execution Time (EXPLAIN), ms | hits |
|---|---:|---:|
| Старый movement, 1 SQL | 155,778 | 486833 |
| Раздельный registered, 1 SQL | 11,560 | 4546 |
| Раздельный completed, 1 SQL | 30,567 | 8500 |
| Раздельный movement, сумма | 42,127 | 13046 |

Сокращение server time 73,0%, hit blocks 97,3%; 96573 loops исчезают,
план использует скан Task/Event и join. Полный исходный summary 5 SQL
231,462 мс; альтернативные только два count 43,677 мс. Это разные
объёмы работы, не сравнивать эти wall time напрямую. Полная сводка
станет 6 SQL вместо 5; критерий — одинаковые значения/фильтры и
измеренный выигрыш полного HTTP. Два запроса движения не гарантируют
единый statement snapshot в условиях конкурентных изменений,
это необходимо явно согласовать; не вводить длинную транзакцию без
необходимости.

### Пробные индексы (без миграций)

| Проба | Warm ms до → после | SQL | Значимый план до → после |
|---|---|---:|---|
| unread (recipient_id,event_id) WHERE read_at IS NULL, heavy | 59,603 → 68,990 | 2 | count 58,912 → 71,813 ms; ухудшение |
| тот же unread, light | 4,525 → 4,083 | 2 | 0,179 → 0,145 ms; новый индекс не выбран |
| Notification(recipient_id,created_at DESC,id DESC), выборка 25 | 77,052 → 5,441 | 2 | 76,242 → 0,103 ms; 11297 → 137 hits |
| Document(registered_at DESC,id DESC) WHERE NOT is_deleted, полный HTTP | 122,770 → 83,665 | 12 | select 43,306 → 0,144 ms; 3253 → 29 hits |
| Document(relative_path varchar_pattern_ops) WHERE NOT is_deleted, leaf HTTP | 106,794 → 78,491 | 9 | leaf select 13,454 → 4,574 ms; folder count 12,329 → 1,549 |

Пробные значения/доступные результаты совпали. Unread partial index
отклонить (нет доказанного выигрыша). Индекс порядка Notification —
сильный кандидат, устраняет сортировку и позволяет ранний LIMIT;
не ускоряет COUNT автоматически. Индекс порядка Document — кандидат
после проверки эффекта на типичных фильтрах и стоимости записи.
Префиксный индекс помогает листу, не корню: не заменяет уникальность
lower(path). Для каждого положительного кандидата отдельно измерить
write overhead/размер и убедиться в отсутствии ACL/restore drift.
Ни один индекс не остался в прикладной схеме.

## 9. Классификация и приоритеты

| Приоритет / класс | Источник и воспроизведение | Минимальное решение, риск и критерий |
|---|---|---|
| P1 — доказанная неэффективность | notification_times.deliver_time: stress repeat 8430 point reads, 12521 SQL | Один SELECT существующих ключей на обязательство под Task lock; сохранить get_or_create для отсутствующих, promotion/read_at, explicit permissions и UNIQUE. Цель близка к доказанным 4857 SQL без новых записей; полные тесты первого запуска, конкуренции, восстановления. Риск средний. |
| P2 — дефект масштабирования плана | notification_times.due_anchor: PK reverse scan до 233197 отфильтрованных событий | Измерить candidate index task_id/id или частичный событийный индекс, реальные планы для WAITING и REOPENED; принять только при устранении глобального прохода и снижении buffers/time с неизменным anchor. Риск низкий/средний, DDL и стоимость записи проверять. |
| P3 — доказанная неэффективность | queries.management_summary: коррелированный Exists 96573 loops | Раздельные count с теми же предикатами; 6 SQL вместо 5, согласовать statement snapshot; доказать равенство исторического движения/дриллдаунов и полный HTTP до/после. Риск средний. |
| P4 — дефект ресурсной ограниченности | tasks/views.result_choices: 1501 option, 584 KB HTML, 12,74 MB Python peak | Ограничить материализацию выбора оригиналов нативным поиском/пагинацией, не теряя выбор с других страниц и существующие проверки точных ID. Цель размер HTML и память не растут линейно с числом связей. Требует согласования UX/предметного сценария, без G06 редизайна. |
| P5 — доказанная возможность | Notification order, проба 77,052 → 5,441 мс | Проверить составной индекс recipient/created_at/id, миграция/ACL/restore и запись, первая и глубокая страница. Не обещать ускорение счётчика. |
| P6 — доказанная возможность | Documents order 122,770 → 83,665; archive leaf 106,794 → 78,491 мс | Отдельно проверить два независимых индекса на представительных фильтрах, прирост размера и write cost; не принимать автоматически пакетом. |
| DEV — общая оболочка | notification_context: heavy 45–60 мс, light 4,5 мс, 2 SQL на страницу | Измерить реальную кардинальность/прочтение; не добавлять unread index из неудачной пробы, не вводить кэш или отдельный счётчик; оптимизировать лишь при доказанной необходимости. |
| DEV — F-09 | 12 ожидаемых findmnt на регистрацию, 24 на два файла | Измерить CIFS, разделить subprocess и metadata/network time, доказать эквивалентность локального объединения проверок; не кэшировать между операциями. |
| Допустимые издержки / UX | OFFSET Tasks и inbox, external merge, exact count; поиск contains, archive root group | Не менять семантику реестра; keyset, FTS/trigram, иной порядок и отказ от точных страниц — только по реальной нагрузке и согласованию. |
| Необоснованное предположение | Перекрывающиеся индексы, SHA проверки, fsync | Нет доказательства избыточности гарантий или индекса по одному plan. Оставить. |

Функциональных нарушений целостности в проверенных сценариях не выявлено;
два дефекта именно ресурсного масштабирования (anchor и форма результата).
Порядок P1–P6 — предложение владельцу, не разрешение на реализацию.
Сначала P1 и отдельная проба P2, затем измерения полного прохода.
Не смешивать независимые изменения. Не менять предметные контракты,
не вводить кеши, брокеры, фоновые подсистемы, FTS/trigram и глобальные
настройки PG по результату искусственного stress.

## 10. PERF-DEV (отдельное согласование)

1. Сверить фактический SHA и изоляцию DEV, версии PG/Python, CPU/RAM,
   параметры PostgreSQL (shared_buffers/work_mem), реальный объём и
   распределения задач, событий, оригиналов, уведомлений и прав.
   PROD не менять, исходные документы/личные сведения не выгружать.
2. Согласованный малый синтетический профиль в DEV: реальные GET
   через HTTPS/proxy/Gunicorn, обычные аналитик/ведущий/руководитель,
   первая/глубокая страницы, 2–4 параллельных пользователя. Измерять
   p50/p95 на повторениях, время SQL, RSS worker, размеры ответов,
   pg_stat_activity и wait events без изменения глобальных настроек.
3. Отдельно реальный SMB/CIFS: безопасные тестовые оригиналы 1/10/100 МиБ,
   группа 250 МиБ и 20 позиций, скачивание параллельно с регистрацией,
   SHA, fsync/link/stat/путь, число и длительность findmnt (F-09),
   сопоставить с локальным CI. Фактические CIFS метрики — через IT при
   разрешении, не считать системные вызовы сетевыми запросами.
4. Повторы и конкурентность: временная команда с двумя процессами
   без активации постоянного timer до допуска, изменения задачи в
   пределах штатных команд, rollback/операторское восстановление,
   целостность оригинала после сбоя. Отказ SMB только с согласованной
   инфраструктурной процедурой; IT-SMB отдельно.
5. Зафиксировать реальные профили до/после принятых оптимизаций,
   проверить backup/restore БД отдельно от оригиналов. Не выставлять
   SLA до данных, не выдавать DEV за промышленный PASS.
6. Только затем BACKEND-GATE и G06. PDF D08, лимиты DEV и IT-SMB OPEN.

## 11. Выход

Foundation Freeze сохранён. Код приложения не изменён. Оптимизации,
индексы и G06 не начинать до решения владельца. Полные планы остаются
в журналах диагностических CI; этот документ сохраняет измеренные
сводки, воспроизведение и границы интерпретации.

## 12. PERF-P1 — реализация и приёмка

Владелец принял PERF-CI на `969e542dd48ec1a18f86e89d52f06ae465740ecb`,
CI №610 SUCCESS, и разрешил исключительно P1. Исторические результаты
разделов 1–11 сохранены. P2–P6 HOLD. Foundation Freeze сохранён.

Прикладная ревизия `1592eb7e0674f3599631448874a1baa879f47b71`,
[CI №612](https://github.com/lazuale/veqta-platform/actions/runs/49595609027/job/152724623559)
SUCCESS, 238 тестов / 55,543 с. №611 остановился на Ruff SIM117 в новом
тесте отката; исправлен только тест. В приложении изменён один файл,
`tasks/notification_times.py`, только deliver_time (+13/-4, net +9).
Один запрос по event/kind/recipient__in, только pk, recipient_id,
management_only, без сортировки. get_or_create только для отсутствующих
ключей; promotion UPDATE только management_only, read_at неизменен.
Остальные функции файла побайтно совпадают с базой. Модели, миграции,
индексы, ACL, anchor, блокировки, файловый контур не изменены.

### Сравнение реальных функций

`tests/perf_ci.py` сохраняет точный текст исходного deliver_time
(отличается только имя) и вызывает его и актуальную прикладную функцию
через тот же sync_time_notifications. Не прежняя read-only имитация.
Профиль воспроизводит №609: 100005 задач, 233220 TaskEvent, 511
кандидатов, 8430 актуальных ключей, 766 обязательств.
First: только в защищённой одноразовой БД migrator после restore,
в откатываемой транзакции убраны временные факты для обоих вариантов.
Mixed: исходные 1165 временных фактов, из них 1164 актуальны.
Оба варианта first/mixed запускаются с одинаковой дополнительной
транзакционной глубиной и откатываются (1022 дополнительных
savepoint SQL на вариант относительно обычного прохода).
Repeat: обычные транзакции Task, без внешнего atomic.
Сравниваются все временные факты по семантическому ключу, management_only,
created_at, read_at, все шесть counters; идентификаторы новых строк
не сравниваются, поскольку PostgreSQL sequences не откатываются.
Проверено также восстановление исходного состояния после каждого отката.

| Стадия | created / existing | SQL до → после | Wall ms до → после | SQL execute ms до → после |
|---|---|---|---|---|
| First | 8430 / 0 | 38833 → 39599 | 12424,153 → 12736,815 | 5321,135 → 5379,632 |
| Mixed | 7266 / 1164 | 35341 → 34943 | 11866,117 → 12265,695 | 4996,071 → 5193,620 |
| Repeat | 0 / 8430 | 12521 → 4857 | 8191,673 → 4700,639 | 2778,510 → 1563,734 |

First: +766 SQL (+2,0%), сознательная цена пакетного предварительного
чтения при отсутствии ключей. Mixed: −398 SQL (−1,1%), время в этом
прогоне выросло; ускорение первоначальной доставки не заявляется.
Repeat: −7664 SQL (−61,2%), wall −42,6%, SQL execute −43,7%.
Совпадение состояния и counters подтверждено PERF P1_EQUAL для всех
трёх стадий. promoted=skipped=inconsistent=0 в стрессовом A/B;
promotion отдельно проверен предметными/конкурентными тестами.
Обычный mixed после проб: 33921 SQL / 14,262 с; обычный repeat:
4857 SQL / 4,871 с. Время разных runner не является A/B.

| Категория SQL repeat | До | После |
|---|---:|---:|
| Notification | 8430 | 766 |
| Task | 515 | 515 |
| Identity/permission | 1789 | 1789 |
| Event | 1787 | 1787 |
| Всего | 12521 | 4857 |

Профиль 11 кандидатов: repeat 105 SQL; после добавления руководителя
70 существующих фактов — также 105 SQL (ранее 159). Два конкурентных
повтора: 106 SQL на worker, 0 created, 70 existing каждый, wall 174,508 мс.
Профиль 111 кандидатов: repeat 1055 SQL вместо 2053 ранее.
G05-N профиль 21 кандидат (20 одиночных доставок и одна несогласованная
история): first 269 SQL, repeat 189 SQL, anchor 41 SQL. При одном
получателе пакетный SELECT заменяет одиночный, сокращения повторных
SQL нет; первый проход +20 SQL. Это ожидаемый компромисс.

### Регрессии и границы

Добавлено четыре теста: mixed с изменением аудитории/отзывом прав и
одним SELECT на повтор; точная область event/kind/recipient и пустая
аудитория; rollback promotion и вставки при позднем сбое; два
конкурентных mixed прохода с единственной вставкой и promotion,
сохранением read_at. Штатные тесты G05-N (в том числе superuser,
дедупликация, атомарность), Runtime/изоляция, backup/restore и drift PASS.
Не ослаблены физические запреты удаления и идентичности: сброс фактов
применяется только диагностическим migrator в откатываемой лаборатории.

Диагностика опциональна: workflow_dispatch perf_p1=true (только P1
и общая подготовка fixtures); perf_ci=true — полный профиль.
При обычном push диагностика отключена. P1 представлен на отдельную
приёмку; P2–P6, PERF-DEV, G06 не начаты. Сервер не развёртывался,
остаточные расходы 1787 event SQL и 1789 identity/permission SQL не
оптимизируются в этом срезе. Реальное время и нагрузка требуют DEV.

## 13. PERF-P2 — адресная оптимизация событий-оснований

Владелец принял P1 на `8e5ff117b2fe7f2a05008e7c29e1141f2fb5df36`,
CI №613 SUCCESS, 238 тестов за 43,721 с; разрешён только P2.
Foundation Freeze сохраняется. P3–P6, DEV и G06 не начаты.

### Метод и выбор

Профили P1 (1005/30005/100005 задач) сохранены, добавлены 300/3000/10000
комментариев к отдельной WAITING-задаче и по одному доказанному ASSIGNED
для поиска постановщика. Глобальная история 2821/72602/246523 событий;
длинная задача 303/3003/10003 события, старая 303; длинная WAITING
302/3002/10002, старая WAITING 302. В stress 511 кандидатов, 766
обязательств, 8430 адресных ключей, как P1. Истории синтетические,
не прогноз рабочего объёма. Все сравнения внутри одного runner;
EXPLAIN ANALYZE BUFFERS FORMAT JSON на фактических SQL и параметрах
ORM, без отключения альтернативных планов. Медиана трёх прогретых
вызовов; первый отдельно в PERF P2_READ. Strict cold cache не проверялся.
У всех указанных планов shared read blocks=0. Индексы пробовались
по одному, DDL откачен; сохранение исходной схемы проверялось.

- [№614](https://github.com/lazuale/veqta-platform/actions/runs/49601337770)
  SUCCESS, 238 тестов: простой (task_id,id) на stress улучшает планы,
  на medium остаются глобальный PK (69780 отброшенных строк) и
  Seq Scan (72602 строки) для проверки выхода. Не принят.
- [№615](https://github.com/lazuale/veqta-platform/actions/runs/49602537918)
  239 штатных тестов и измерения завершены; диагностическая приёмка
  остановилась на pending deferred FK triggers перед пробным DDL.
  Частичный индекс без явного фильтра не принят: stress wait_latest
  173919 отфильтрованных строк глобального PK, medium тоже глобальный
  проход. Исправление лаборатории SET CONSTRAINTS ALL IMMEDIATE после
  создания независимых семантических fixtures, не ослабление FK.
- №616: 239 тестов PASS, диагностический TypeError при выводе поля kind;
  исправлено имя метрики event_kind.
- [№617](https://github.com/lazuale/veqta-platform/actions/runs/49604408637/job/152756240862)
  SUCCESS, 239 тестов за 34,764 с. 270 полных планов; явный фильтр
  с тем же множеством kind устраняет глобальные проходы на medium/stress.
  Проба добавления верхней границы pk__lte=latest.pk не дала
  необходимости в ещё одном предикате. Выбран вариант filtered.
- №618: синтаксическая ошибка добавленной shell-проверки; исправлена.
  №619: 239 тестов, миграция и Runtime PASS, буквальная проверка
  pg_get_indexdef обнаружила эквивалентное представление после restore.
- [№620](https://github.com/lazuale/veqta-platform/actions/runs/49606096600/job/152762332356)
  SUCCESS, 239 тестов за 51,317 с, ревизия
  `257ea3d2c39bdf5549a7a9512af590ad7e4a3307`. Фактически мигрированный
  и восстановленный индекс, точный исходный код P1 против текущих
  функций, все семантические ключи, Runtime/restore/drift PASS.

Выбран один partial B-tree `tasks_event_anchor_idx` на (task_id,id),
WHERE kind IN (registered,edited,reopened,waiting,resumed,completed,
cancelled,assigned). Общий TASK_EVENT_LOOKUP_KINDS для Meta.indexes
и явного ограничения событий в due_anchor/wait_anchor. Не изменены
предметные Q, сравнение срока/ожидания, REOPENED, порядок -pk, exits,
блокировки, P1 deliver_time, ACL, UNIQUE и существующие индексы.
Миграция 0013_taskevent_anchor_index — штатный AddIndex, без переписи
применённых миграций. История и поиск issuer вне anchor не изменены.
Обычный AddIndex блокирует конкурирующие записи на период построения;
эксплуатационная миграция требует окна DEV, время CI не SLA.

### Матрица кандидатов №617 (медиана вызова функции, мс)

base — P1; composite — полный (task_id,id); relevant — partial без
фильтра; filtered — partial + явный ORM-фильтр; bounded — тот же
фильтр + верхняя граница exit. Последний отвергнут как ненужный.

| Профиль / операция | base | composite | relevant | filtered | bounded |
|---|---:|---:|---:|---:|---:|
| small/due_long | 0,975 | 1,236 | 1,285 | 1,190 | 1,339 |
| small/due_old | 1,205 | 1,220 | 1,275 | 1,375 | 1,330 |
| small/wait_long | 2,109 | 2,155 | 2,246 | 1,868 | 2,176 |
| small/wait_old | 2,114 | 2,146 | 2,228 | 2,160 | 2,270 |
| medium/due_long | 4,622 | 4,722 | 1,238 | 0,933 | 0,923 |
| medium/due_old | 4,846 | 0,861 | 1,101 | 0,944 | 0,944 |
| medium/wait_long | 11,632 | 4,211 | 8,152 | 1,666 | 1,615 |
| medium/wait_old | 5,743 | 1,537 | 5,973 | 1,680 | 1,664 |
| stress/due_long | 11,757 | 2,279 | 0,846 | 1,183 | 1,480 |
| stress/due_old | 15,656 | 0,916 | 0,815 | 0,920 | 1,250 |
| stress/wait_long | 22,564 | 4,056 | 12,498 | 1,557 | 2,122 |
| stress/wait_old | 1,523 | 1,589 | 2,149 | 1,529 | 2,100 |

### Размер и построение

Свежие пробные индексы №617; фактический установленный partial после
постепенной загрузки в №620 больше свежего (не REINDEX, не отдельный
постоянный индекс). Время построения одного пробного индекса включает
выполнение CREATE INDEX, не эксплуатационную блокировку.

| Профиль | Полный: bytes / build ms | Частичный: bytes / build ms | Фактический partial №620 bytes |
|---|---:|---:|---:|
| small | 106496 / 1,190 | 57344 / 0,980 | 73728 |
| medium | 2318336 / 13,157 | 1146880 / 10,096 | 1777664 |
| stress | 7798784 / 42,168 | 3801088 / 66,947 | 5840896 |

Исходные семь индексов (не удалены):

| Имя | Определение |
|---|---|
| tasks_event_command_unique | `btree (task_id, actor_id, command_key)` |
| tasks_event_registration_unique | `btree (task_id) WHERE ((kind)::text = 'registered'::text)` |
| tasks_taskevent_actor_id_20d7cf66 | `btree (actor_id)` |
| tasks_taskevent_next_assignee_id_740d6265 | `btree (next_assignee_id)` |
| tasks_taskevent_pkey | `btree (id)` |
| tasks_taskevent_previous_assignee_id_19317587 | `btree (previous_assignee_id)` |
| tasks_taskevent_task_id_bfe419b4 | `btree (task_id)` |

### Фактическое сравнение P1 и P2 №620

Старые due_anchor/wait_anchor сохранены в диагностике дословно (только
имена отличаются). base удаляет только новый индекс в откатываемой
транзакции и использует старые функции; composite — пробный полный
индекс и старые функции; relevant — действующий мигрированный partial
и импорт текущих функций. Все планы и исходные параметры в журнале
№620, PERF PLAN. Совпадение точных результатов P2_EQUAL.

| Профиль / операция | base, ms | composite, ms | P2, ms |
|---|---:|---:|---:|
| small/due_long | 2,087 | 2,078 | 2,326 |
| small/due_old | 2,053 | 2,097 | 2,319 |
| small/wait_long | 3,610 | 3,657 | 3,621 |
| small/wait_old | 3,620 | 3,642 | 3,621 |
| small/history_0 | 2,479 | 2,547 | 2,533 |
| small/history_250 | 2,827 | 2,737 | 2,753 |
| small/history_old_count | 0,596 | 0,577 | 0,582 |
| small/history_old_0 | 2,901 | 2,486 | 2,504 |
| small/issuer | 0,957 | 0,875 | 0,916 |
| small/issuer_old | 0,955 | 1,136 | 0,972 |
| medium/due_long | 9,138 | 9,035 | 2,114 |
| medium/due_old | 8,906 | 1,685 | 1,845 |
| medium/wait_long | 21,230 | 8,181 | 3,041 |
| medium/wait_old | 10,606 | 3,016 | 3,071 |
| medium/history_0 | 2,783 | 2,655 | 2,646 |
| medium/history_250 | 2,848 | 3,207 | 2,863 |
| medium/history_old_count | 0,548 | 0,591 | 0,542 |
| medium/history_old_0 | 9,496 | 2,854 | 9,374 |
| medium/issuer | 1,294 | 1,187 | 1,357 |
| medium/issuer_old | 0,840 | 0,956 | 0,886 |
| stress/due_long | 21,160 | 3,810 | 1,964 |
| stress/due_old | 27,233 | 1,832 | 1,929 |
| stress/wait_long | 41,674 | 7,962 | 3,097 |
| stress/wait_old | 3,331 | 3,255 | 3,351 |
| stress/history_0 | 2,741 | 2,748 | 2,635 |
| stress/history_250 | 2,953 | 2,969 | 2,794 |
| stress/history_old_count | 0,565 | 0,574 | 0,552 |
| stress/history_old_0 | 2,874 | 2,627 | 2,882 |
| stress/issuer | 1,707 | 1,716 | 2,430 |
| stress/issuer_old | 0,891 | 0,869 | 0,802 |

#### Все пять запросов anchor — фактические планы №620

Ячейка: server ms; actual/estimated/removed строк узла TaskEvent;
shared hit/read blocks корневого плана; тип доступа к TaskEvent.
Для bitmap указывается heap и фактический bitmap index, если есть.
Планы без отключения Seq Scan/PK. Полный SQL и параметры — журнал.

| Профиль / маршрут / номер SQL (0-based) | P1 | Composite | P2 |
|---|---|---|---|
| small/due_long/0 | 0,325; 1/108/2798; 79/0; Index Scan PK | 0,301; 1/108/2798; 86/0; Index Scan PK | 0,375; 1/63/2798; 92/0; Index Scan PK |
| small/due_long/1 | 0,048; 0/1/303; 10/0; Bitmap Heap Scan task_id | 0,049; 0/1/303; 15/0; Bitmap Heap Scan task_id | 0,022; 0/1/1; 3/0; Bitmap Heap Scan partial |
| small/due_old/0 | 0,295; 1/108/2798; 79/0; Index Scan PK | 0,302; 1/108/2798; 86/0; Index Scan PK | 0,316; 1/63/2798; 92/0; Index Scan PK |
| small/due_old/1 | 0,048; 0/1/303; 10/0; Bitmap Heap Scan task_id | 0,048; 0/1/303; 15/0; Bitmap Heap Scan task_id | 0,026; 0/1/1; 3/0; Bitmap Heap Scan partial |
| small/wait_long/0 | 0,317; 1/22/2797; 79/0; Index Scan PK | 0,322; 1/22/2797; 86/0; Index Scan PK | 0,338; 1/13/2797; 92/0; Index Scan PK |
| small/wait_long/1 | 0,068; 1/1/301; 9/0; Bitmap Heap Scan task_id | 0,074; 1/1/301; 10/0; Bitmap Heap Scan composite | 0,032; 1/1/0; 3/0; Bitmap Heap Scan partial |
| small/wait_long/2 | 0,200; 0/22/2821; 47/0; Seq Scan | 0,205; 0/22/2821; 97/0; Seq Scan | 0,290; 0/13/2821; 132/0; Seq Scan |
| small/wait_old/0 | 0,317; 1/22/2797; 79/0; Index Scan PK | 0,321; 1/22/2797; 86/0; Index Scan PK | 0,350; 1/13/2797; 92/0; Index Scan PK |
| small/wait_old/1 | 0,070; 1/1/301; 9/0; Bitmap Heap Scan task_id | 0,074; 1/1/301; 10/0; Bitmap Heap Scan composite | 0,027; 1/1/0; 3/0; Bitmap Heap Scan partial |
| small/wait_old/2 | 0,174; 0/22/2821; 47/0; Seq Scan | 0,183; 0/22/2821; 97/0; Seq Scan | 0,191; 0/13/2821; 132/0; Seq Scan |
| medium/due_long/0 | 6,873; 1/1213/69780; 2030/0; Index Scan PK | 6,911; 1/1213/69780; 2037/0; Index Scan PK | 0,017; 1/616/1; 4/0; Index Scan partial |
| medium/due_long/1 | 0,275; 0/1/3003; 47/0; Bitmap Heap Scan task_id | 0,272; 0/1/3003; 47/0; Bitmap Heap Scan task_id | 0,496; 0/1/3003; 47/0; Bitmap Heap Scan task_id |
| medium/due_old/0 | 7,027; 1/119/72579; 2126/0; Index Scan PK | 0,060; 1/119/302; 12/0; Index Scan composite | 0,017; 1/60/1; 4/0; Index Scan partial |
| medium/due_old/1 | 0,053; 0/1/303; 26/0; Bitmap Heap Scan task_id | 0,042; 0/1/303; 17/0; Index Scan task_id | 0,023; 0/1/1; 3/0; Bitmap Heap Scan partial |
| medium/wait_long/0 | 7,057; 1/260/69779; 2030/0; Index Scan PK | 0,659; 1/260/3001; 57/0; Index Scan composite | 0,018; 1/132/0; 3/0; Index Scan partial |
| medium/wait_long/1 | 6,865; 1/6/69779; 2030/0; Index Scan PK | 0,460; 1/6/3001; 57/0; Index Scan composite | 0,023; 1/3/0; 3/0; Index Scan partial |
| medium/wait_long/2 | 4,078; 0/244/72602; 1267/0; Seq Scan | 4,156; 0/244/72602; 1317/0; Seq Scan | 0,014; 0/124/0; 2/0; Index Scan partial |
| medium/wait_old/0 | 7,140; 1/27/72578; 2126/0; Index Scan PK | 0,084; 1/27/301; 11/0; Index Scan composite | 0,018; 1/14/0; 3/0; Index Scan partial |
| medium/wait_old/1 | 0,072; 1/1/301; 16/0; Bitmap Heap Scan task_id | 0,070; 1/1/301; 16/0; Bitmap Heap Scan task_id | 0,031; 1/1/0; 3/0; Bitmap Heap Scan partial |
| medium/wait_old/2 | 0,055; 0/27/302; 17/0; Index Scan task_id | 0,109; 0/27/302; 17/0; Index Scan task_id | 0,013; 0/14/0; 2/0; Index Scan partial |
| stress/due_long/0 | 18,033; 1/4030/173920; 4993/0; Index Scan PK | 1,356; 1/4030/10002; 178/0; Index Scan composite | 0,023; 1/1968/1; 5/0; Index Scan partial |
| stress/due_long/1 | 0,927; 0/1/10003; 147/0; Bitmap Heap Scan task_id | 1,621; 0/1/10003; 147/0; Bitmap Heap Scan task_id | 0,026; 0/1/1; 4/0; Bitmap Heap Scan partial |
| stress/due_old/0 | 25,690; 1/162/246500; 7100/0; Index Scan PK | 0,061; 1/162/302; 12/0; Index Scan composite | 0,018; 1/79/1; 5/0; Index Scan partial |
| stress/due_old/1 | 0,096; 0/1/303; 11/0; Index Scan task_id | 0,041; 0/1/303; 11/0; Index Scan task_id | 0,014; 0/1/1; 4/0; Index Scan partial |
| stress/wait_long/0 | 18,947; 1/841/173919; 4993/0; Index Scan PK | 2,056; 1/841/10001; 177/0; Index Scan composite | 0,018; 1/411/0; 4/0; Index Scan partial |
| stress/wait_long/1 | 18,055; 1/21/173919; 4993/0; Index Scan PK | 1,429; 1/21/10001; 177/0; Index Scan composite | 0,022; 1/10/0; 4/0; Index Scan partial |
| stress/wait_long/2 | 1,399; 0/576/10002; 146/0; Index Scan task_id | 2,614; 0/576/10002; 146/0; Index Scan task_id | 0,015; 0/281/0; 3/0; Index Scan partial |
| stress/wait_old/0 | 0,084; 1/22/301; 10/0; Index Scan task_id | 0,114; 1/22/301; 11/0; Index Scan composite | 0,022; 1/11/0; 4/0; Index Scan partial |
| stress/wait_old/1 | 0,064; 1/1/301; 10/0; Index Scan task_id | 0,064; 1/1/301; 10/0; Index Scan task_id | 0,023; 1/1/0; 4/0; Index Scan partial |
| stress/wait_old/2 | 0,053; 0/22/302; 10/0; Index Scan task_id | 0,054; 0/22/302; 10/0; Index Scan task_id | 0,013; 0/11/0; 3/0; Index Scan partial |

На малом наборе планировщик может выбрать дешёвый глобальный PK
(менее миллисекунды); не принуждать к индексу. На medium/stress
дорогие глобальные проходы устранены. В medium один REOPENED lookup
может предпочесть обычный task_id/bitmap (3003 собственных события);
не глобальный проход. В stress P2 source на старой задаче:
246500 отфильтрованных глобальных строк → 1, 25,690 → 0,018 мс,
7100 → 5 hits. Wait latest: 173919 → 0, 18,947 → 0,018 мс,
4993 → 4 hits. История (первая/глубокая страница и старая задача)
и issuer проверены без изменения результата; partial не предназначен
для полного журнала, ускорение этих выборок не является критерием.

### Стоимость вставки

400 одиночных ORM INSERT каждого вида в существующие задачи, 3 пробы
на схему, медиана wall и SQL execute; откат, без commit/fsync,
без предметной доставки. COMMENT исключён из partial, EDITED включён.
Порядок A/B не рандомизирован, различия малых величин не считать
достоверной оценкой промышленной стоимости записи.

| Профиль / kind | P1 wall/sql ms | Composite wall/sql ms | P2 wall/sql ms |
|---|---|---|---|
| small/comment | 195,566/112,923 | 218,799/131,519 | 201,411/119,498 |
| small/edited | 191,586/111,672 | 218,823/131,124 | 200,097/117,675 |
| medium/comment | 209,160/123,307 | 218,828/131,670 | 213,305/126,756 |
| medium/edited | 191,521/112,058 | 192,478/112,872 | 193,882/114,102 |
| stress/comment | 194,551/113,699 | 213,411/125,871 | 203,717/119,757 |
| stress/edited | 215,531/128,414 | 222,336/133,558 | 223,751/134,242 |

### Полная временная команда — №620

На одном наборе до/после, одинаковая внешняя откатываемая транзакция,
1022 дополнительных savepoint SQL на 511 Task относительно штатного
прохода. First сбрасывает временные факты только в миграторской
одноразовой лаборатории, mixed начинается с 1164 актуальных ключей,
repeat проверяет результат mixed; после каждой пробы исходные факты
восстановлены. Сравнены все счётчики и состояние всех записей
по семантическому ключу, management_only, created_at/read_at.

| Проход | Created/existing | SQL P1/P2 | Wall ms P1/P2 | SQL execute ms P1/P2 |
|---|---|---|---|---|
| first | 8430/0 | 39599/39599 | 16930,653/17097,283 | 7137,311/7230,466 |
| mixed | 7266/1164 | 34943/34943 | 15245,545/15390,592 | 6288,414/6386,226 |
| repeat | 0/8430 | 5879/5879 | 6145,370/6100,617 | 2095,438/2048,507 |

Обычный repeat после миграции: 4857 SQL / 6077,007 ms (1787 event,
1789 identity/permission, 515 Task, 766 Notification), 8430 existing,
0 created/promoted. Преимущество P1 сохранено. Полный A/B repeat
6145,370 → 6100,617 ms (−0,73%), SQL execute −2,24%; first/mixed
в этом прогоне немного медленнее. Существенного выигрыша полного
прохода на данной смеси не доказано. P2 принимается как устранение
доказанного плохого масштабирования дорогих запросов, а не как
ускорение всей команды: большинство кандидатов имеют короткую
историю, накладные расходы других SQL не менялись. Не оптимизировать
полномочия или сокращать количество SQL в этом срезе.

### Семантика, физическая приёмка

Новый `test_anchor_ids_and_semantic_keys` добавляет 12 независимых
сценариев с точными ID реальных команд. P2_CONTRACT на одной истории:

| Сценарий | ID anchor P1 = P2 |
|---|---:|
| initial_due | 268125 |
| due_a_b_a | 268130 |
| due_reset | 268134 |
| reopened | 268138 |
| missing_due | NULL |
| inconsistent_due | NULL |
| initial_wait | 268143 |
| wait_changed | 268145 |
| wait_reason_only | 268146 |
| wait_reentry | 268150 |
| missing_wait | NULL |
| inconsistent_wait | NULL |

8 ключей с recipient=6 и kind=overdue/wait_due совпали; 4
inconsistent, 0 ложных уведомлений, 523 кандидата (511+12), 8430
existing, 8 created, 0 promoted/skipped. Совпали тексты диагностик.
Проверены P1 concurrent first/mixed, promotion/read_at, G05-N и
полная регрессия. Восстановление PostgreSQL сохраняет индекс и факты.
PostgreSQL 19 после dump/restore преобразует cast массива varchar[]
в casts отдельных varchar-литералов к text. Проверка допускает
только два фактически наблюдавшихся эквивалентных определения
(исходное и восстановленное), с точными именем, таблицей, B-tree,
порядком полей и всеми восемью видами. Runtime DROP INDEX SQLSTATE 42501,
отсутствие и неправильное определение — обнаружены. Защита остальных
таблиц не изменена.

Диагностика воспроизводима через workflow_dispatch perf_p2=true.
Обычный push без тяжёлого профиля. Прикладная реализация P2 предъявлена
владельцу; P2 принят, P3 разрешён отдельно, P4–P6 HOLD. Не разворачивать и не активировать timer.

### PERF-P3 — кандидат и контрольный эксперимент

Владелец принял P2 на `863cf33d995cfd10e764311d02c3569c783b273c` (CI №621).
GO только для `management_summary()`: два отдельных ORM count() с прежними
предикатами; 6 предметных SQL при корректном периоде, 4 без него. Дополнительный
statement snapshot принят, без транзакционной оболочки. Исходные числа №609
являются историческим доказательством, а не измерениями на схеме P2.

`tests/perf_ci.py` / `perf_p3`: точная прежняя прикладная функция, одинаковый
набор данных и права; 1k/30k/100k задач; пустой, плотный, разреженный, широкий
и ошибочный периоды; пять чередующихся повторов полного вызова и HTTP,
три измерения Python peak, фактические EXPLAIN ANALYZE BUFFERS. Проверка полного
результата и HTML (исключается только случайная маска CSRF), постоянства SQL,
сохранение матрицы G05-M. Маркер push `[perf-p3-ci]` запускает эту диагностику
после restore; ручной вход `perf_p3` остаётся доступен.

### PERF-P3 — результаты на схеме P2

[CI №624](https://github.com/lazuale/veqta-platform/actions/runs/49611462151) SUCCESS,
ревизия `07d1837f12721332d461c8f410ccf9b79448a86e`, PostgreSQL 19, Python 3.14.4,
240 тестов за 38,379 с. После restore, один и тот же набор данных и фиксированный NOW.
Фактические размеры Task: 1004 / 30004 / 100004 (4 строки восстановленной базы);
TaskEvent перед добавлением разреженных завершений: 2517 / 69329 / 234147;
после добавления: 2549 / 70227 / 236321. Разреженные события добавлены парами
для 16 / 449 / 1087 новых задач текущего профиля. 60 P3_AB, 30 P3_EQUAL, 342 PLAN.
A — точная функция до P3 на схеме P2, B — импортируемая прикладная функция P3.
Каждая пара: пять чередующихся прогретых вызовов, три замера tracemalloc отдельно.
HTTP сравнивается по нормализованному HTML и всем предметным строкам, включая URL;
нормализована только случайная маска CSRF.

#### Полные вызовы и Python-память (медианы)

| Профиль | Период | Предмет A → B, мс | HTTP A → B, мс | Python peak предмет A → B, байт | Python peak HTTP A → B, байт |
|---|---|---:|---:|---:|---:|
| small | empty | 6,635 → 6,819 | 14,444 → 14,199 | 40993 → 37473 | 166508 → 166427 |
| small | dense | 6,053 → 6,170 | 13,900 → 14,650 | 41123 → 37925 | 165837 → 165534 |
| small | sparse | 6,224 → 6,184 | 14,348 → 14,871 | 41249 → 37601 | 166289 → 165672 |
| small | wide | 6,836 → 6,795 | 14,736 → 15,668 | 40745 → 37763 | 165014 → 164921 |
| small | invalid | 4,044 → 4,627 | 12,491 → 12,727 | 37659 → 37767 | 165261 → 165210 |
| medium | empty | 40,250 → 24,826 | 58,902 → 43,046 | 40961 → 37763 | 165971 → 166348 |
| medium | dense | 40,172 → 29,385 | 57,519 → 46,344 | 40583 → 37555 | 165748 → 165791 |
| medium | sparse | 40,555 → 25,657 | 57,364 → 43,462 | 41069 → 37277 | 165794 → 165946 |
| medium | wide | 40,353 → 29,693 | 59,401 → 47,670 | 40903 → 37717 | 166098 → 165656 |
| medium | invalid | 19,239 → 19,340 | 37,143 → 37,398 | 37763 → 37817 | 167187 → 167122 |
| stress | empty | 124,065 → 62,449 | 170,073 → 110,836 | 41123 → 37763 | 166530 → 166366 |
| stress | dense | 123,416 → 73,207 | 168,527 → 119,953 | 40583 → 37497 | 165727 → 166407 |
| stress | sparse | 125,053 → 65,369 | 171,723 → 111,848 | 41073 → 37385 | 165801 → 165865 |
| stress | wide | 127,499 → 83,807 | 174,418 → 131,614 | 40915 → 37763 | 166518 → 166138 |
| stress | invalid | 45,691 → 46,041 | 98,225 → 97,691 | 37929 → 37763 | 166936 → 166659 |

#### Все пять повторов stress, мс

| Stress / период | Предмет A | Предмет B | HTTP A | HTTP B |
|---|---|---|---|---|
| empty | 127,753; 122,591; 125,739; 124,065; 122,460 | 69,301; 63,679; 62,189; 61,743; 62,449 | 174,253; 168,017; 168,984; 171,064; 170,073 | 113,866; 112,662; 110,836; 109,484; 107,895 |
| dense | 124,041; 122,707; 123,043; 123,416; 134,757 | 73,207; 71,801; 73,352; 72,550; 77,925 | 174,725; 167,596; 168,407; 168,642; 168,527 | 121,312; 120,467; 118,243; 117,477; 119,953 |
| sparse | 124,851; 125,053; 129,060; 125,942; 124,836 | 65,369; 62,215; 67,272; 65,545; 63,510 | 171,723; 173,187; 172,227; 166,769; 171,069 | 114,736; 116,103; 111,848; 111,702; 111,249 |
| wide | 128,846; 125,864; 127,499; 128,802; 126,088 | 94,089; 83,414; 83,807; 83,445; 85,447 | 172,568; 174,418; 174,033; 174,530; 180,172 | 131,172; 128,636; 132,202; 136,685; 131,614 |
| invalid | 45,414; 45,691; 46,283; 46,021; 45,381 | 46,547; 46,660; 45,782; 45,988; 46,041 | 95,095; 93,556; 98,225; 98,625; 99,455 | 90,306; 94,851; 99,400; 100,198; 97,691 |

#### EXPLAIN (ANALYZE, BUFFERS): полный предметный вызов

Сумма корневых блоков каждого SQL (не суммировать вложенные узлы).
Это отдельные замеры планов, не медианы и не замеры холодного диска.

| Профиль | Период | Предметные hit A → B | Предметные read A → B |
|---|---|---:|---:|
| small | empty | 2601 → 277 | 0 → 0 |
| small | dense | 2601 → 323 | 0 → 0 |
| small | sparse | 2601 → 325 | 0 → 0 |
| small | wide | 2601 → 323 | 0 → 0 |
| small | invalid | 188 → 188 | 0 → 0 |
| medium | empty | 77738 → 8023 | 0 → 0 |
| medium | dense | 77738 → 9387 | 0 → 0 |
| medium | sparse | 77732 → 9418 | 0 → 0 |
| medium | wide | 77732 → 9387 | 0 → 0 |
| medium | invalid | 5470 → 5470 | 0 → 0 |
| stress | empty | 355635 → 26789 | 0 → 0 |
| stress | dense | 355635 → 31335 | 0 → 0 |
| stress | sparse | 355615 → 31519 | 0 → 0 |
| stress | wide | 355615 → 31335 | 0 → 0 |
| stress | invalid | 18250 → 18250 | 0 → 0 |

#### Стресс: только историческое движение, фактический план

| Период | A, мс | B, сумма двух SQL, мс | A hit | B hit | TaskEvent A → B (Actual Loops) |
|---|---:|---:|---:|---:|---:|
| empty | 79,614 | 15,878 | 337385 | 8539 | 96572 → 3 |
| dense | 78,420 | 26,191 | 337385 | 13085 | 96572 → 3 |
| sparse | 81,479 | 16,323 | 337365 | 13269 | 96572 → 3 |
| wide | 81,793 | 47,018 | 337365 | 13085 | 96572 → 1 |

A: коррелированный Index Scan tasks_event_anchor_idx, 96572 index searches
на каждый корректный период. B: Seq Scan TaskEvent (Actual Loops 3 означает
parallel scan, не три полных независимых прохода; wide — 1), empty/sparse —
Unique + Nested Loop, dense — parallel Hash Semi Join, wide — hashed
deduplication + Hash Join. Hash peak dense 1216 KiB; wide hash 1094 KiB
и hashed aggregate 1049 KiB (узлы по отдельности, не суммарная память backend).
Нет temp read/write в планах исторического движения; shared read=0 во всех
предметных планах, прогретый CI, без обещания холодного I/O или DEV latency.
Полный процесс high-water 94800 KiB на stress, накопительная величина,
не независимая оценка RSS варианта. Python-память предметного вызова
на stress при корректных периодах 40583–41123 → 37385–37763 байт;
HTTP 165727–166530 → 165865–166407 байт (небольшие разнонаправленные колебания).

#### Равенство и регрессия

Stress: поступило/завершалось empty 0/0, dense 1077/19214, sparse 1075/1498,
wide 96572/20712. Ошибочный период: движение отсутствует, текущие показатели
сохранены. Все 30 P3_EQUAL; 60 P3_AB; бюджет при корректном периоде 5 → 6
предметных, 11 → 12 HTTP, при ошибочном 4/10 в обоих вариантах;
постоянство между профилями и в тесте G05-M (subject=6, HTTP 12/12).
Регрессия G05-M: календарные границы Москвы, повторные завершения и
возобновление, уже выполненная работа, смешанные задачи и исключение
PRIMARY_COMPLETED, удаление/восстановление, ошибочный и пустой период,
права, все drill-down. Схема, P1/P2 и остальные прикладные контуры неизменны.
A/B на статичной базе не утверждает равенство при конкурентных изменениях:
отдельные statement snapshots исторических подсчётов согласованы.

Вывод: выигрыш воспроизводится во всех четырёх корректных периодах medium/stress;
на stress предмет −34–50%, полный HTTP −25–35% (округлённо).
На small цена дополнительного SQL: максимальная наблюдаемая разница HTTP
+0,932 мс (wide); плотный +0,750 мс, разреженный +0,523 мс.
Незначительные колебания ошибочного периода при неизменном алгоритме не
считаются доказанным ускорением. Шесть предметных SQL закреплены как
инженерное решение, без индексов/кэшей/новых транзакций.

Статус: P3 подтверждён диагностическим CI, представлен на заключительную
приёмку; финальный обычный CI запускается документационным коммитом без
PERF-маркера. P4–P6 HOLD, Foundation Freeze, DEV/PROD не затрагиваются.


### PERF-P4 — ограничение выбора документов результата

P3 принят окончательно на `c25b63cda30229ad39ae6a94d443bb659e2a6b1c`,
[CI №625](https://github.com/lazuale/veqta-platform/actions/runs/49612480043)
SUCCESS, 240 тестов за 48,905 с. P4 GO только для формы завершения карточки.
Вместо полной материализации: Paginator 25, доступные оригиналы RESULT,
один DocumentNumbersInput / ResultDocumentIDs. Нативные POST-кнопки выбора
и навигации повторно отображают форму без apply_command, сохраняют текст,
точные ID, исходные version/command_key. Новые выбранные оригиналы проверяются
на доступность, окончательная авторизация и блокировки остаются в сервисе.
Удаление номера из поля или кнопка исключения снимает выбор. Нет JS,
хранилища черновиков, новых сущностей или предметного лимита результата.
Прикладной результат и исторические снимки по-прежнему могут расти
с числом реально выбранных оригиналов; не смешивать это с числом вариантов.

Режим perf_p4 в tests/perf_ci.py после restore: точные исходные views/forms/template
из git SHA базы (checkout history только для P4), те же данные и права,
25/301/1501/10000 связей; полный HTTP GET и повторный рендер при ошибке с
фиксированными двумя ID, пять повторов и три tracemalloc замера,
число вариантов/HTML/SQL, стоимость навигации и выбора, точное равенство
сохранённых снимков и повтор подтверждённой команды в откатываемых транзакциях.
### PERF-P4 — фактические результаты

[CI №627](https://github.com/lazuale/veqta-platform/actions/runs/49614591744) SUCCESS,
ревизия `ba941b4ba4fbbefdce40b6668a6e77e7044406e3`, PostgreSQL 19,
Python 3.14.4, 244 теста за 48,963 с. Реализация и диагностические результаты
приняты владельцем. Restore и проверка дрейфа физических гарантий PASS.
24 P4_AB, 4 P4_EQUAL. A — точная исходная прикладная реализация из принятой
базы P3, B — текущая реализация; одинаковые данные, права и фиксированный
набор двух выбранных ID (2, 26). Initial — GET без выбора; selected —
POST с ошибочной версией формы (0), ответ 400 с сохранением двух ID и текста.
Navigate — переход на последнюю страницу без изменения задачи;
pick — добавление третьего оригинала. Пять повторов HTTP и три отдельных
замера tracemalloc; ниже медианы, HTML в байтах без сетевой компрессии.

#### Полные HTTP-ответы до и после

| Оригиналы | Режим | Варианты A → B | HTML A → B, байт | Python peak A → B, байт | HTTP A → B, мс | SQL A → B |
|---:|---|---:|---:|---:|---:|---:|
| 25 | initial | 25 → 25 | 46133 → 53290 | 660851 → 560386 | 25,155 → 28,065 | 15 → 16 |
| 25 | selected | 25 → 25 | 46383 → 53546 | 673922 → 562967 | 25,595 → 26,152 | 15 → 16 |
| 301 | initial | 301 → 25 | 143456 → 54307 | 2894797 → 556866 | 49,277 → 24,600 | 15 → 16 |
| 301 | selected | 301 → 25 | 143706 → 54563 | 2862685 → 579058 | 49,991 → 25,451 | 15 → 16 |
| 1501 | initial | 1501 → 25 | 567864 → 54307 | 12610030 → 550505 | 178,502 → 26,566 | 15 → 16 |
| 1501 | selected | 1501 → 25 | 568114 → 54563 | 12717076 → 566993 | 172,964 → 27,716 | 15 → 16 |
| 10000 | initial | 10000 → 25 | 3593513 → 54309 | 83765865 → 550746 | 1038,862 → 34,466 | 15 → 16 |
| 10000 | selected | 10000 → 25 | 3593763 → 54565 | 83781515 → 566829 | 1710,661 → 34,143 | 15 → 16 |

#### Стоимость навигации и выбора (B)

| Оригиналы | Режим | Варианты | HTML, байт | Python peak, байт | HTTP, мс | SQL |
|---:|---|---:|---:|---:|---:|---:|
| 25 | navigate | 25 | 53335 | 559724 | 28,392 | 17 |
| 25 | pick | 25 | 53342 | 560579 | 27,016 | 18 |
| 301 | navigate | 1 | 40013 | 502794 | 28,300 | 17 |
| 301 | pick | 1 | 40022 | 493178 | 29,870 | 18 |
| 1501 | navigate | 1 | 40015 | 495208 | 29,150 | 17 |
| 1501 | pick | 1 | 40025 | 503028 | 28,122 | 18 |
| 10000 | navigate | 25 | 54472 | 563677 | 39,638 | 17 |
| 10000 | pick | 25 | 54483 | 571774 | 41,625 | 18 |

#### Все повторы stress

| Stress / режим | Вариант | Пять HTTP-замеров, мс | Три Python peak, байт |
|---|---|---|---|
| initial | base | 976,464; 1047,835; 1038,862; 901,744; 1832,984 | 83886824; 83649752; 83765865 |
| selected | base | 1710,661; 2626,462; 965,282; 2118,748; 818,129 | 83780866; 83903425; 83781515 |
| initial | candidate | 35,992; 32,380; 32,314; 43,299; 34,466 | 550746; 550691; 554734 |
| selected | candidate | 34,143; 33,675; 40,139; 33,160; 928,512 | 568021; 566829; 566794 |
| navigate | candidate | 39,107; 39,638; 40,521; 39,670; 39,019 | 564037; 563677; 563244 |
| pick | candidate | 42,446; 40,873; 42,259; 41,625; 41,084 | 564435; 571774; 577466 |

На stress initial: 400 раз меньше материализованных вариантов, HTML меньше
на 98,49%, Python peak меньше на 99,34%, медиана HTTP меньше на 96,68%
(около 30,14 раза быстрее). При 25 оригиналах новый HTML больше на 7157
байт, медиана HTTP выше на 2,910 мс, Python peak меньше на 100465 байт;
это цена представления и дополнительного COUNT. При 301–10000 оригиналах
initial HTML 54307–54309 байт, Python peak 550505–556866 байт.
С фиксированными двумя ID HTML 54563–54565 байт, Python peak
566829–579058 байт. На stress selected есть единичный выброс 928,512 мс;
медиана 34,143 мс, полный ряд сохранён, причина выброса не установлена.
SQL 16/16/17/18 на всех четырёх профилях; исходная карточка и ошибка —
15 SQL. У новой формы дополнительный COUNT, навигация и выбор имеют
отдельную стоимость проверки. Количество запросов не равно постоянной
стоимости исполнения SQL: COUNT и глубокий OFFSET зависят от объёма данных.

#### Предметные гарантии и границы

4/4 P4_EQUAL: совпадение сохранённых статуса, версии, текста, точных ID и
снимков TaskEvent; повтор подтверждённой команды и отсутствие изменений при
навигации. Сохранены предметные сервисы, права, проверка версии, блокировки,
атомарность, доступный заменённый оригинал, исключение удалённых и pending.
Регрессия 244 теста включает HTTP, межстраничный выбор, исключение,
сохранение ввода при ошибке/конфликте версии, CSRF, конкурентное исключение
связи и завершение. Не менялись P1–P3, схема и ACL.

Остаточные ограничения: навигация — полный серверный POST-рендер без
сохранения черновика вне формы, а не HTMX. Paginator COUNT и OFFSET
не имеют постоянной стоимости по объёму связей. Размер выбранного набора,
введённого текста и неизменяемого исторического результата может расти;
это не материализация доступных вариантов. Действуют существующие общие
ограничения HTTP/Django, новый предметный лимит не введён. RSS high-water
581068 KiB накоплен общим A/B-процессом и не сравнивает независимый RSS
вариантов. Замеры синтетического CI не являются доказательством задержек
DEV/PROD или браузерной приёмки G06.

P4 принят владельцем по диагностическому CI; заключительный штатный CI
запускается документационным коммитом без PERF-маркера. Окончательная
приёмка владельца после штатного CI. Foundation Freeze; P5–P6/G06 HOLD,
DEV/PROD не затрагиваются.


### PERF-P5 — индекс порядка уведомлений

P4 окончательно принят владельцем: `e897385b7002128e804ef5bff8e0c5d23561d60e`,
[CI №628](https://github.com/lazuale/veqta-platform/actions/runs/49615803211)
SUCCESS, 244 теста за 38,771 с. P5 GO только для одного индекса.
Эксперимент [CI №630](https://github.com/lazuale/veqta-platform/actions/runs/49616973811)
SUCCESS, `bf11d5f8c7b87272d28a100cdabc3a7f2ad8d1d8`, PostgreSQL 19, Python 3.14.4,
244 теста за 53,627 с, 120 P5_READ, 28 P5_WRITE, 204 PLAN, 3 P5_EQUAL.
№629 остановлен на Ruff B023 в измерителе COMMIT; исправлено в №630.

A — существующая схема P4, B — единственный B-tree
`tasks_notice_order_idx (recipient_id, created_at DESC, id DESC)`;
планы не принуждаются. Пять повторов чтения, три отдельных tracemalloc
замера, один EXPLAIN ANALYZE BUFFERS на запрос, три реальных committed
повтора записи. Чтение A/B до экспериментов записи; общий журнал и
одинаковые права/параметры, порядок ID и полный нормализованный HTML.
Heavy visible 966/28969/96569 из 1000/30000/100000; restricted
194/5795/19315 из 1100/30200/100300; light 12 на всех профилях.
На stress restricted исключено 80985 записей (80,7%).
Синтетические уведомления имеют одинаковый created_at, смешанный read_at;
проверены полный порядок, отсутствие дублей, состав выбранных страниц,
счётчики и HTTP. 69 сравнений (по 23 на профиль, включая хеши полной
последовательности), 3/3 P5_EQUAL. Отсутствие N+1: 2 SQL предметный вызов
(включая проверку управленческой аудитории), 9 полный HTTP.

#### Чтение (медианы, мс)

Числовой суффикс — OFFSET, _http — полный ответ; count и unread — отдельные
запросы. SQL wall включает все SQL измеряемого вызова, не Execution Time.

| Профиль | Маршрут | Медиана wall, мс A → B | SQL wall, мс A → B | Python peak, байт A → B | SQL A → B |
|---|---|---:|---:|---:|---:|
| small | heavy_count | 3,759 → 3,560 | 1,982 → 1,853 | 43765 → 43395 | 2 → 2 |
| small | heavy_unread | 3,682 → 3,638 | 1,842 → 1,869 | 43720 → 43611 | 2 → 2 |
| small | heavy_0 | 5,929 → 4,078 | 3,155 → 1,493 | 97626 → 97277 | 2 → 2 |
| small | heavy_0_http | 17,539 → 16,714 | 7,045 → 6,010 | 245631 → 239857 | 9 → 9 |
| small | heavy_475 | 5,682 → 6,129 | 2,956 → 3,171 | 97307 → 97522 | 2 → 2 |
| small | heavy_475_http | 18,508 → 18,051 | 7,574 → 7,308 | 243090 → 240001 | 9 → 9 |
| small | heavy_950 | 6,160 → 5,754 | 3,294 → 3,112 | 70399 → 70209 | 2 → 2 |
| small | heavy_950_http | 17,660 → 15,997 | 7,543 → 6,722 | 179661 → 178806 | 9 → 9 |
| small | restricted_count | 3,868 → 3,837 | 1,918 → 1,992 | 43287 → 43341 | 2 → 2 |
| small | restricted_unread | 3,941 → 3,982 | 1,943 → 2,050 | 43503 → 43233 | 2 → 2 |
| small | restricted_0 | 5,259 → 4,412 | 2,398 → 1,683 | 98533 → 98102 | 2 → 2 |
| small | restricted_0_http | 15,451 → 17,280 | 5,875 → 6,219 | 226898 → 224913 | 9 → 9 |
| small | restricted_75 | 5,151 → 5,779 | 2,373 → 2,329 | 98094 → 98094 | 2 → 2 |
| small | restricted_75_http | 15,954 → 16,946 | 6,145 → 5,762 | 227465 → 227895 | 9 → 9 |
| small | restricted_175 | 5,005 → 5,026 | 2,327 → 2,214 | 79744 → 79582 | 2 → 2 |
| small | restricted_175_http | 16,811 → 16,482 | 6,647 → 6,471 | 191361 → 189999 | 9 → 9 |
| small | light_count | 3,234 → 3,987 | 1,381 → 1,897 | 43503 → 43287 | 2 → 2 |
| small | light_unread | 3,020 → 3,870 | 1,297 → 1,714 | 43341 → 43395 | 2 → 2 |
| small | light_0 | 4,223 → 3,944 | 1,610 → 1,471 | 58797 → 58905 | 2 → 2 |
| small | light_0_http | 13,243 → 13,865 | 4,309 → 4,370 | 164395 → 164439 | 9 → 9 |
| medium | heavy_count | 27,799 → 29,050 | 25,554 → 26,790 | 43504 → 43287 | 2 → 2 |
| medium | heavy_unread | 20,465 → 23,262 | 18,514 → 20,853 | 43341 → 43395 | 2 → 2 |
| medium | heavy_0 | 30,244 → 4,326 | 26,959 → 1,649 | 97262 → 97046 | 2 → 2 |
| medium | heavy_0_http | 86,027 → 60,850 | 73,930 → 48,855 | 239623 → 241184 | 9 → 9 |
| medium | heavy_14475 | 62,360 → 60,969 | 58,959 → 57,680 | 97543 → 97489 | 2 → 2 |
| medium | heavy_14475_http | 116,356 → 116,980 | 104,369 → 105,128 | 240133 → 239263 | 9 → 9 |
| medium | heavy_28950 | 62,879 → 63,060 | 59,699 → 59,877 | 79240 → 79079 | 2 → 2 |
| medium | heavy_28950_http | 116,229 → 116,850 | 104,917 → 105,602 | 199516 → 199103 | 9 → 9 |
| medium | restricted_count | 23,603 → 22,770 | 21,080 → 20,363 | 43665 → 43503 | 2 → 2 |
| medium | restricted_unread | 16,692 → 16,586 | 14,055 → 14,070 | 43395 → 43503 | 2 → 2 |
| medium | restricted_0 | 16,944 → 4,712 | 13,932 → 1,843 | 98148 → 98391 | 2 → 2 |
| medium | restricted_0_http | 59,468 → 50,121 | 48,623 → 38,048 | 228598 → 227789 | 9 → 9 |
| medium | restricted_2875 | 24,745 → 14,598 | 19,824 → 10,736 | 98156 → 98129 | 2 → 2 |
| medium | restricted_2875_http | 65,141 → 58,763 | 53,254 → 46,575 | 230696 → 230329 | 9 → 9 |
| medium | restricted_5775 | 36,068 → 23,019 | 32,717 → 19,934 | 82806 → 82751 | 2 → 2 |
| medium | restricted_5775_http | 79,373 → 68,409 | 67,973 → 56,922 | 196034 → 196444 | 9 → 9 |
| medium | light_count | 3,015 → 3,166 | 1,323 → 1,391 | 43719 → 43287 | 2 → 2 |
| medium | light_unread | 3,036 → 3,328 | 1,289 → 1,454 | 43557 → 43611 | 2 → 2 |
| medium | light_0 | 3,791 → 3,974 | 1,424 → 1,522 | 58744 → 58959 | 2 → 2 |
| medium | light_0_http | 12,654 → 13,633 | 4,069 → 4,563 | 163809 → 164380 | 9 → 9 |
| stress | heavy_count | 61,283 → 61,788 | 58,988 → 59,427 | 43395 → 43557 | 2 → 2 |
| stress | heavy_unread | 48,811 → 48,488 | 46,252 → 46,083 | 43233 → 43449 | 2 → 2 |
| stress | heavy_0 | 34,374 → 4,566 | 31,035 → 1,766 | 97067 → 97200 | 2 → 2 |
| stress | heavy_0_http | 153,640 → 118,416 | 141,109 → 106,762 | 241251 → 241181 | 9 → 9 |
| stress | heavy_48275 | 175,455 → 177,862 | 172,082 → 174,033 | 97175 → 97470 | 2 → 2 |
| stress | heavy_48275_http | 283,593 → 289,935 | 271,042 → 277,601 | 241881 → 241841 | 9 → 9 |
| stress | heavy_96550 | 183,312 → 184,497 | 180,188 → 181,233 | 79158 → 79374 | 2 → 2 |
| stress | heavy_96550_http | 303,677 → 297,013 | 292,397 → 285,566 | 199759 → 199920 | 9 → 9 |
| stress | restricted_count | 50,604 → 53,098 | 48,212 → 50,535 | 43449 → 43450 | 2 → 2 |
| stress | restricted_unread | 38,272 → 37,391 | 34,899 → 34,720 | 43503 → 43611 | 2 → 2 |
| stress | restricted_0 | 20,843 → 4,645 | 17,371 → 1,806 | 98148 → 97878 | 2 → 2 |
| stress | restricted_0_http | 109,325 → 99,504 | 97,630 → 87,654 | 230349 → 231179 | 9 → 9 |
| stress | restricted_9650 | 48,602 → 39,939 | 45,089 → 36,134 | 98086 → 98112 | 2 → 2 |
| stress | restricted_9650_http | 139,788 → 131,811 | 127,780 → 119,698 | 229092 → 228393 | 9 → 9 |
| stress | restricted_19300 | 61,316 → 62,977 | 58,063 → 59,701 | 68235 → 68018 | 2 → 2 |
| stress | restricted_19300_http | 153,803 → 154,887 | 142,703 → 143,607 | 164634 → 164871 | 9 → 9 |
| stress | light_count | 3,255 → 3,249 | 1,408 → 1,418 | 43773 → 43719 | 2 → 2 |
| stress | light_unread | 3,306 → 3,292 | 1,430 → 1,395 | 43341 → 43503 | 2 → 2 |
| stress | light_0 | 4,081 → 3,999 | 1,563 → 1,536 | 58527 → 58797 | 2 → 2 |
| stress | light_0_http | 12,847 → 12,974 | 4,118 → 4,150 | 164346 → 164178 | 9 → 9 |

#### Фактические планы предметных SQL

Корневые счётчики EXPLAIN (без двойного суммирования дочерних узлов).
Полные 204 плана с узлами, строками, циклами и фильтрами — в журнале №630.

| Профиль | SQL | Execution Time, мс A → B | Shared hit A → B | Shared read A → B | Temp read A → B | Temp write A → B |
|---|---|---:|---:|---:|---:|---:|
| small | heavy_count | 0,663 → 0,658 | 105 → 105 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | heavy_unread | 0,475 → 0,514 | 105 → 105 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | heavy_0 | 1,569 → 0,084 | 105 → 111 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | heavy_475 | 1,496 → 1,503 | 105 → 105 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | heavy_950 | 1,613 → 1,531 | 105 → 105 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | restricted_count | 0,559 → 0,661 | 103 → 103 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | restricted_unread | 0,527 → 0,651 | 103 → 103 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | restricted_0 | 0,848 → 0,185 | 103 → 319 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | restricted_75 | 0,906 → 0,461 | 103 → 658 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | restricted_175 | 0,871 → 0,598 | 103 → 1081 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | light_count | 0,044 → 0,039 | 54 → 54 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | light_unread | 0,038 → 0,060 | 54 → 54 | 0 → 0 | 0 → 0 | 0 → 0 |
| small | light_0 | 0,054 → 0,052 | 54 → 54 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | heavy_count | 26,591 → 29,056 | 2993 → 2993 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | heavy_unread | 19,638 → 21,597 | 2993 → 2993 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | heavy_0 | 26,612 → 0,096 | 2152 → 111 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | heavy_14475 | 61,352 → 58,579 | 3462 → 3462 | 0 → 0 | 1141 → 1141 | 1560 → 1560 |
| medium | heavy_28950 | 60,162 → 61,300 | 3462 → 3462 | 0 → 0 | 1557 → 1557 | 1560 → 1560 |
| medium | restricted_count | 21,231 → 20,509 | 2871 → 2871 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | restricted_unread | 12,241 → 12,859 | 7283 → 7280 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | restricted_0 | 12,517 → 0,212 | 1910 → 318 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | restricted_2875 | 17,924 → 8,983 | 8543 → 13327 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | restricted_5775 | 31,074 → 18,110 | 3218 → 26621 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | light_count | 0,038 → 0,045 | 54 → 54 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | light_unread | 0,039 → 0,040 | 54 → 54 | 0 → 0 | 0 → 0 | 0 → 0 |
| medium | light_0 | 0,051 → 0,054 | 54 → 54 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | heavy_count | 65,015 → 62,833 | 8487 → 11027 | 2540 → 0 | 0 → 0 | 0 → 0 |
| stress | heavy_unread | 49,491 → 47,803 | 78899 → 78908 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | heavy_0 | 29,859 → 0,120 | 2701 → 137 | 0 → 0 | 507 → 0 | 680 → 0 |
| stress | heavy_48275 | 179,918 → 184,622 | 11057 → 11057 | 0 → 0 | 8611 → 8543 | 10483 → 10487 |
| stress | heavy_96550 | 179,960 → 187,222 | 11057 → 11057 | 0 → 0 | 10408 → 10410 | 10491 → 10484 |
| stress | restricted_count | 50,557 → 51,318 | 11027 → 11027 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | restricted_unread | 35,113 → 35,471 | 24745 → 24714 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | restricted_0 | 15,554 → 0,223 | 3009 → 448 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | restricted_9650 | 46,019 → 34,236 | 55915 → 54789 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | restricted_19300 | 63,695 → 60,304 | 51057 → 109246 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | light_count | 0,041 → 0,042 | 66 → 66 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | light_unread | 0,045 → 0,042 | 66 → 66 | 0 → 0 | 0 → 0 | 0 → 0 |
| stress | light_0 | 0,056 → 0,057 | 66 → 66 | 0 → 0 | 0 → 0 | 0 → 0 |

Stress heavy first: исходный Gather Merge/Sort external merge, 50000
строк на цикл (2 цикла), 50158 отфильтрованных на цикл в Seq Scan
Notification; B Index Scan tasks_notice_order_idx, 26 записей, одна
исключена по состоянию задачи при JOIN, LIMIT 25. Sort отсутствует.
Temp read/write 507/680 → 0/0, hit 2701 → 137. Execution 29,859 → 0,120 мс.
Restricted first: B сканирует 126 прошедших фильтр индекса записей,
104 исключены фильтром management_only на том же узле; документальный
фильтр и состояние задачи применяются в JOIN; 25 результатов.
Restricted middle B parallel ordered scan, restricted last B hit
51057 → 109246, wall 61,316 → 62,977 мс. Heavy middle/last PostgreSQL
сохраняет Gather Merge + external sort; глубина и COUNT не решены.
Light использует прежний FK-индекс и малую сортировку.
Shared read для heavy count A=2540, B=0 в отдельных планах, это различие
прогрева, не доказательство улучшения COUNT. На первом heavy page оба
read=0. Python peak практически неизменен: материализация 25 записей
уже была ограничена до P5.

#### Построение и размер

| Профиль | Build wall, мс | Размер индекса, байт |
|---|---:|---:|
| small | 1,607 | 106496 |
| medium | 28,795 | 2465792 |
| stress | 96,787 | 8159232 |
Stress прежние индексы: 27271168 байт суммарно; новый 8159232 байт
(примерно +30% к объёму индексов, не всей таблицы). FK и семантический
unique сохранены. Обычный CREATE INDEX в изолированном CI; время
блокировки и построения на рабочей базе не измерялось.

#### Запись: три реальные транзакционные пробы

| Профиль | Операция | Wall A → B, мс | INSERT A → B, мс | UPDATE A → B, мс | COMMIT A → B, мс | SQL A → B |
|---|---|---:|---:|---:|---:|---:|
| small | single | 4,731 → 4,028 | 0,239 → 0,207 | 0,000 → 0,000 | 0,241 → 0,218 | 8 → 8 |
| small | promotion | 1,668 → 1,672 | 0,000 → 0,000 | 0,142 → 0,136 | 0,312 → 0,186 | 3 → 3 |
| small | read_one | 7,600 → 7,807 | 0,000 → 0,000 | 0,493 → 0,523 | 0,245 → 0,230 | 7 → 7 |
| small | read_all | 11,511 → 10,922 | 0,000 → 0,000 | 3,324 → 2,277 | 0,340 → 0,274 | 7 → 7 |
| medium | single | 4,323 → 4,342 | 0,226 → 0,229 | 0,000 → 0,000 | 0,223 → 0,215 | 8 → 8 |
| medium | promotion | 1,767 → 1,746 | 0,000 → 0,000 | 0,184 → 0,186 | 0,189 → 0,189 | 3 → 3 |
| medium | read_one | 8,396 → 7,732 | 0,000 → 0,000 | 0,576 → 0,505 | 0,289 → 0,216 | 7 → 7 |
| medium | read_all | 133,453 → 214,148 | 0,000 → 0,000 | 97,442 → 94,918 | 12,182 → 92,735 | 7 → 7 |
| stress | single | 4,910 → 4,293 | 0,223 → 0,230 | 0,000 → 0,000 | 0,320 → 0,247 | 8 → 8 |
| stress | promotion | 1,766 → 1,789 | 0,000 → 0,000 | 0,177 → 0,179 | 0,202 → 0,209 | 3 → 3 |
| stress | read_one | 8,446 → 7,740 | 0,000 → 0,000 | 0,428 → 0,544 | 0,273 → 0,254 | 7 → 7 |
| stress | read_all | 458,214 → 533,568 | 0,000 → 0,000 | 327,992 → 360,774 | 95,894 → 109,726 | 7 → 7 |
| stress | first | 13527,462 → 13296,788 | 1362,837 → 1403,963 | 0,000 → 0,000 | 1265,484 → 956,101 | 34485 → 34485 |
| stress | repeat | 5248,083 → 5134,310 | 0,000 → 0,000 | 0,000 → 0,000 | 487,433 → 466,765 | 4857 → 4857 |

| Профиль | Операция | A: три wall, мс | B: три wall, мс | A: три COMMIT, мс | B: три COMMIT, мс |
|---|---|---|---|---|---|
| small | single | 4,731; 5,071; 3,974 | 4,713; 4,028; 3,937 | 0,253; 0,241; 0,218 | 0,218; 0,202; 0,224 |
| small | promotion | 5,441; 1,668; 1,581 | 1,672; 1,546; 1,848 | 3,990; 0,312; 0,201 | 0,186; 0,178; 0,450 |
| small | read_one | 7,600; 6,954; 13,951 | 7,807; 7,460; 7,967 | 0,245; 0,204; 5,951 | 0,230; 0,218; 0,284 |
| small | read_all | 10,983; 12,226; 11,511 | 11,299; 10,197; 10,922 | 0,340; 0,318; 0,566 | 0,263; 0,274; 0,531 |
| medium | single | 5,256; 4,323; 4,268 | 5,689; 4,342; 4,203 | 0,233; 0,200; 0,223 | 0,268; 0,215; 0,206 |
| medium | promotion | 1,799; 1,767; 1,753 | 1,785; 1,735; 1,746 | 0,191; 0,189; 0,183 | 0,188; 0,189; 0,201 |
| medium | read_one | 9,043; 8,396; 7,763 | 9,110; 7,732; 7,085 | 0,289; 0,820; 0,237 | 0,304; 0,196; 0,216 |
| medium | read_all | 124,884; 148,251; 133,453 | 222,579; 120,426; 214,148 | 13,781; 12,182; 9,142 | 92,735; 8,795; 94,724 |
| stress | single | 4,910; 9,737; 4,223 | 5,621; 4,293; 4,259 | 0,320; 5,717; 0,228 | 0,262; 0,234; 0,247 |
| stress | promotion | 1,804; 1,717; 1,766 | 1,835; 1,789; 1,733 | 0,203; 0,197; 0,202 | 0,212; 0,209; 0,191 |
| stress | read_one | 8,446; 6,797; 16,550 | 8,908; 7,740; 7,718 | 0,273; 0,196; 9,966 | 0,263; 0,254; 0,250 |
| stress | read_all | 458,214; 484,208; 455,393 | 533,568; 403,690; 585,480 | 97,647; 15,760; 95,894 | 138,762; 42,262; 109,726 |
| stress | first | 13641,584; 13143,578; 13527,462 | 12775,040; 13296,788; 13575,966 | 1540,489; 989,896; 1265,484 | 509,872; 956,101; 1353,555 |
| stress | repeat | 5190,814; 7830,638; 5248,083 | 5194,632; 5134,310; 4827,036 | 413,864; 2901,797; 487,433 | 466,765; 539,626; 185,891 |

Stress first 511 задач, 7407 новых фактов, один existing; повтор 7408
existing, без INSERT/UPDATE. 511 COMMIT на проход, SQL 34485/4857
одинаковы. Конкурентный повтор: оба worker по 4858 SQL и 0 created,
совпадение фактов; event/time concurrent dedup в регрессионной матрице.
INSERT first (сумма по 7407) 1362,837 → 1403,963 мс (+3,0%); wall
13527,462 → 13296,788 мс, интервалы пересекаются. Promotion сохраняет
read_at. UPDATE read_all stress 327,992 → 360,774 мс (+10,0%),
wall 458,214 → 533,568 (+16,4%). Medium wall 133,453 → 214,148
мс, но UPDATE 97,442 → 94,918 мс, COMMIT 12,182 → 92,735 мс.
Это наблюдаемая цена/неопределённость записи, не доказательство
универсального ускорения и не игнорируемая регрессия. Восстановление
логического состояния между повторами не восстанавливает физическую
разметку heap; после A выполнялся VACUUM ANALYZE перед построением
индекса B. Буферы, HOT/dead tuples и задержки fsync могут различаться,
нет симметричного физического snapshot и рандомизированного порядка.
Независимый RSS не измерен; high-water 128472 KiB — общий процесс.
Полные samples/INSERT/UPDATE/COMMIT в журнале №630. Вывод ограничен
отсутствием доказанной существенной систематической регрессии записи,
а не строгим равенством времени. Массовое прочтение требует наблюдения
в будущем эксплуатационном контуре.

#### Решение и физическая приёмка

Принимается один индекс: существенный выигрыш первой страницы medium/stress
(ORM stress 7,53 раза, PostgreSQL 248,8 раза, HTTP −22,9%), без изменения
видимости, алгоритмов, SQL-бюджета, P1/P2 и UI. На stress restricted first
ORM 20,843 → 4,645 мс; полный HTTP 109,325 → 99,504 мс. Малые профили
и глубокие страницы дают смешанные результаты. Не заявляется оптимизация
COUNT или unread. Не добавляются другие индексы.

`Notification.Meta.indexes` и одна аддитивная миграция
`0014_notification_order_index`. Проверка точного pg_get_indexdef,
валидности/readiness/liveness, неуникальности в существующем verify.sql.
Штатный CI: P4-схема с существующим уведомлением до AddIndex, сравнение
фактов после, чистая test DB, полный регрессионный набор, точный порядок
77 уведомлений с одинаковым timestamp по всем страницам, runtime DROP INDEX
SQLSTATE 42501, restore и обнаружение отсутствующего/изменённого индекса.
Итог штатного CI ещё не заявлен. Миграция не переписывает прежние.
Foundation Freeze сохраняется; P6, PERF-DEV, BACKEND-GATE, G06 HOLD.
DEV/PROD не затрагиваются.

### PERF-P6 — постоянная реализация и баланс

P5 окончательно принят владельцем на `1df39ef319c4204d1e268c73625b9baa73f18c14`,
CI №631 SUCCESS, 245 тестов за 40,890 с. Диагностический
[CI №633](https://github.com/lazuale/veqta-platform/actions/runs/49621291476),
`23c4d69c2f0510bb64e5aaa3c020200af5fee8db`: SUCCESS, 245 тестов за 41,414 с;
1572 измерения чтения, 72 записи, девять успешных сравнений на трёх профилях.
P6a, P6b и совместное применение приняты владельцем отдельно в границах CI.
Два частичных B-tree: (registered_at DESC, id DESC) и
(relative_path varchar_pattern_ops), оба WHERE NOT is_deleted. Вместе около
7,59 МиБ. Один штатный AddIndex-срез (два AddIndex в одной миграции
0010_document_live_indexes); ни одного изменения запросов, сервисов,
предметных предикатов, прав или прежних индексов.

| Сценарий №633 | База, мс | Вариант, мс |
|---|---:|---:|
| Stress SQL, первая страница | 27,451 | 0,068 (P6a) |
| Stress HTTP, первая страница | 80,785 | 62,885 (P6a) |
| HTTP пагинации каталогов | 72,687 | 54,103 (P6b) |
| HTTP малого конечного каталога | 65,806 | 48,826 (оба) |
| HTTP глубокой страницы реестра | 112,117 | 128,290 (P6a); 137,693 (оба) |

Глубокая выборка P6a: shared hit blocks 3278 → 97696. Не скрывать
компромисс и не менять пагинацию/планировщик ради него. Ускорение корня
архива, отдельных селективных фильтров и записи не доказано.
Предметное равенство и SQL-бюджеты сохранены в диагностическом CI.
Штатный release-контур расширен на точное физическое определение, чистую
базу, переход с P5 с исходным оригиналом, SHA и связанными строками,
Runtime DROP INDEX, backup/restore и независимые отрицательные проверки
наличия, порядка, направления, предиката и operator class.
Отдельный диагностический прогон не требуется.
[Штатный CI №634](https://github.com/lazuale/veqta-platform/actions/runs/49624435953/job/152828232646)
SUCCESS на `b05a251bb20f4cc76b8920fc5f18127f6ed7446f`, VEQTA_PERF_CI=0,
245 тестов за 55,168 с. makemigrations --check: No changes detected.
Переход с P5: совпали все строки Tasks/Documents и SHA исходного файла.
На чистой базе оба определения совпали с мигрированной; validity/ready/live
true. Runtime ACL, DROP INDEX (42501), PostgreSQL dump/restore, сохранение
связанных данных и семь независимых проб дрейфа PASS: отсутствие каждого,
порядок полей, направление сортировки, два неверных предиката, operator class.
После каждой отрицательной пробы восстановлена корректная схема и повторно
пройден верификатор; прежние проверки P2/P5 и общий drift PASS.
Оригинал сохранён на локальной файловой системе CI, не SMB backup.
Заключительный штатный CI на документационной ревизии — отдельные ворота.

#### Баланс P1–P6

Строки: git diff --stat по принятым границам P1–P5 и срезу постоянного P6,
добавления/удаления. Прикладной код включает шаблоны и Meta, не включает
миграции, диагностику, release-тесты и документы. Число тестов —
прирост штатного Django suite на соответствующем принятом этапе, не
число утверждений и shell-проверок. Времена внутри одного эксперимента.

| Этап / проблема | Минимальное изменение | Доказанный эффект | Индексы / миграции | Прикладные строки | Регрессии | Ограничения |
|---|---|---|---|---:|---|---|
| P1: адресные повторные чтения | пакет существующих ключей под Task lock | №612 stress repeat 12521 → 4857 SQL; wall 8191,673 → 4700,639 мс | 0 / 0 | +13/−4 | +4 теста: mixed, точные ключи, rollback, конкурентность | first +766 SQL; mixed wall не ускорен |
| P2: глобальная история anchor | эквивалентный kind-фильтр и partial | №620 stress старая задача 25,690 → 0,018 мс; hits 7100 → 5 | 1 / 1 | +16/−6 | +1 тест anchor и физические проверки | полный повтор существенно не ускорен; DDL |
| P3: коррелированный Exists | раздельные count | №624 stress корректные периоды предмет −34–50%, HTTP −25–35% | 0 / 0 | +5/−5 | +1 тест SQL-бюджета/сводки | +1 SQL; отдельные statement snapshots |
| P4: неограниченный выбор оригиналов | 25 вариантов, сохранение выбора и текста | №627 10000 → 25; HTTP 1038,862 → 34,466 мс; peak 83765865 → 550746 байт | 0 / 0 | +92/−25 | +4 теста межстраничного выбора, ошибок и конкурентности | COUNT/OFFSET, размер выбранного набора, полный POST |
| P5: сортировка Notification | составной B-tree | №630 stress heavy first SQL execution 29,859 → 0,120 мс; HTTP 153,640 → 118,416 мс | 1 / 1 | +3/−0 | +1 тест стабильного порядка и физические проверки | глубокие страницы/счётчик без ускорения; запись/размер |
| P6: сортировка Documents, префикс архива | два частичных B-tree | №633 stress first SQL 27,451 → 0,068 мс; HTTP каталогов 72,687 → 54,103 мс | 2 / 1 | +13/−0 | +0 Django; физические проверки | deep HTTP до 137,693 мс; 7,59 МиБ; корень/запись не ускорены |

Итого: четыре индекса, три миграции; прикладные +142/−40, нетто +102
строки; 234 → 245 штатных тестов в принятых P1–P5, P6 без новых Django
тестов (физические гарантии добавлены в существующий release-контур).
Границы: 969e542 → 8e5ff11 → 863cf33 → c25b63c → e897385 → 1df39ef;
P6 диагностическая база 23c4d69. Отдельно по P1–P5: миграции +32/−0,
регрессионные Django тесты +452/−8, физический verifier/release +76/−0,
диагностика tests/perf_ci.py +1027/−66, workflow +35/−5, документация
+935/−19. P6 до постоянной реализации: диагностика +449/−2, workflow
+7/−1; постоянный P6: миграция +25/−0, физический verifier/release
+153/−2, Django suite +0/−0. Документация P6 учитывается отдельно
в сравнении 23c4d69 с заключительной ревизией. Всего вне приложения:
миграции +57/−0; Django регрессии +452/−8; физический контур +229/−2;
диагностика +1476/−68; workflow +42/−6; документация — отдельная категория.

#### Обязательный PERF-DEV (план на момент P6)

Дополнительно к разделу 10: перед миграцией сверить фактический SHA, размеры,
распределения и существующие планы; снять сопоставимый baseline, оценить
свободное место, блокировки и длительность построения всех четырёх индексов,
запланировать окно и штатное восстановление. После миграции проверить
точные физические определения, ACL, validity и backup/restore в изолированном
контуре. На реальных распределениях проверить первую/глубокую страницы
реестра (включая buffers, p50/p95), фильтры, picker, удалённые/заменённые
и pending, корень и конечные/глубокие каталоги, пагинацию, повтор/регистрацию,
пакет, замену, перенос, удаление/восстановление и стоимость записи.
Повторить измерения P1–P5: first/mixed/repeat, anchor длинных/старых задач,
управленческая сводка, выбор результатов, уведомления включая deep/count.
Сопоставить HTTP/SQL/память, конкурентность, фактическое CIFS и хеширование;
проверить файловые оригиналы и резервную копию БД отдельно. Не активировать
timer и не изменять глобальные параметры без отдельного допуска. Не
утверждать SLA, промышленную готовность или BACKEND-GATE по данным CI.
Foundation Freeze сохраняется; PERF-DEV, BACKEND-GATE, G06 HOLD.

## 16. PERF-DEV — эксплуатационная приёмка

16.12.2026, принятый и развёрнутый SHA `1cf837132e159db38225889427b1b5e747942b39`;
[CI №635](https://github.com/lazuale/veqta-platform/actions/runs/49624958952)
SUCCESS, 245 тестов за 53,464 с. A05 CONDITIONAL PASS принят владельцем
в A06. P1–P6 окончательно приняты; новых оснований для оптимизации нет.
Планы §10 и P6 выполнены в доступных границах, не все стрессовые
профили воспроизведены на DEV.

A05.1: 11 задач, 79 событий Tasks, 17 документов, 25 уведомлений;
PostgreSQL 19.0, Python 3.14.4, Django 6.1.4, 8 CPU, RAM 23 ГиБ,
два sync worker. Реальные HTTPS запросы: 19 сценариев × 10 измерений
(после прогрева), ещё 30 запросов трёх параллельных клиентов, 0 ошибок.
Полное время ответа с TLS; медианы последовательных 39,9–59,7 мс,
p95 при n=10 равен максимуму. Параллельные p50/p95:
реестр Tasks 70,3/94,8, Documents 49,9/99,7, сводка 52,1/117,2 мс.
RSS сумма workers +5,9 МиБ по двум снимкам, не измерение пика.
12 проб реальных ORM-функций, планы EXPLAIN ANALYZE BUFFERS;
4/4 индекса valid/ready/live. P5 использован планировщиком;
Seq Scan малых таблиц ожидаем, планировщик не менялся.

| Проба | SQL | Медиана функции, мс |
|---|---:|---:|
| P1 существующий ключ | 1 | 0,719 |
| P2 anchor / возобновление | 3 / 3 | 2,742 / 2,836 |
| P3 сводка | 6 | 7,932 |
| P4 выбор результата (пустой набор) | 1 | 2,333 |
| P5 уведомления | 4 | 7,528 |
| P6 реестр / поиск | 3 / 3 | 3,630 / 5,105 |
| P6 корень / конечный каталог | 4 / 4 | 4,685 / 4,460 |

A05.2: реальный HTTPS → Gunicorn → PostgreSQL/CIFS, синтетические
оригиналы, единичные замеры; полная операция, не чистая скорость SMB.

| Профиль | Регистрация, с | Скачивание, с |
|---|---:|---:|
| 1 МиБ | 0,169 | 0,062 |
| 10 МиБ | 0,420 | 0,150 |
| 100 МиБ | 2,732 | 1,000 |
| 250 МиБ / 20 файлов | 8,553 | 3,512 (сумма 20 скачиваний) |

10 МиБ параллельно с регистрацией 100 МиБ — 0,086 с, точный SHA.
Повтор 1 МиБ — 0,075 с; повтор позиции группы — 0,326 с, 20
подтверждений, без дублей. Лимиты 100 МиБ + 1 байт, 250 МиБ + 1 байт
и 21 файл — HTTP 400, состояние неизменно. HTTP 413 сверх 260 МиБ
не проверен. storage_roots + trash: медиана 8,136 мс, четыре findmnt
в storage_roots; раздельные fsync/link/stat не измерялись. Сверка 40
оригиналов с SHA-256 — 4,355 с, staging/pending/отклонения 0,
предшествующие данные неизменны. 361 МиБ синтетических PERF оригиналов.

Ограничения: малый DEV, нет сопоставимого дорелизного замера, возможен
файловый кэш, P4 пустой набор, длинная история и deep pagination
доказаны только в соответствующих CI профилях (компромисс P6 сохранён).
Длительная нагрузка, peak RSS, PG waits под нагрузкой и репрезентативные
распределения остаются эксплуатационными границами. Конкурентность
временной команды и аварийные файловые сценарии — CI, не повторены
разрушительно на DEV. A04 подтверждает штатную дедупликацию и расписание.
PostgreSQL restore доказан отдельно; DB + SMB recovery и изоляция —
IT-SMB OPEN. Не заявлять SLA, процент ускорения DEV или промышленный PASS.
Журналы в каталоге приёмки из [operations](operations.md):
`a05-read-bbd6ea52.log`, `a05-single-8865b0f1.log`,
`a05-batch-c96cb2ed.log`. Актуальные ворота и остатки — §0 roadmap.
