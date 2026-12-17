# VEQTA — C02 / Clean Physical Data Model v1.0

> **SF-02.1 — Independent Originals, CI SUCCESS / OWNER ACCEPTANCE PENDING, 17.12.2026.** Групповые технические контракты в прежних разделах являются историческими. Удалены две модели посредством documents/0004_independent_originals; отдельный оригинал сохраняет существующий протокол публикации. Реальное изменение состава WorkDocument увеличивает Work.revision в той же транзакции; повторное прикрепление существующей связи не создаёт технической записи и не изменяет revision. Обычная публикация каждого нового оригинала не зависит от версии предыдущего файла. Независимые replay, MOVE и DocumentCorrectionReceipt сохраняются до отдельных разрешений. [Актуальный срез](clean-foundation.md#sf-021--independent-originals). [CI №714](https://github.com/lazuale/veqta-platform/actions/runs/50027299053) подтверждает 33 физические таблицы, 32 управляемые модели и отсутствие расхождений схемы на прикладной ревизии `cff8a04f0eaec270f739a631e44397975bd816a7`. Решение владельца о приёмке ожидается.

> Историческая прикладная база C08: `a523639cabea62306ae4756308c1068eddb7fb46`, CI №691 — SUCCESS, 116 тестов. [Историческая контрольная отметка C08](clean-foundation.md#c08-gate--функциональная-полнота-и-интеграционная-приёмка). Исходная отметка C02 и последующие срезы ниже исторические.

16.12.2026. **C01 и C02 ACCEPTED (владелец: «Продолжаем» для C02).** Источники: [Clean Foundation / семантика](clean-foundation.md), [Product Canon](target-canon.md). Исходная ревизия принятой семантики: 9cfe94f7d9400c74e0f9721574f7ab70095087cb. Не переносим старую схему, PK, приложения или миграции. Исторический N02 не нормативен. C03 реализует только начальные модели; остальные появляются по срезам. Старые DEV/PROD не изменять.

## 1. Физические соглашения и владельцы

Django/PostgreSQL; accounts.User на AbstractUser без предметных полей; штатные Auth/Groups/Permissions. directories: Direction, Operation, Organization, Site, DocumentType. work: Work, связи, Request, RequestEntry, Reminder, WorkEvent, идентификаторы. documents: Document, DocumentEvent, ArchiveOperation, идентификаторы. portal: read-only композиция/представления, без предметных таблиц. config: настройки. Общий Python-модуль только при фактическом переиспользовании; не создавать отдельные Django-приложения для запросов/напоминаний/истории.

Обозначения: PK — BigAutoField (все предметные таблицы, кроме UUID ArchiveOperation); FK по умолчанию NOT NULL, on_delete=PROTECT; optional FK — null=True/blank=True; строки необязательные — blank=True/default="", не NULL; даты необязательные — NULL; timestamp — DateTimeField timezone-aware; date — DateField. USE_TZ=True, Europe/Moscow. Не хранить вычисляемые названия, overdue, counters, search-result cache. Для TextChoices/IntegerChoices — DB CHECK допустимых значений. Для обязательного текста — strip в форме/сервисе, CHECK непустого значения после учёта whitespace. Для необязательных строк — нормализация по семантике, не менять исходные обозначения. DB CHECK с nullable полями формулировать явно (обе NULL или обе NOT NULL), не полагаться на UNKNOWN.

Физические типы ниже — Django-поля, не ручной SQL DDL. PROTECT — поведение ORM при удалении, FK — гарантия ссылочной целостности БД; не объявлять PROTECT отдельным PostgreSQL ON DELETE-механизмом. Runtime без DDL, миграции отдельной ролью. Не разрешать прямой CRUD предметных таблиц в Admin; обычные изменения через единые команды. Не считать full_clean автоматически вызываемым save. Constraints + forms + предметная транзакция, не собственный фреймворк.

## 2. Справочники и общий контекст

| Модель | Поля сверх PK | Ограничение/семантика |
|---|---|---|
| Direction | code Char(64), name Char(120), is_active Boolean=True | unique code, стабильный; 12 принятых направлений |
| Operation | code Char(64), name Char(120), is_active Boolean=True | unique code; «other» требует уточнение |
| Organization | code Char(64), name Char(255), short_name Char(120) optional, is_active Boolean=True | unique code; short_name для отображения, fallback name |
| Site | code Char(64), name Char(255), is_active Boolean=True | unique code; независимый объект |
| DocumentType | code Char(64), name Char(120), is_active Boolean=True | unique code; вид, не назначение |

Коды — ASCII lower snake_case, неизменяемы после использования; имя не ключ. Не требовать 1С GUID/внешних ID без принятой интеграции. Не вводить Department/Employee/Equipment/Recipient или ArchivePolicy на старте: подтверждённой потребности нет. Не выдумывать перечень реальных организаций и участков. Direction seeds: waybills, fuel, transport, vehicle_operation, incidents, equipment, workwear, personnel, meals, production, administration, reference (соответствуют порядку канона). Operation seeds: receipt, provision, check, reconciliation, correction, agreement, preparation, accounting, movement, inventory, investigation, execution, other. DocumentType seeds: service_note, act, register, report, timesheet, waybill, order, application, letter, protocol, photo, invoice, upd, other. Согласованные русские названия из канона, не новая терминология. Справочники через Admin; код/имя nonblank; используемые значения не удалять, деактивировать. Seed migration только для стабильных классификаторов, без реальных сотрудников/организаций/участков.

Abstract ContextFields: direction FK, organizations M:N Organization, sites M:N Site, period_start/date NULL, period_end/date NULL. Использовать abstract model с уникальными related_name и именами constraints через app/class placeholders. Автоматические M:N through Work.organizations, Work.sites, Document.organizations, Document.sites: PK, FK родителя, FK справочника, unique pair, индексы FK; стандартные auto-created through допустимы (нет пользовательского удаления родителей; не добавлять явные through только для PROTECT, если нет доп. семантики). Пустой список = не указано; нет scope, фиктивной «Общей» организации и отношения Organization↔Site. CHECK периода: (start IS NULL AND end IS NULL) OR (start IS NOT NULL AND end IS NOT NULL AND start <= end). Независимое хранение контекста Work/Document; M:N устанавливаются только в предметной транзакции. Новые значения должны быть активны; сохранение уже использованного неактивного значения разрешено, если не меняется классификация.

## 3. Work

| Поле | Django тип / правило |
|---|---|
| id | BigAutoField PK |
| direction, organizations, sites, period_start/end | ContextFields |
| operation | FK Operation |
| subject | Char(255), optional; обязательно при operation.code=other (сервис) |
| description | TextField, optional |
| created_by | FK User |
| created_at | DateTimeField, default timezone.now, immutable |
| assignee | FK User optional; default создатель при регистрации, явно можно не назначать |
| priority | PositiveSmallIntegerField, choices 1 normal / 2 high / 3 critical, default 1 |
| status | Char(16), open/completed/cancelled, default open |
| due_on | DateField optional |
| completed_on | DateField optional; текущая фактическая дата завершения |
| closed_at | DateTimeField optional; текущее время фиксации закрытия |
| closed_by | FK User optional |
| cancellation_kind | Char(16), "" / unnecessary / erroneous; только cancelled |
| revision | PositiveIntegerField, default 1, >=1 |

Нет title, wait_until, additional_direction, deleted_at, updated_at без потребности, current_result text как второй источник. Автонаименование из operation/direction/subject/org/site/period; форматирование детерминированное, не уникальное. Текущий итог читается из последнего события completed при status=completed; исторические итоги из всех событий. Даты/автор текущего закрытия — осознанная проекция для простого CHECK и фильтра; событие — исторический факт, изменение проекции и события атомарно. При reopen очищать completed_on/closed_at/closed_by/cancellation_kind; старый итог не становится текущим. Причина отмены хранится в событии, cancellation_kind — различение для статистики, не новый статус.

CHECK:
- open: completed_on, closed_at, closed_by NULL; cancellation_kind="";
- completed: completed_on, closed_at, closed_by NOT NULL; cancellation_kind="";
- cancelled: completed_on NULL; closed_at, closed_by NOT NULL; cancellation_kind in unnecessary/erroneous;
- status, priority, revision допустимы, период валиден.
Сервис: фактическая дата не в будущем; завершение требует явного текста/выбранных оригиналов результата, нет waiting-запросов; ошибочная отмена не засчитывается как выполненная/реально отменённая работа. Отмену/возобновление сопровождать причиной. Не требовать основание, если объективно его нет; известное основание сохранять. Срок необязателен, open без срока видим.

## 4. Document и связи

| Поле | Django тип / правило |
|---|---|
| id | BigAutoField PK |
| direction, organizations, sites, period_start/end | ContextFields, независимый снимок |
| document_type | FK DocumentType |
| subject | Char(255), optional; предзаполнение из предмета Work, можно уточнить |
| number | Char(120), optional, исходное значение |
| document_date | DateField optional |
| registered_by | FK User |
| registered_at | DateTimeField default now |
| original_filename | Char(255), nonblank, без каталога, immutable |
| size_bytes | PositiveBigIntegerField, >0 (пустой файл не архивировать) |
| sha256 | Char(64), lowercase hex, db_index=True, НЕ unique |
| relative_path | Char(512), nonblank, серверный безопасный путь |
| revision | PositiveIntegerField default 1, >=1 |

Нет title, extension (выводится из original_filename), is_deleted, replaced_by, lifecycle. Документальная дата и период могут оба отсутствовать. Имя для интерфейса вычисляем; сохранённый путь — фактическое размещение, не property от текущего справочника. UniqueConstraint(Lower(relative_path)); NFC, ограничения компонента и полное UNC ограничение; действительный no-overwrite на SMB обязателен, SQL lower не доказательство файловой эквивалентности. SHA+size проверяются при публикации и recovery; совпадение SHA предлагает reuse, не блокирует отдельную подтверждённую архивную идентичность.

WorkDocument: id, work FK, document FK, role Char(16) basis/material/result; unique(work,document,role), CHECK enum. Текущая связь, не факт истории. При прикреплении/смене/исправлении роли WorkEvent сохраняет документ и роль. Публикация Document и первой WorkDocument атомарна в БД после подтверждения файла. Нельзя оставить оригинал без Work, нельзя удалить связь, если исчезнет действующая принадлежность документа к работе с реальным историческим использованием (RequestEntry/завершение). Ложную связь исправить атомарно; если нет правильной работы/файл ошибочен, не выдумывать основание, отдельный административный инцидент. Исторические FK не исчезают при изменении текущего назначения.

WorkIdentifier: id, work FK, value Char(255), normalized Char(512). DocumentIdentifier аналогично document FK. UNIQUE(parent,value), CHECK непустого value/normalized, индекс normalized. value = исходное написание с обрезкой внешних пробелов/NFC (ведущие нули, регистр сохраняются); normalized = общий алгоритм casefold/NFC с ограничением длины, не уникально. Массовая вставка строк/столбца; не дробить на работы. Варианты написания с пробелами/визуально сходными буквами — только дополнительный поисковый ключ/сопоставление в C08, не identity. Не заводить FTS/триггеры до измерения. Номер документа — строка, поиск по нему без подмены исходного реквизита.

## 5. Request и контакты

| Request поле | Тип / смысл |
|---|---|
| id | PK |
| work | FK Work |
| subject | Char(255), nonblank |
| recipient | Char(255), nonblank |
| initial_due_on | DateField NOT NULL, неизменяемый первоначальный срок |
| due_on | DateField NOT NULL, текущий срок |
| created_by | FK User |
| created_at | DateTimeField default now |
| status | Char(16), waiting/fulfilled/cancelled |
| closed_at | DateTimeField optional |
| closed_by | FK User optional |
| cancellation_kind | Char(16), "" / unnecessary / erroneous |

initial_due_on и due_on — разные факты, не независимые копии одного атрибута: первый сохраняет исходное обязательство, второй изменяется только с WorkEvent. Если запроса ещё не было, не создавать фиктивную sent. Request и первая sent-запись создаются в одной транзакции; факт отправки читается из неё. Нет дублированных контекста/assignee/ответа/даты отправки. CHECK статуса и закрытия аналогичен Work без completed_on: waiting → closed_at/by NULL, cancellation_kind=""; fulfilled → закрытие NOT NULL, cancellation_kind=""; cancelled → закрытие NOT NULL, причина типизирована. Содержательная причина — WorkEvent. Возобновление ошибочно закрытого запроса только при open Work, с причиной и сохранением фактов.

| RequestEntry поле | Тип / смысл |
|---|---|
| id | PK |
| request | FK Request |
| kind | Char(16), sent/repeated/response |
| response_kind | Char(16), ""/partial/sufficient/late |
| occurred_on | DateField NOT NULL, фактический день контакта |
| recorded_at | DateTimeField default now, immutable |
| actor | FK User |
| text | TextField optional (ответ требует текст или документ) |
| command_key | UUIDField unique, immutable |
| fingerprint | Char(64), неизменяемый SHA-256 канонических параметров команды |
| documents | M:N Document через RequestEntryDocument |

RequestEntryDocument: id, entry FK, document FK, unique pair; FK PROTECT. Хранит конкретный оригинал контакта, не ссылку на изменяемый WorkDocument. CHECK: response требует response_kind из partial/sufficient/late; sent/repeated — пустой response_kind. Conditional unique(request, kind=sent) обеспечивает не более одной sent; создание Request+sent обеспечивает не менее одной. Точное время контакта не обязательно известно, календарная дата не выдумывает час; recorded_at — точный системный момент. sent может быть зарегистрирован задним числом; дата повторения/ответа не раньше исходного обращения (исправление ошибки отдельным действием), не в будущем. Реальный факт ответа после закрытия — late, статус не меняет. sufficient переводит waiting → fulfilled только после авторизации и проверки документов/текста. partial не закрывает. Повтор не меняет срок. subject/recipient исходного обращения не переписывать; если исправление ошибочного ввода действительно нужно — WorkEvent старое/новое, исходный смысл сохраняется. Новый предмет/независимый адресат — новый Request. Не создавать RequestEntry для переноса срока/отмены, это WorkEvent.


Реализация C07.1 находится в `work.request_services`. Отпечаток необходим, потому что после коррекции предмета или переноса срока исходный POST нельзя надёжно сравнить с текущим Request. В него входят тип контакта, фактическая дата, содержимое, набор оригиналов, а для sent — исходные предмет, адресат и срок. Порядок выбора оригиналов значения не имеет. Work и автор проверяются по FK, дальнейший контакт также проверяет Request. Изменяемая проекция срока, закрытия и уточняемых реквизитов содержится только в Request.

Для нового позднего ответа C07-R1 проверяет нижнюю границу фактической даты. При отмене это календарный день `Request.closed_at` в Europe/Moscow. При исполнении это `occurred_on` единственного достаточного ответа с `recorded_at`, равным текущему `Request.closed_at`, и с тем же актёром закрытия. День границы допустим. Отсутствующая или противоречивая история даёт контролируемый отказ. [C07-R1](clean-foundation.md#c07-r1--адресные-исправления)

`work.0005_requests` вводит FK WorkEvent.request с CHECK соответствия четырём видам C07.1. Связь того же Work для события и оригиналов проверяется предметными командами под блокировкой Work. Выборка хронологии объединяет идентификаторы событий и контактов через SQL UNION ALL, применяет сортировку и пагинацию, затем загружает записи текущей страницы. Фактическая дата остаётся атрибутом источника.

Runtime получает UPDATE только у subject, recipient, due_on и текущих полей закрытия Request. Первоначальный срок, родительская работа и регистрационные реквизиты остаются неизменяемыми. Для RequestEntry и RequestEntryDocument разрешены чтение и вставка. WorkEvent сохраняет прежний append-only контракт.

## 6. Reminder

| Поле | Тип |
|---|---|
| id | PK |
| work | FK Work |
| request | FK Request optional |
| text | Char(255), optional (выводится из контекста, если пуст) |
| remind_at | DateTimeField |
| created_by | FK User |
| created_at | DateTimeField default now |
| resolved_at | DateTimeField optional |
| resolved_by | FK User optional |
| resolution | Char(16), ""/done/cancelled |

CHECK: либо resolution="" и resolved_at/by NULL, либо resolution in done/cancelled и обе NOT NULL. request.work == work — сервис под lock Work. work FK нужен для напоминаний без запроса и общего потока; это стабильная принадлежность, не копия изменяемого контекста. Создание только для open Work и waiting Request при наличии связи. При закрытии запроса/работы отменить оставшиеся активные напоминания, не считать выполненными. Актёр — закрывающий сотрудник. Перенос и обработка фиксируются WorkEvent. Нет периодического расписания, получателей и отдельного status. resolved_at NULL — активное напоминание; remind_at <= now — требует внимания. Сроки Work/Request — date, просрочка due_on < localdate при открытом состоянии.


`work.0006_reminders` создаёт Reminder и условный индекс `work_reminder_active_at_idx` по `remind_at` для `resolved_at IS NULL`. FK Work, Request и обоих пользователей защищены. Сервис проверяет принадлежность Request, состояние родителей и актуальный снимок времени и текста после блокировки. Правило блокировок для этого контура — Work, действующий пользователь, при необходимости Request, затем Reminder. Автоматическое прекращение получает актёра и момент родительской команды.

WorkEvent.reminder допускает NULL. `work_event_scope_ck` разрешает ровно один подходящий FK для событий запроса или напоминания. Для остальных событий обе ссылки пусты. История напоминаний хранит параметры создания, изменения старых и новых значений и причину прекращения. Пользовательские записи используют существующие WorkEvent.command_key и отпечаток команды.

Runtime получает SELECT и INSERT на Reminder и адресный UPDATE `text`, `remind_at`, `resolved_at`, `resolved_by_id`, `resolution`. Work, Request, автор и время регистрации защищены SQL-правами. DELETE Reminder отсутствует.

## 7. История: защита фактов без event sourcing

| WorkEvent поле | Тип |
|---|---|
| id | PK |
| work | FK Work |
| request | FK Request optional |
| reminder | FK Reminder optional |
| kind | Char(32), закрытый enum |
| actor | FK User |
| recorded_at | DateTimeField default now |
| occurred_on | DateField optional, обязательно для completed |
| text | TextField optional |
| details | JSONField default dict, фиксированная схема для kind |
| command_key | UUIDField optional, unique для непустого, только anchor команды |
| documents | M:N Document через WorkEventDocument |

WorkEventDocument: id, event FK, document FK, unique pair; PROTECT. Это исторические ссылки, не WorkDocument. Для completed — конкретные выбранные result-оригиналы. В details события хранится читаемый снимок названия, исходного имени и архивного контекста каждого результата, привязанный к PK существующей исторической ссылки. Состав результата читается по WorkEventDocument. Для attached/detached — конкретный оригинал и роль в details. Для повторного получения уже связанного файла — document_received (реальный факт, не дубликат attach). История сохраняется при исправлении связей. FK сохраняются независимо от имени/пути. Снимок имени и нужных архивных реквизитов при факте — details, не второй редактируемый Document.

Kinds: registered, edited, assigned, completed, cancelled, reopened, comment, document_attached, document_detached, document_historical, document_received, request_due_changed, request_cancelled, request_corrected, request_reopened, reminder_created, reminder_changed, reminder_resolved. Запросы/ответы sent/repeated/response читаются непосредственно из RequestEntry, не копируются в WorkEvent. Регистрация оригинала читается из Document и первичной связи без дублирования строки хронологии. CHECK: kind допустим; request_* требуют request FK и reminder NULL; reminder_* требуют reminder FK, request NULL (получаем через Reminder); остальные оба NULL. completed требует occurred_on; для остальных occurred_on только при документальном факте, если известна дата. Уникальная registered на Work (conditional unique); регистрация Work+registered атомарна. completed содержит текст или хотя бы один WorkEventDocument. Миграция work.0004_documented_completion убирает completed из CHECK work_event_text_ck. Непустой текст остальных предусмотренных событий и обязательная occurred_on у completed сохраняются на уровне БД. Наличие текста или исторической связи проверяет единый сервис в транзакции закрытия. details: registration snapshot (контекст/имя/исходные сроки), changes (old/new ID, display, значения), close reason/type, role, document snapshot; только известная схема для каждого kind, без динамического конструктора полей. Запрещено использовать JSON вместо FK, current status или due.

DocumentEvent: id, document FK, actor FK, recorded_at, kind Char(16) metadata_changed/path_changed, details JSONField с изменёнными значениями и отпечатком команды, обязательная причина text, уникальный command_key UUID. DocumentCorrectionReceipt фиксирует ключ, Document, автора и отпечаток коррекции без изменений. Изменение реквизитов/пути и событие одной транзакцией. Не дублировать факт в каждую связанную Work. Текущие проекции Work/Request и события изменяются атомарно. Удаление зарегистрированных предметных объектов через UI/API/Admin отсутствует; отмена erroneous отличима от unnecessary. Техническое устранение ошибочно опубликованного чувствительного файла — нерешённый эксплуатационный контракт, не статус Document.

Хронология: по recorded_at, стабильный tie-breaker (тип источника, PK), фактическая дата отдельно. Исторический результат читается из события завершения и его документов; текущий результат только если Work completed. Ни одно открытие страницы, поиск, скачивание не порождает предметное событие.

## 8. Файловый контур: минимальное долговечное намерение

ArchiveOperation — техническая, не пользовательская сущность. Один operation — одна публикация оригинала или безопасная коррекция физического размещения; ключ UUID создаётся сервером до операции, повтор использует тот же ключ.

| Поле | Тип / смысл |
|---|---|
| id | UUIDField PK |
| kind | Char(16), publish/move |
| state | Char(16), pending/committed/done/aborted |
| actor | FK User |
| work | FK Work optional, обязательно при publish |
| document | FK Document optional, обязательно при move и после committed publish |
| source_path | Char(512), optional, move only |
| target_path | Char(512), nonblank |
| size_bytes | PositiveBigIntegerField >0 |
| sha256 | Char(64), lowercase hex |
| payload | JSONField, входной снимок до commit, отпечаток команды для повторов; для committed move также подтверждённая файловая идентичность до очистки |
| created_at | DateTimeField default now |
| finished_at | DateTimeField optional |
| reason | TextField optional, обязательно для aborted |

staging path вычисляется из UUID в служебной области, не передаётся пользователем. publish: work NOT NULL, source_path пусто, document NULL до commit; после commit document NOT NULL. move: work NULL, document NOT NULL, source_path nonblank и отличается от target_path по принятой канонизации, payload содержит ожидаемую revision, новые метаданные и причину. Реквизиты с изменением пути фиксирует одна команда. CHECK enum, digest, size, поля по kind/state, terminal state ↔ finished_at, aborted reason. Aborted означает подтверждённое отсутствие неопубликованного принадлежащего операции файла/безопасный отказ; не помечать aborted, пока есть неопределённый файл. UniqueConstraint(Lower(target_path), condition=state in pending/committed); одна активная операция move на Document; один publish-intent на опубликованный Document (conditional unique document при kind=publish, не NULL). Cross-table path reservations и old-path cleanup проверять под единым коротким lock резервирования, не полагаться на CHECK между таблицами. Document path уникален. Реальная эксклюзивная запись архива и no-overwrite обязательны. SHA совпадение при параллельных загрузках проверяется под короткой сериализацией резервирования; если совпал ожидающий intent, дождаться подтверждённого исхода/повторить, не создать молчаливый дубликат.

Протокол:
1. Приём upload вне долгой DB-транзакции, staging с UUID, проверка байтов и лимитов. В транзакции — проверка роли/Work/активных справочников, выбор reuse или подготовка неизменяемого intent, безопасное резервирование target. Название не identity; конфликт разрешать уникальным UUID-суффиксом. Файл на target никогда не перезаписывать.
2. Публикация в пределах разрешённого SMB; временный файл в целевом каталоге, проверка и безопасная no-replace публикация. Не обещать конкретную атомарность rename/link на SMB до фактической проверки C06. Сбой оставляет pending; recovery сверяет резервирование/принадлежность/размер/SHA, не присваивает произвольный чужой файл. 
3. В короткой транзакции заново проверить Work/права/контекст и состояние intent, подтвердить публикацию, создать Document + первый WorkDocument + историческое событие и перевести intent committed. Для move — после подтверждения target и актуальной revision обновить метаданные и path + DocumentEvent + committed; старый оригинал пока сохранён. Не изменять метаданные в случае неподтверждённой публикации.
4. После commit безопасно удалить только принадлежащий операции staging/старый путь после проверки SHA, размера, актуальности ссылок и отсутствия чужих владельцев; done. При сбое cleanup повторяем, не регистрируем заново. Старый путь зарезервирован до done, не использовать для другой операции. Не путать техническую очистку дубликата после move со штатным удалением Document.
5. При несогласованном состоянии fail closed, технический reconcile/оператор; не удалять неподтверждённые байты. Не показывать Document до успешного DB commit. Никаких публичных статусов «загрузка», «ошибка», «удалён». Долговечное намерение не корзина. Законченные intent сохраняют идентичность повторного POST; очистка receipts допускается только при отдельно определённом безопасном сроке/механизме, не автоматически. Никакого фонового broker, достаточно management command для технического восстановления.

Одна операция не гарантирует общую DB/SMB atomicity; гарантия — отсутствие ложной регистрации и возможность восстановить согласованность. Перед финальной production приёмкой доказать ACL/координированную резервную копию/restore и инцидент ошибочного оригинала. Путь: направление / одна организация либо «Межорганизационные»/«Без организации» / год окончания периода / месяц если период в одном месяце, иначе год; дата документа или регистрации fallback при отсутствии периода. Долгосрочные направления — год (константа правила, без таблицы политики; конкретный перечень проверить до C06, не придумать). Имя из вида/предмета/организации/участка/периода/номера, без повтора реквизитов, сохранять расширение. Изменение текста/переименование справочника не требует автоматического move; коррекция архивной принадлежности — при необходимости безопасное перемещение. Case-only move не вводить без доказанного сценария. Лимиты загрузки и проверка реальной SMB-семантики — C06.

## 9. Команды, конкурентность и повтор

Единая серверная точка записи на предметную операцию (обычные функции, не Command Bus). Формы валидируют ввод, команды — полномочия/актуальность/инварианты, БД — FK/unique/CHECK. При изменении работы lock Work первым; Request/Reminder после него, связанные Document по PK. При нескольких Work — упорядоченные PK, затем Document. Document-only коррекция не захватывает Work после Document; если нужны обе стороны, порядок Work → Document. Архивное резервирование: короткий PostgreSQL transaction advisory lock фиксированного ключа для пересекающихся путей/дубликатов (или доказанно эквивалентный минимальный способ C06), никогда не держать во время upload/SMB I/O. ArchiveOperation lock после родителя в DB-командах; длительный файловый шаг сериализовать per-intent технической блокировкой/lease, конкретная безопасная реализация проверяется в C06. Не утверждать полный deadlock-free протокол до файловых тестов.

Work.revision проверяется при редактировании существенных текущих полей, назначении/закрытии/возобновлении; увеличение в той же транзакции. Независимый комментарий/добавление материала не обязан инвалидировать обычную форму; завершение перепроверяет активные запросы и выбранный результат под lock. Document.revision — аналогично при коррекции. Для переносов срока Request/Reminder сравнить ожидаемый старый срок и текущее состояние после lock, не добавлять отдельный revision без нужды. Права перепроверять в транзакции, пользователь должен быть активен. Изменение активного справочника не должно гоняться с его деактивацией (проверка выбранных новых значений с согласованной блокировкой). Не использовать signals для скрытых изменений M:N/статусов.

Idempotency: сервер выдаёт UUID для мутации, уникальный anchor WorkEvent.command_key, RequestEntry.command_key или ArchiveOperation.id/DocumentEvent.command_key; одна команда — один anchor, производные события без ключа. Создание Work+registered, Request+sent и изменение состояния атомарны, конфликт unique при повторе откатывает всю попытку; проверить актёра, цель, kind, исходные параметры по immutable snapshot (в details либо техническом payload; RequestEntry исходные параметры контакта и первичный срок; для команд с изменяемыми связями сохранить минимальный fingerprint в anchor, не использовать текущее состояние как доказательство идентичного повтора). Повтор того же действия возвращает существующий результат; несовпадение ключа/входа — конфликт. Не добавлять глобальную таблицу всех команд. Уникальность ключа в пределах anchor-типа; не разрешать перенос между endpoint/actor. Ключ не право доступа.

Регистрация одной Work с файлами: одна Work с registered anchor, каждый файл отдельный устойчивый intent, успешные регистрации не откатывать ради неуспешного файла. Если запрошено completed, финализировать только после подтверждения требуемых документов/результата. Ошибка — честная open Work с информацией о неполной регистрации и безопасным повтором, без новой предметной стадии. Для ответа с приложениями: сначала зарегистрировать оригиналы в Work, затем один RequestEntry с точными связями; достаточный ответ и статус меняются одновременно; при сбое обязательного файла не закрывать запрос, повторить недостающую публикацию. Фактический текстовый ответ можно зафиксировать отдельно, если он достаточен сам по себе. Не требовать лишних пользовательских экранов.

## 10. Индексы и read-модели

Обязательны PK, FK, unique, CHECK и индексы идентификаторов/SHA/пути. Небольшой стартовый набор целевых индексов (не повторять уже созданные FK/unique):
- Work(status,due_on), Work(assignee,status), Work(-created_at,-id);
- Request(status,due_on); RequestEntry(request,recorded_at,id);
- Reminder(remind_at) partial WHERE resolved_at IS NULL;
- WorkEvent(work,recorded_at,id); DocumentEvent(document,recorded_at,id);
- Document(-registered_at,-id), WorkIdentifier(normalized), DocumentIdentifier(normalized);
- ArchiveOperation(state,created_at) для восстановления.
Число индексов не цель. Измерить фактические планы C05–C08; не добавлять FTS/pg_trgm/GIN, расширения и дополнительные составные индексы без доказанной нужды. Нативные QuerySet, Exists/Distinct, prefetch/select_related, устойчивый tie-breaker. Прямые совпадения идентификаторов отделять от связанных; не создавать универсальный поисковый индекс. Счётчики из открытых состояний/дат, не Notification. Учитывать ошибки регистрации отдельно; управленческие показатели должны определять зерно (работа/запрос/обязательство, не KPI сотрудника).

## 11. Матрица инвариантов C01 → физическое обеспечение

| ID | Обеспечение |
|---|---|
| I01–I04 | FK, CHECK, стабильные PK, atomic projection/event; автоназвания вне БД |
| I05 | lock Work, проверка waiting, конкретный результат + WorkEventDocument, commit состояния и истории |
| I06–I07 | Request FK, conditional unique sent + atomic create; response-kind CHECK и команда достаточности |
| I08–I09 | lock Work и проверка request.work, общий вычислитель локальной даты/момента |
| I10–I11 | intent, проверка публикации, Document+WorkDocument в commit, unique тройки, защита последней связи |
| I12 | RequestEntryDocument PROTECT, наличие связи с request.work под lock |
| I13–I14 | path unique, сериализация резервирования, no-overwrite/verify, уникальный intent/anchor |
| I15–I16 | события в той же транзакции, снимки старого/нового, проверка активных справочников/пользователя |
| I17–I18 | защищённые исторические FK, нет штатного delete, серверные права и revision/expected values |
| I19 | выборки Exists/DISTINCT и проверка прямых/связанных совпадений |
| I20 | durable intent, staging, reconcile, ACL и coordinated backup/restore |

DB не гарантирует сервисные межтабличные инварианты при произвольном SQL. Не предоставлять обычным сотрудникам доступ к записи SQL/админскому CRUD; тестировать все разрешённые команды и конкурентные пары, не делать вид, что CHECK покрывает подзапросы. Для C03 runtime/migrator separation и минимальные роли; не переносить старый тестовый комбайн.

## 12. Порядок материализации схемы и критерий приёмки

C03: чистый Django проект, accounts initial migration до AUTH_USER_MODEL consumers, directories initial + стабильные seeds, portal оболочка. Не создавать все модели заранее: этот контракт — карта конечного зерна; Work/WorkEvent и нужные M:N появляются в C05, Document/WorkDocument/исторические document links/ArchiveOperation — C06, Request/RequestEntry/Reminder и scoped FK событий — C07. Миграции новых приложений должны образовать ациклический граф: work base не зависит от documents; links создаются отдельной миграцией после Document; ArchiveOperation с FK Work зависит от work base, не от document links; request/reminder FK WorkEvent добавляются после соответствующих моделей. Документальный результат допускается только после C06, до него completion текстом; новые типы событий добавляются вместе с реальным сценарием. Не регистрировать заглушки/пустые модули.

Проверить на одноразовой PostgreSQL: fresh migrate, makemigrations --check, system checks, constraint failure для недопустимого периода/enum/closure, реальные FK/unique, явная транзакция и конкурентное завершение/запрос, повтор POST, сохранение исторических связей, сбой публикации и восстановление. Проверки добавляются на соответствующих срезах, не создавать отдельную систему тестирования до кода. C03 не означает готовность приложения, C06 не закрывает IT-SMB без реальной проверки. Не удалять действующие DEV файлы, не использовать существующую БД без отдельного разрешения.

Инженерные решения C02, требующие проверки при реализации: max_length, базовые индексы, custom User, состав событий и проекций, технические состояния ArchiveOperation и per-intent serialization, размещение по долгосрочным направлениям, ограничение и формат пути. Отдельный контракт ошибочно опубликованного файла (ограничение доступа и исправление) открыт до допуска реальных данных; IT-SMB/D08 OPEN. Согласованы no-delete, пустая организация, дата срока, исторические дополнения, частичный успех и зерно C01. Новые решения не выдавать за измеренные результаты; на момент подготовки C02 физическая схема ещё не была создана.

Прежняя контрольная отметка относилась к завершению C03 (CI №673) и началу C04. Фактическая схема ветки включает C00–C07.2 и адресные исправления [C06 Gate](clean-foundation.md#c06-gate--заключительная-приёмка). Реализация запросов и напоминаний сверена при [C07 Gate](clean-foundation.md#c07-gate--интеграционная-приёмка). Общая проекция рабочего центра относится к C08.


## 13. Инвентаризация фактических моделей C06 Gate

Модели перечислены по журналу миграций и объявлениям [Work](../work/models.py) и [Documents](../documents/models.py). Для межтабличных гарантий границей служат предметные команды и их транзакции. FK и SQL-права обеспечивают ту часть гарантий, которую можно проверить независимо от приложения.

| Модель | Зерно, источник истины и обязательные связи | Ограничения, необходимость и жизненный цикл |
|---|---|---|
| Work | Одна операционная работа. Источник текущего состояния, срока, приоритета, контекста и ответственности. Обязательны направление, операция и автор. Ответственный и период допускают пустое значение. | CHECK периода, состояния, полей закрытия, приоритета и revision. Создание → открыта → завершена/отменена → возможное возобновление. Текущий результат читается из последнего завершения. SQL закрывает изменение автора и времени регистрации. |
| WorkIdentifier | Один идентификатор одной Work. FK Work, исходное и нормализованное значения. | Уникальность пары Work/value, непустые значения. Нормализация обеспечивает точный поиск. Текущие строки изменяются при коррекции, существенный контекст остаётся в WorkEvent. |
| WorkEvent | Один факт в хронологии Work. Обязательны Work и автор. Отдельны календарная дата выполнения и системное время. | Одно registered-событие на Work, уникальный непустой UUID команды, CHECK видов/дат/текста. Добавляется вместе с изменением проекции. Содержит исторические снимки и отпечатки, SQL допускает только вставку и чтение. |
| Document | Один зарегистрированный архивный оригинал. Источник архивных реквизитов и фактического пути. Обязательны направление, вид и автор регистрации. | Уникальный путь без учёта регистра, CHECK размера, SHA-256, имени, периода и revision. SHA-256 может повторяться. Создаётся с первой WorkDocument и историей в одной транзакции. Реквизиты и размещение меняются отдельной командой, байты и факты регистрации сохраняются. |
| DocumentIdentifier | Один идентификатор одного Document. FK Document, исходное и нормализованное значения. | Уникальность пары Document/value, непустые значения. Текущая поисковая проекция, корректируется вместе с DocumentEvent. |
| DocumentEvent | Одна существенная архивная коррекция или смена пути. Обязательны Document, автор, причина и UUID команды. | CHECK вида и текста, уникальный ключ. Источник прежних и новых значений. Добавляется с изменением Document, SQL закрывает изменение и удаление. |
| WorkDocument | Одна действующая связь Work и Document в заданной роли. Обязательны оба FK. | Уникальная тройка Work/Document/role, CHECK роли. Создаётся при публикации или повторном использовании. Коррекция меняет текущую связь и охраняет её минимум под блокировками Work и Document. |
| WorkEventDocument | Один оригинал в одном историческом событии. Обязательны WorkEvent и Document. | Уникальная пара, FK PROTECT. Источник состава каждого завершения. Связь живёт вместе с историческим событием, SQL закрывает изменение и удаление. |
| ArchiveOperation | Одно техническое намерение publish/move, ключ UUID, автор и пути. Для publish обязателен Work, для move — Document и исходный путь. | CHECK вида/состояния/полей, уникальный активный целевой путь, один publish и одно активное move на оригинал. Pending → committed → done, для безопасно снятого намерения — aborted. Завершённый ключ сохраняется для повторов. |
| ArchiveBatch | Одна группа файлов на Work. Обязательны Work, автор и манифест. | Уникальность активной группы на Work. Снимок входа, выбор строк, частичный успех и решение о завершении переживают потерю запроса. Подтверждённое состояние оригинала читается по ArchiveOperation/AttachmentReceipt. Группа освобождается после обработки или операторского отказа. |
| AttachmentReceipt | Один подтверждённый ключ повторного использования. Обязательны Work, Document, автор и роль. | Уникальный UUID и CHECK роли. Сохраняет повтор даже для уже существующей связи, когда нового WorkEvent нет. Источник идентичности команды, действующая связь читается из WorkDocument. |
| DocumentCorrectionReceipt | Один ключ коррекции без изменения Document. Обязательны Document, автор и отпечаток. | Уникальный UUID. Позволяет безопасно повторить пустую коррекцию после следующего изменения карточки. Срок автоматической очистки не установлен. |

Accounts хранит по одной записи Django Auth на сотрудника без предметных полей. Directories хранит по одной строке на код в каждом из пяти справочников. Уникальность кода и CHECK допустимых значений обеспечены БД, штатное выбытие выполняется деактивацией. ContextFields — абстрактная общая модель, её собственной таблицы нет. Таблицы контекста Work/Document — штатные связи Django M:N. Portal не владеет предметными таблицами.

Архив и Work имеют по одному источнику текущего состояния. Исторический снимок фиксирует то, что пользователь видел в момент события. Манифест хранит вход и принятое решение, которое может понадобиться после прерывания операции. Эти поля не подменяют текущие карточки или реляционные связи.


## 14. Инвентаризация C07 и источники чтения

Фактическая схема проверена на `a882661e1b45cd08b29688f28164bba175ab312f`, PostgreSQL 19, [CI №687](https://github.com/lazuale/veqta-platform/actions/runs/49919193799). Новые предметные модели находятся в [work/models.py](../work/models.py).

| Сущность | Зерно, источник истины и связи | Ограничения и жизненный цикл |
|---|---|---|
| Request | Одно обязательство получить ответ по предмету от адресата. FK Work, регистрационный FK User и FK закрывающего при закрытии. Текущий срок, исходный срок и состояние запроса хранятся здесь. Контекст и ответственность читаются из Work. | Обязательные предмет, адресат и оба срока. CHECK допустимых состояний и полей закрытия. Первичный контакт создаётся в том же commit. Waiting → fulfilled или cancelled. Исключительное возобновление fulfilled при открытой Work сохраняет прошлые факты. |
| RequestEntry | Один фактически состоявшийся контакт. FK Request и FK автора. Фактическая дата, момент ввода, тип и текст хранятся здесь. | Один sent на Request, CHECK типа контакта и ответа, уникальный UUID команды. Добавление без UPDATE/DELETE под Runtime. Смысл повтора проверяется неизменяемым отпечатком и принадлежностью. |
| RequestEntryDocument | Один зарегистрированный архивный оригинал в одном контакте. Оба FK обязательны, связь относится к факту использования. | Уникальная пара entry/document, FK PROTECT. Команда проверяет действующую связь Document с Work. Коррекция рабочего назначения сохраняет историческую связь и защищает последнее действующее использование. |
| Reminder | Одно дополнительное контрольное действие. FK Work и автора, необязательный FK Request той же Work. Здесь хранятся контрольный момент, уточнение и обработка. | CHECK согласует время обработки, актёра и результат done/cancelled. Активность выводится из пустого resolved_at. После обработки запись видна в истории Work. Возобновление родителя сохраняет состояние. |

WorkEvent сохраняет существенные изменения состояния и контрольного действия. `work_event_scope_ck` разрешает ровно один подходящий FK для событий запроса или напоминания. Прочие события имеют обе ссылки пустыми. Межтабличное совпадение Work обеспечивают предметные команды. Контакты читаются из RequestEntry.

| Вид чтения C08 | Существующие опоры |
|---|---|
| Рабочий центр | Work.assignee и Work.status, `work_assignee_status_idx`, `work_status_due_idx`; Request.work, `work_request_status_due_idx`; Reminder.work и `work_reminder_active_at_idx` для `resolved_at IS NULL`. Отсутствие срока и ответственного читается из nullable полей Work. Контрольная дата и момент выводятся независимо. |
| Исторический поиск | Work, Document, Request и RequestEntry содержат предмет и факты. WorkIdentifier и DocumentIdentifier дают нормализованные идентификаторы. WorkDocument, WorkEventDocument и RequestEntryDocument связывают основания, результаты и ответы. Индексы истории начинаются с FK родителя и времени; FK ведут к Work. |
| Управленческий контроль | Текущие состояния и приоритет читаются из Work, сроки из Work/Request, необходимость обработки из Reminder, движение за период из WorkEvent. Фактический день и момент регистрации контакта раздельны. |

Схема позволяет начать разработку представлений без нового источника состояния. Стоимость совместных фильтров, сортировок и исторического поиска подлежит измерению на фактических запросах C08. Метки «поздний», записанные до C07-R1, сохраняют исходное значение и сами по себе не подтверждают хронологию относительно закрытия.

## 15. Фактические источники чтения C08

C08.1–C08.3 реализованы без новых предметных таблиц, миграций, поисковых индексов, постоянных снимков, фоновой синхронизации или расширения Runtime ACL. Portal читает перечисленные в §14 источники. Workspace и Control используют единые `open_obligations()` и `time_groups()`: открытая Work, waiting Request, неразрешённый Reminder; календарные сроки и точный момент не смешиваются. Search читает текущие реквизиты, нормализованные идентификаторы, зарегистрированные контакты и разрешённые поля исторических событий; Document сохраняет самостоятельный архивный контекст. Control агрегирует текущее состояние отдельно от движения WorkEvent по `recorded_at`, один SQL-снимок для текущих итогов и двух распределений. Движение не является исторической атрибуцией текущего контекста. Чтение подтверждено Runtime READ ONLY в [CI №691](https://github.com/lazuale/veqta-platform/actions/runs/49991909021). Подробные показатели, ограничения и статус — [C08 Gate](clean-foundation.md#c08-gate--функциональная-полнота-и-интеграционная-приёмка). Физическая модель Gate не менялась.

## 16. Контракт R1 (C09.2)

Новый ArchiveBatch хранит в JSON строки operation_key текущей попытки и reuse_document_id при принятии решения повторного использования. Уточнение схемы JSON, не физическая миграция. Fingerprint публикации новой строки включает UUID группы; старые отпечатки не меняются. Технический результат проверяется по существующим ArchiveOperation/AttachmentReceipt и неизменяемому Document, конфликт отделён от pending. WorkEvent регистрации и ArchiveBatch для автоматической даты хранят default_completed_on; отпечаток новой команды различает явную и автоматическую дату. Событие редактирования фиксирует исходные значения обязательств для повтора закрытой формы. Runtime ACL не расширен.

## 17. Контракт чтения R2 (C09.2)

Карточка Work ограничивает текущие WorkDocument 30 связями; выбор оригиналов — 25 уникальными Document и явно выбранным составом. Полное множество допустимых оригиналов остаётся SQL-предикатом existing result_originals()/request_services.originals(), без дополнительной модели и без изменения grain. Пагинация не определяет разрешения команды. При повторе исходный неизменяемый WorkEventDocument/RequestEntryDocument разрешается через anchor автора/работы/вида контакта и соответствующего запроса; сервис сверяет fingerprint до новой мутации. Выбор кандидатов не сохраняется в предметной БД. Миграций и изменений Runtime ACL нет.

### Историческая выдача (C09.2-R3)

WorkEvent/DocumentEvent/RequestEntry остаются неизменяемыми зарегистрированными фактами. Search выводит вид факта отдельно от текущего контекста родителя, фактическую дату и момент фиксации без подмены. RequestEntry.response_kind отображается как зарегистрированная достаточность ответа независимо от Request.status. Короткие исторические фрагменты допускаются исключительно из уже сохранённых предметных значений (контекст регистрации, прежнее/новое значение, снимок оригинала документальной связи). Отсутствующие значения не реконструируются. Контекстные фильтры по-прежнему применяются к актуальным родительским реквизитам. Физическая модель не меняется.
