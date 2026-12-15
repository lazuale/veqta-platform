-- Проверяем ACL и критические физические гарантии на одном снимке каталогов.
WITH target AS (
    SELECT (SELECT oid FROM pg_roles WHERE rolname = %(runtime)s) AS runtime,
           current_user::regrole::oid AS migrator,
           (SELECT oid FROM pg_namespace WHERE nspname = 'public') AS public_schema
), relations AS (
    SELECT c.oid, c.relname::text AS name, c.relowner AS owner, c.relacl AS acl,
           CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END::"char" AS kind,
           CASE
               WHEN c.relname IN ('django_migrations', 'django_migrations_id_seq') THEN ARRAY[]::text[]
               WHEN c.relkind = 'S' THEN ARRAY['USAGE']
               WHEN c.relname::text = ANY(%(append_tables)s::text[]) THEN ARRAY['INSERT', 'SELECT']
               WHEN c.relname::text = ANY(%(delete_restricted_tables)s::text[]) THEN ARRAY['INSERT', 'SELECT', 'UPDATE']
               ELSE ARRAY['DELETE', 'INSERT', 'SELECT', 'UPDATE']
           END AS allowed
    FROM pg_class AS c, target
    WHERE c.relnamespace = public_schema AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
), defaults AS (
    SELECT expected.*, d.defaclacl AS acl
    FROM target
    CROSS JOIN LATERAL (VALUES
        (public_schema, 'r'::"char", 'r'::"char", ARRAY['DELETE', 'INSERT', 'SELECT', 'UPDATE']),
        (public_schema, 'S'::"char", 's'::"char", ARRAY['USAGE']),
        (0::oid, 'f'::"char", 'f'::"char", ARRAY[]::text[])
    ) AS expected(namespace, catalog_kind, kind, allowed)
    LEFT JOIN pg_default_acl AS d ON d.defaclrole = migrator
        AND d.defaclnamespace = expected.namespace AND d.defaclobjtype = expected.catalog_kind
), objects AS (
    SELECT 'база ' || datname AS name, oid, datdba AS owner, datacl AS acl,
           'd'::"char" AS kind, ARRAY['CONNECT'] AS allowed
    FROM pg_database WHERE datname = current_database()
    UNION ALL
    SELECT 'схема public', oid, nspowner, nspacl, 'n'::"char", ARRAY['USAGE']
    FROM pg_namespace WHERE nspname = 'public'
    UNION ALL
    SELECT 'public.' || name, oid, owner, acl, kind, allowed FROM relations
    UNION ALL
    SELECT 'public.' || p.oid::regprocedure::text, p.oid, proowner, proacl, 'f'::"char", ARRAY[]::text[]
    FROM pg_proc AS p, target WHERE pronamespace = public_schema
), acl AS (
    SELECT name, owner, allowed, coalesce(acl, acldefault(kind, owner)) AS entries FROM objects
    UNION ALL
    SELECT 'права по умолчанию (' || catalog_kind::text || ')', migrator, allowed,
           coalesce(acl, CASE WHEN namespace = 0 THEN acldefault(kind, migrator) END)
    FROM defaults, target
), required_objects AS (
    SELECT unnest(ARRAY['django_migrations'] || %(append_tables)s::text[]) AS name, 'r'::"char" AS kind
    UNION ALL SELECT 'django_migrations_id_seq', 'S'::"char"
), columns AS (
    SELECT r.*, attname, attnum, attacl FROM relations AS r
    JOIN pg_attribute ON attrelid = r.oid AND NOT attisdropped
    WHERE r.kind = 'r'
-- Только гарантии ядра: ожидание, результат, история, повторы и резервы оригиналов.
-- Формы выражений и определений берём из PostgreSQL 19 после штатных миграций.
), required_checks(table_name, constraint_name, expressions) AS (
    VALUES
        ('tasks_task', 'tasks_task_assignee_by_status',
            ARRAY[$check$(((status)::text = ANY ((ARRAY['new'::character varying, 'cancelled'::character varying])::text[]))
            OR ((assignee_id IS NOT NULL)
            AND ((status)::text = ANY ((ARRAY['in_progress'::character varying, 'waiting'::character varying, 'completed'::character varying])::text[]))))$check$,
            -- При pg_restore PostgreSQL переносит приведение text[] на отдельные элементы.
            $check$(((status)::text = ANY (ARRAY[('new'::character varying)::text, ('cancelled'::character varying)::text]))
            OR ((assignee_id IS NOT NULL)
            AND ((status)::text = ANY (ARRAY[('in_progress'::character varying)::text, ('waiting'::character varying)::text, ('completed'::character varying)::text]))))$check$]),
        ('tasks_task', 'tasks_task_wait_valid',
            ARRAY[$check$((((status)::text = 'waiting'::text)
            AND (wait_reason ~ '\S'::text)
            AND (wait_until IS NOT NULL))
            OR ((NOT ((status)::text = 'waiting'::text))
            AND (wait_reason = ''::text)
            AND (wait_until IS NULL)))$check$]),
        ('tasks_taskevent', 'tasks_event_text_present',
            ARRAY[$check$(((kind)::text = 'registered'::text)
            OR ((kind)::text = 'taken'::text)
            OR ((kind)::text = 'resumed'::text)
            OR ((kind)::text = 'edited'::text)
            OR ((kind)::text = 'document_attached'::text)
            OR (text ~ '\S'::text)
            OR CASE
            WHEN (((details #>> '{result_documents,0,document_id}'::text[]) ~ '^[1-9][0-9]*$'::text)
            AND ((details #>> '{result_documents,0,sha256}'::text[]) ~ '^[0-9a-f]{64}$'::text)
            AND ((details #>> '{result_documents,0,title}'::text[]) ~ '\S'::text)
            AND ((kind)::text = 'completed'::text))
            THEN true
            ELSE false END)$check$]),
        ('tasks_notification', 'tasks_notification_kind_ck',
            ARRAY[$check$((((kind)::text = 'event'::text) AND (NOT management_only))
            OR (((kind)::text = 'due_soon'::text) AND (NOT management_only))
            OR (((kind)::text = 'commission_completed'::text) AND management_only)
            OR ((kind)::text = 'overdue'::text) OR ((kind)::text = 'wait_due'::text))$check$]),
        ('documents_document', 'documents_doc_bytes_ck',
            ARRAY[$check$(((sha256)::text ~ '^[0-9a-f]{64}$'::text)
            AND (size_bytes >= 0))$check$]),
        ('documents_documentregistration', 'documents_registration_abandon_ck',
            ARRAY[$check$((((abandon_reason)::text = ''::text)
            AND (abandoned_at IS NULL))
            OR (((abandon_reason)::text ~ '\S'::text)
            AND (abandoned_at IS NOT NULL)
            AND (document_id IS NULL)))$check$]),
        ('documents_documentmovement', 'documents_reclass_state_ck',
            ARRAY[$check$((((NOT completed)
            OR applied
            OR ((kind)::text = 'replaced'::text))
            AND (abandon_reason = ''::text)
            AND (abandoned_at IS NULL))
            OR ((abandon_reason ~ '\S'::text)
            AND (abandoned_at IS NOT NULL)
            AND (NOT applied)
            AND completed
            AND (NOT ((kind)::text = 'replaced'::text))))$check$]),
        ('documents_documentmovement', 'documents_movement_replacement_ck',
            ARRAY[$check$((((kind)::text = 'replaced'::text)
            AND (replacement_registration_id IS NOT NULL))
            OR ((NOT ((kind)::text = 'replaced'::text))
            AND (replacement_registration_id IS NULL)))$check$])
), required_indexes(table_name, index_name, definition) AS (
    VALUES
        ('documents_document', 'documents_doc_path_ci_uq',
            $index$USING btree (lower((relative_path)::text))$index$),
        ('documents_document', 'documents_document_replaced_by_id_key',
            $index$USING btree (replaced_by_id)$index$),
        ('documents_documentmovement', 'documents_documentmovement_replacement_registration_id_key',
            $index$USING btree (replacement_registration_id)$index$),
        ('documents_documentregistration', 'documents_documentregistration_document_id_key',
            $index$USING btree (document_id)$index$),
        ('documents_documentevent', 'documents_event_registration_uq',
            $index$USING btree (document_id) WHERE ((kind)::text = 'registered'::text)$index$),
        ('documents_documentregistration', 'documents_pending_path_ci_uq',
            $index$USING btree (lower((relative_path)::text)) WHERE ((abandoned_at IS NULL) AND (document_id IS NULL))$index$),
        ('documents_documentmovement', 'documents_reclass_document_uq',
            $index$USING btree (document_id) WHERE (NOT completed)$index$),
        ('documents_documentmovement', 'documents_reclass_target_uq',
            $index$USING btree (lower((target_path)::text)) WHERE (NOT completed)$index$),
        ('tasks_notification', 'tasks_notification_semantic_uq',
            $index$USING btree (recipient_id, event_id, kind)$index$),
        ('tasks_taskdocument', 'tasks_document_role_uq',
            $index$USING btree (task_id, document_id, role)$index$),
        ('tasks_taskevent', 'tasks_event_command_unique',
            $index$USING btree (task_id, actor_id, command_key)$index$),
        ('tasks_taskevent', 'tasks_event_registration_unique',
            $index$USING btree (task_id) WHERE ((kind)::text = 'registered'::text)$index$),
        ('tasks_task', 'tasks_task_registration_unique',
            $index$USING btree (created_by_id, registration_key)$index$),
        ('tasks_taskdocumentregistration', 'tasks_taskdocumentregistration_pkey',
            $index$USING btree (registration_id)$index$)
), required_fks(table_name, column_name, target_table) AS (
    VALUES
        ('tasks_notification', 'recipient_id', 'accounts_user'),
        ('tasks_notification', 'event_id', 'tasks_taskevent'),
        ('tasks_task', 'created_by_id', 'accounts_user'),
        ('tasks_task', 'assignee_id', 'accounts_user'),
        ('tasks_taskevent', 'task_id', 'tasks_task'),
        ('tasks_taskevent', 'actor_id', 'accounts_user'),
        ('tasks_taskdocument', 'task_id', 'tasks_task'),
        ('tasks_taskdocument', 'document_id', 'documents_document'),
        ('tasks_taskdocumentregistration', 'task_id', 'tasks_task'),
        ('tasks_taskdocumentregistration', 'registration_id', 'documents_documentregistration'),
        ('documents_document', 'registered_by_id', 'accounts_user'),
        ('documents_document', 'replaced_by_id', 'documents_document'),
        ('documents_documentevent', 'document_id', 'documents_document'),
        ('documents_documentevent', 'actor_id', 'accounts_user'),
        ('documents_documentregistration', 'document_id', 'documents_document'),
        ('documents_documentmovement', 'document_id', 'documents_document'),
        ('documents_documentmovement', 'replacement_registration_id', 'documents_documentregistration')
-- SHA-256 тела действующей функции после нормализации пробельных символов.
), required_guards(table_name, trigger_name, function_name, body_sha256) AS (
    VALUES
        ('directories_organization', 'directories_organization_identity_bu',
         'directories_guard_organization_identity', '481de3c0075d8fcdaad4fe1852ba8d141f3a482e65df97b3263ae456e5bc315f'),
        ('documents_document', 'documents_original_bu',
         'documents_guard_original', '6e4cf00e9498545c84dd033b818d3337dc36680614caeedbf97d1b6cda3d447e')
)
SELECT 'версия PostgreSQL отличается от 19 или сеанс вне режима origin' AS problem
WHERE current_setting('server_version_num')::int / 10000 <> 19
    OR current_setting('session_replication_role') <> 'origin'
UNION ALL
SELECT 'роль отсутствует или имеет неверные атрибуты: ' || expected.name
FROM (VALUES (%(runtime)s), (current_user::text)) AS expected(name)
LEFT JOIN pg_roles AS r ON r.rolname = expected.name
WHERE r.oid IS NULL OR NOT rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
    OR rolcreaterole OR rolreplication OR rolbypassrls
UNION ALL
SELECT 'недопустимое членство: ' || member::regrole::text || ' → ' || roleid::regrole::text
FROM pg_auth_members, target
WHERE member IN (runtime, migrator) OR roleid IN (runtime, migrator)
UNION ALL
SELECT 'недопустимые права на session_replication_role'
FROM target
WHERE has_parameter_privilege(runtime, 'session_replication_role', 'SET, ALTER SYSTEM')
    OR has_parameter_privilege(migrator, 'session_replication_role', 'SET, ALTER SYSTEM')
UNION ALL
SELECT 'недопустимая настройка session_replication_role для контура'
FROM pg_db_role_setting, target
WHERE setrole IN (0, runtime, migrator)
    AND setdatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
    AND EXISTS (
        SELECT FROM unnest(setconfig) AS setting
        WHERE split_part(setting, '=', 1) = 'session_replication_role'
            AND setting <> 'session_replication_role=origin'
    )
UNION ALL
SELECT 'межконтурный доступ: ' || rolname || ' → ' || datname
FROM pg_database, pg_roles, target
WHERE ((datname = %(other_database)s AND pg_roles.oid IN (runtime, migrator))
    OR (datname = current_database() AND rolname IN (%(other_runtime)s, %(other_runtime)s || '_migrator')))
    AND has_database_privilege(pg_roles.oid, pg_database.oid, 'CONNECT, CREATE, TEMPORARY')
UNION ALL
SELECT 'лишняя схема: ' || nspname
FROM pg_namespace
WHERE left(nspname, 3) <> 'pg_'
    AND nspname NOT IN ('public', 'information_schema')
UNION ALL
SELECT 'нет обязательного объекта public.' || name
FROM required_objects, target
WHERE NOT EXISTS (
    SELECT FROM pg_class WHERE relnamespace = public_schema AND relname = name AND relkind = kind
)
UNION ALL
SELECT 'неверный владелец: ' || name FROM objects, target WHERE owner <> migrator
UNION ALL
SELECT 'неверный владелец: public.' || relname
FROM pg_class, target WHERE relnamespace = public_schema AND relowner <> migrator
    AND relkind NOT IN ('r', 'p', 'v', 'm', 'f', 'S')
UNION ALL
SELECT 'неверный владелец типа: public.' || typname
FROM pg_type, target WHERE typnamespace = public_schema AND typowner <> migrator
UNION ALL
SELECT 'неверные ACL: ' || name
FROM acl, target
WHERE ARRAY(
    SELECT privilege_type FROM aclexplode(entries) WHERE grantee = runtime ORDER BY privilege_type
) <> allowed OR EXISTS (
    SELECT FROM aclexplode(entries)
    WHERE grantor <> owner OR (grantee <> owner AND (grantee <> runtime OR is_grantable))
)
UNION ALL
SELECT 'лишние права по умолчанию: ' || defaclrole::regrole::text || ' (' || defaclobjtype::text || ')'
FROM pg_default_acl, target
WHERE defaclrole <> migrator OR NOT EXISTS (
    SELECT FROM defaults WHERE defaclnamespace = namespace AND defaclobjtype = catalog_kind
)
UNION ALL
SELECT 'неполные права владельца: ' || name
FROM objects
WHERE EXISTS (
    SELECT privilege_type FROM aclexplode(acldefault(kind, owner)) WHERE grantee = owner
    EXCEPT
    SELECT privilege_type FROM aclexplode(coalesce(acl, acldefault(kind, owner))) WHERE grantee = owner
)
UNION ALL
SELECT 'неверные эффективные права: ' || name
FROM objects, target
WHERE EXISTS (
    SELECT FROM aclexplode(acldefault(kind, owner)) AS privilege
    WHERE grantee = owner AND (CASE kind
        WHEN 'd' THEN has_database_privilege(runtime, oid, privilege_type)
        WHEN 'n' THEN has_schema_privilege(runtime, oid, privilege_type)
        WHEN 'r' THEN has_table_privilege(runtime, oid, privilege_type)
        WHEN 's' THEN has_sequence_privilege(runtime, oid, privilege_type)
        WHEN 'f' THEN has_function_privilege(runtime, oid, privilege_type)
    END) IS DISTINCT FROM (privilege_type = ANY(allowed))
)
UNION ALL
SELECT 'неверные права столбца: public.' || name || '.' || attname
FROM columns, target
WHERE EXISTS (
    SELECT FROM aclexplode(attacl)
    WHERE grantee <> owner AND (
        grantee <> runtime OR is_grantable OR
        CASE WHEN name = 'tasks_notification' THEN
            grantor <> owner OR privilege_type <> 'UPDATE' OR attname NOT IN ('read_at', 'management_only')
        ELSE name = 'django_migrations' OR name = ANY(%(append_tables)s::text[])
            OR NOT (privilege_type = ANY(allowed)) END
    )
) OR EXISTS (
    SELECT FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS privilege(name)
    WHERE (attnum > 0 OR privilege.name = 'SELECT')
        AND has_column_privilege(runtime, columns.oid, attnum, privilege.name)
        IS DISTINCT FROM (privilege.name = ANY(allowed) OR
            (columns.name = 'tasks_notification' AND attname IN ('read_at', 'management_only')
             AND privilege.name = 'UPDATE'))
)
UNION ALL
SELECT 'отключён триггер ограничения: public.' || relname || '.' || tgname
FROM pg_trigger JOIN pg_class ON pg_class.oid = tgrelid, target
WHERE relnamespace = public_schema AND tgisinternal AND tgenabled NOT IN ('O', 'A')
UNION ALL
SELECT 'не действует ограничение: ' || conrelid::regclass::text || '.' || conname
FROM pg_constraint, target
WHERE connamespace = public_schema AND (NOT convalidated OR NOT conenforced)
UNION ALL
SELECT CASE WHEN c.oid IS NULL THEN 'нет CHECK: ' ELSE 'изменён CHECK: ' END
       || 'public.' || expected.table_name || '.' || expected.constraint_name
FROM required_checks AS expected
LEFT JOIN pg_constraint AS c ON c.conrelid = to_regclass('public.' || expected.table_name)
    AND c.conname = expected.constraint_name AND c.contype = 'c'
WHERE NOT EXISTS (
    SELECT FROM unnest(expected.expressions) AS accepted(expression)
    WHERE btrim(regexp_replace(pg_get_expr(c.conbin, c.conrelid), '[[:space:]]+', ' ', 'g'))
          = btrim(regexp_replace(accepted.expression, '[[:space:]]+', ' ', 'g'))
)
UNION ALL
SELECT CASE WHEN i.indexrelid IS NULL THEN 'нет уникального индекса: ' ELSE 'изменён уникальный индекс: ' END
       || 'public.' || expected.index_name
FROM required_indexes AS expected
LEFT JOIN pg_index AS i ON i.indrelid = to_regclass('public.' || expected.table_name)
    AND i.indexrelid = to_regclass('public.' || expected.index_name)
WHERE i.indexrelid IS NULL OR NOT (i.indisvalid AND i.indisready AND i.indislive AND i.indimmediate)
    OR pg_get_indexdef(i.indexrelid) IS DISTINCT FROM format(
        'CREATE UNIQUE INDEX %%I ON public.%%I %%s', expected.index_name, expected.table_name, expected.definition
    )
UNION ALL
SELECT CASE WHEN i.indexrelid IS NULL THEN 'нет индекса: ' ELSE 'изменён индекс: ' END
       || 'public.tasks_event_anchor_idx'
FROM (SELECT to_regclass('public.tasks_taskevent') AS table_oid,
             to_regclass('public.tasks_event_anchor_idx') AS index_oid) AS expected
LEFT JOIN pg_index AS i ON i.indrelid = expected.table_oid AND i.indexrelid = expected.index_oid
WHERE i.indexrelid IS NULL OR NOT (i.indisvalid AND i.indisready AND i.indislive AND NOT i.indisunique)
    -- PostgreSQL 19 deparses the same literal predicate differently after restore.
    -- Accept exactly the two observed definitions, no other predicate or keys.
    OR (
        pg_get_indexdef(i.indexrelid) IS DISTINCT FROM $index$CREATE INDEX tasks_event_anchor_idx ON public.tasks_taskevent USING btree (task_id, id) WHERE ((kind)::text = ANY ((ARRAY['registered'::character varying, 'edited'::character varying, 'reopened'::character varying, 'waiting'::character varying, 'resumed'::character varying, 'completed'::character varying, 'cancelled'::character varying, 'assigned'::character varying])::text[]))$index$
        AND pg_get_indexdef(i.indexrelid) IS DISTINCT FROM $index$CREATE INDEX tasks_event_anchor_idx ON public.tasks_taskevent USING btree (task_id, id) WHERE ((kind)::text = ANY (ARRAY[('registered'::character varying)::text, ('edited'::character varying)::text, ('reopened'::character varying)::text, ('waiting'::character varying)::text, ('resumed'::character varying)::text, ('completed'::character varying)::text, ('cancelled'::character varying)::text, ('assigned'::character varying)::text]))$index$
    )
UNION ALL
SELECT CASE WHEN i.indexrelid IS NULL THEN 'нет индекса: ' ELSE 'изменён индекс: ' END
       || 'public.tasks_notice_order_idx'
FROM (SELECT to_regclass('public.tasks_notification') AS table_oid,
             to_regclass('public.tasks_notice_order_idx') AS index_oid) AS expected
LEFT JOIN pg_index AS i ON i.indrelid = expected.table_oid AND i.indexrelid = expected.index_oid
WHERE i.indexrelid IS NULL OR NOT (i.indisvalid AND i.indisready AND i.indislive AND NOT i.indisunique)
    OR pg_get_indexdef(i.indexrelid) IS DISTINCT FROM
        $index$CREATE INDEX tasks_notice_order_idx ON public.tasks_notification USING btree (recipient_id, created_at DESC, id DESC)$index$
UNION ALL
SELECT CASE WHEN i.indexrelid IS NULL THEN 'нет индекса: ' ELSE 'изменён индекс: ' END
       || 'public.' || expected.index_name
FROM (VALUES
    ('documents_live_order_idx',
     $index$CREATE INDEX documents_live_order_idx ON public.documents_document USING btree (registered_at DESC, id DESC) WHERE (NOT is_deleted)$index$),
    ('documents_live_path_idx',
     $index$CREATE INDEX documents_live_path_idx ON public.documents_document USING btree (relative_path varchar_pattern_ops) WHERE (NOT is_deleted)$index$)
) AS expected(index_name, definition)
LEFT JOIN pg_index AS i ON i.indrelid = to_regclass('public.documents_document')
    AND i.indexrelid = to_regclass('public.' || expected.index_name)
WHERE i.indexrelid IS NULL OR NOT (i.indisvalid AND i.indisready AND i.indislive AND NOT i.indisunique)
    OR pg_get_indexdef(i.indexrelid) IS DISTINCT FROM expected.definition
UNION ALL
SELECT 'нет или изменён FK: public.' || expected.table_name || '.' || expected.column_name
FROM required_fks AS expected
WHERE NOT EXISTS (
    SELECT FROM pg_constraint AS c
    JOIN pg_attribute AS source_column ON source_column.attrelid = c.conrelid
        AND source_column.attname = expected.column_name AND NOT source_column.attisdropped
    JOIN pg_attribute AS target_column ON target_column.attrelid = c.confrelid
        AND target_column.attname = 'id' AND NOT target_column.attisdropped
    WHERE c.conrelid = to_regclass('public.' || expected.table_name)
        AND c.confrelid = to_regclass('public.' || expected.target_table)
        AND c.contype = 'f' AND c.conkey = ARRAY[source_column.attnum]
        AND c.confkey = ARRAY[target_column.attnum] AND c.confmatchtype = 's'
        AND c.confupdtype = 'a' AND c.confdeltype = 'a'
        AND c.condeferrable AND c.condeferred AND c.convalidated AND c.conenforced
)
UNION ALL
SELECT 'нет или изменена защита: public.' || expected.table_name || '.' || expected.trigger_name
FROM required_guards AS expected
WHERE NOT EXISTS (
    SELECT FROM pg_trigger AS t
    JOIN pg_proc AS p ON p.oid = t.tgfoid
    JOIN pg_language AS language ON language.oid = p.prolang
    WHERE t.tgrelid = to_regclass('public.' || expected.table_name)
        AND t.tgname = expected.trigger_name AND t.tgenabled = 'O' AND NOT t.tgisinternal
        AND pg_get_triggerdef(t.oid) = format(
            'CREATE TRIGGER %%I BEFORE UPDATE ON public.%%I FOR EACH ROW EXECUTE FUNCTION public.%%I()',
            expected.trigger_name, expected.table_name, expected.function_name
        )
        AND language.lanname = 'plpgsql' AND p.prorettype = 'pg_catalog.trigger'::regtype
        AND NOT p.prosecdef AND p.proconfig IS NULL
        AND encode(sha256(convert_to(
            btrim(regexp_replace(p.prosrc, '[[:space:]]+', ' ', 'g')), 'UTF8'
        )), 'hex') = expected.body_sha256
)
ORDER BY problem;
