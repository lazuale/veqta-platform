# Создано Django 6.1.3: 17.11.2026 17:52

import django.core.validators
import django.db.models.deletion
import django.db.models.functions.text
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='EmployeeImport',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('employees_sha256', models.CharField(max_length=64)),
                ('positions_sha256', models.CharField(max_length=64)),
                ('units_sha256', models.CharField(max_length=64)),
                ('accepted_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('source_row_count', models.PositiveIntegerField()),
                ('employee_count', models.PositiveIntegerField()),
                ('source_export_date', models.DateField(verbose_name='Дата выгрузки 1С')),
            ],
            options={
                'verbose_name': 'Принятая выгрузка сотрудников',
                'verbose_name_plural': 'Принятые выгрузки сотрудников',
                'ordering': ['-accepted_at', '-pk'],
                'constraints': [models.UniqueConstraint(fields=('employees_sha256', 'positions_sha256', 'units_sha256'), name='ww_import_hash_triplet_uniq'), models.CheckConstraint(condition=models.Q(('employees_sha256__regex', '^[0-9a-f]{64}$'), ('positions_sha256__regex', '^[0-9a-f]{64}$'), ('units_sha256__regex', '^[0-9a-f]{64}$')), name='ww_import_hash_format_ck'), models.CheckConstraint(condition=models.Q(('source_row_count__gte', models.F('employee_count'))), name='ww_import_counts_ck')],
            },
        ),
        migrations.CreateModel(
            name='Organization',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=255, verbose_name='Наименование')),
                ('external_id', models.CharField(blank=True, max_length=255, null=True, unique=True, verbose_name='Идентификатор 1С (orgExtId)')),
                ('source_name', models.CharField(blank=True, editable=False, max_length=255, verbose_name='Последнее название из 1С')),
                ('requests_enabled', models.BooleanField(default=False, verbose_name='Разрешено создавать заявки')),
            ],
            options={
                'verbose_name': 'Организация',
                'verbose_name_plural': 'Организации',
                'ordering': ['name', 'pk'],
                'constraints': [models.CheckConstraint(condition=models.Q(('name__regex', '\\S')), name='ww_org_name_ck'), models.CheckConstraint(condition=models.Q(('external_id__isnull', True), models.Q(('external_id__regex', '^[^\\s]+$'), ('external_id', django.db.models.functions.text.Lower('external_id'))), _connector='OR'), name='ww_org_external_id_ck')],
            },
        ),
        migrations.CreateModel(
            name='Employee',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('employee_guid', models.UUIDField(unique=True)),
                ('personnel_number', models.CharField(max_length=64)),
                ('full_name', models.CharField(max_length=255)),
                ('position_name', models.CharField(blank=True, max_length=255)),
                ('department_name', models.CharField(blank=True, max_length=255)),
                ('last_seen_import', models.ForeignKey( on_delete=django.db.models.deletion.PROTECT, related_name='last_seen_employees', to='workwear.employeeimport')),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='employees', to='workwear.organization', verbose_name='Организация')),
            ],
            options={
                'verbose_name': 'Сотрудник',
                'verbose_name_plural': 'Сотрудники',
                'ordering': ['full_name', 'pk'],
            },
        ),
        migrations.CreateModel(
            name='Request',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('snapshot_organization_name', models.CharField(editable=False, max_length=255)),
                ('status', models.CharField(choices=[('draft', 'Черновик'), ('closed', 'Завершена')], default='draft', max_length=12)),
                ('version', models.IntegerField(default=1)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('completed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='workwear_completed_requests', to=settings.AUTH_USER_MODEL)),
                ('created_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='workwear_created_requests', to=settings.AUTH_USER_MODEL)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='requests', to='workwear.organization', verbose_name='Организация')),
            ],
            options={
                'verbose_name': 'Заявка на спецодежду',
                'verbose_name_plural': 'Заявки на спецодежду',
                'ordering': ['-created_at', '-pk'],
                'permissions': [('reopen_request', 'Возврат завершённой заявки в работу')],
            },
        ),
        migrations.CreateModel(
            name='RequestEmployee',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('snapshot_full_name', models.CharField(editable=False, max_length=255)),
                ('snapshot_personnel_number', models.CharField(editable=False, max_length=64)),
                ('snapshot_organization_name', models.CharField(editable=False, max_length=255)),
                ('snapshot_position_name', models.CharField(editable=False, max_length=255)),
                ('snapshot_department_name', models.CharField(editable=False, max_length=255)),
                ('employee', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='workwear_memberships', to='workwear.employee')),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='memberships', to='workwear.organization', verbose_name='Организация')),
                ('request', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='members', to='workwear.request')),
            ],
            options={
                'verbose_name': 'Сотрудник в заявке',
                'verbose_name_plural': 'Сотрудники в заявках',
            },
        ),
        migrations.CreateModel(
            name='WorkwearEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('request_number', models.BigIntegerField()),
                ('event_type', models.CharField(max_length=64)),
                ('occurred_at', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('actor_username', models.CharField(max_length=150)),
                ('details', models.JSONField(default=dict)),
                ('actor', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='workwear_events', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'Событие Workwear',
                'verbose_name_plural': 'История событий Workwear',
                'ordering': ['-occurred_at', '-pk'],
            },
        ),
        migrations.CreateModel(
            name='WorkwearItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('code', models.CharField(max_length=32, unique=True, verbose_name='Код')),
                ('name', models.CharField(max_length=120, verbose_name='Наименование')),
                ('category', models.CharField(max_length=64, verbose_name='Категория')),
                ('validity_days', models.SmallIntegerField(validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(32767)], verbose_name='Срок действия, дней')),
                ('is_active', models.BooleanField(default=True, verbose_name='Активна')),
                ('sort_order', models.PositiveIntegerField(default=0, verbose_name='Порядок отображения')),
            ],
            options={
                'verbose_name': 'Позиция спецодежды',
                'verbose_name_plural': 'Позиции спецодежды',
                'ordering': ['sort_order', 'pk'],
                'constraints': [models.CheckConstraint(condition=models.Q(('validity_days__gte', 1), ('validity_days__lte', 32767)), name='ww_item_validity_ck'), models.CheckConstraint(condition=models.Q(models.Q(('code', ''), _negated=True), models.Q(('name', ''), _negated=True), models.Q(('category', ''), _negated=True)), name='ww_item_required_ck')],
            },
        ),
        migrations.CreateModel(
            name='RequestAssignment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('snapshot_item_code', models.CharField(editable=False, max_length=32)),
                ('snapshot_item_name', models.CharField(editable=False, max_length=120)),
                ('snapshot_item_category', models.CharField(editable=False, max_length=64)),
                ('snapshot_validity_days', models.SmallIntegerField(editable=False)),
                ('request_employee', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='assignments', to='workwear.requestemployee')),
                ('item', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='assignments', to='workwear.workwearitem')),
            ],
            options={
                'verbose_name': 'Назначение спецодежды',
                'verbose_name_plural': 'Назначения спецодежды',
            },
        ),
        migrations.AddIndex(
            model_name='employee',
            index=models.Index(fields=['organization', 'full_name'], name='ww_emp_org_name_idx'),
        ),
        migrations.AddIndex(
            model_name='employee',
            index=models.Index(fields=['organization', 'personnel_number'], name='ww_emp_org_number_idx'),
        ),
        migrations.AddConstraint(
            model_name='employee',
            constraint=models.UniqueConstraint(fields=('id', 'organization'), name='ww_emp_id_org_uniq'),
        ),
        migrations.AddConstraint(
            model_name='employee',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('personnel_number', ''), _negated=True), models.Q(('full_name', ''), _negated=True)), name='ww_employee_required_ck'),
        ),
        migrations.AddIndex(
            model_name='request',
            index=models.Index(fields=['organization', 'status', '-created_at'], name='ww_req_org_status_dt_idx'),
        ),
        migrations.AddConstraint(
            model_name='request',
            constraint=models.UniqueConstraint(fields=('id', 'organization'), name='ww_req_id_org_uniq'),
        ),
        migrations.AddConstraint(
            model_name='request',
            constraint=models.CheckConstraint(condition=models.Q(('status__in', ['draft', 'closed'])), name='ww_req_status_ck'),
        ),
        migrations.AddConstraint(
            model_name='request',
            constraint=models.CheckConstraint(condition=models.Q(('version__gte', 1)), name='ww_req_version_ck'),
        ),
        migrations.AddConstraint(
            model_name='request',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('completed_at__isnull', True), ('completed_by__isnull', True), ('status', 'draft')), models.Q(('completed_at__isnull', False), ('completed_by__isnull', False), ('status', 'closed')), _connector='OR'), name='ww_req_completion_ck'),
        ),
        migrations.AddConstraint(
            model_name='requestemployee',
            constraint=models.UniqueConstraint(fields=('request', 'employee'), name='ww_member_request_emp_uniq'),
        ),
        migrations.AddConstraint(
            model_name='requestemployee',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('snapshot_full_name', ''), _negated=True), models.Q(('snapshot_personnel_number', ''), _negated=True), models.Q(('snapshot_organization_name', ''), _negated=True)), name='ww_member_snapshot_ck'),
        ),
        migrations.AddIndex(
            model_name='workwearevent',
            index=models.Index(fields=['request_number', '-occurred_at', '-id'], name='ww_event_req_time_idx'),
        ),
        migrations.AddConstraint(
            model_name='workwearevent',
            constraint=models.CheckConstraint(condition=models.Q(('request_number__gte', 1)), name='ww_event_req_positive_ck'),
        ),
        migrations.AddConstraint(
            model_name='workwearevent',
            constraint=models.CheckConstraint(condition=models.Q(('event_type', ''), _negated=True), name='ww_event_type_nonempty_ck'),
        ),
        migrations.AddConstraint(
            model_name='requestassignment',
            constraint=models.CheckConstraint(condition=models.Q(('snapshot_validity_days__gte', 1), ('snapshot_validity_days__lte', 32767)), name='ww_assignment_validity_ck'),
        ),
        migrations.AddConstraint(
            model_name='requestassignment',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('snapshot_item_code', ''), _negated=True), models.Q(('snapshot_item_name', ''), _negated=True), models.Q(('snapshot_item_category', ''), _negated=True)), name='ww_assignment_snapshot_ck'),
        ),
        migrations.AddConstraint(
            model_name='requestassignment',
            constraint=models.UniqueConstraint(fields=('request_employee', 'item'), name='ww_assignment_member_item_uniq'),
        ),
        # Составные FK и межтабличные guards дополняют декларативные модели.
        migrations.RunSQL(sql=r"""
CREATE FUNCTION ww_guard_employee_identity()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.employee_guid IS DISTINCT FROM OLD.employee_guid
       OR NEW.organization_id IS DISTINCT FROM OLD.organization_id
    THEN
        RAISE EXCEPTION
            'Employee identity is immutable'
            USING
                ERRCODE = '23514',
                CONSTRAINT = 'ww_employee_identity_immutable';
    END IF;

    RETURN NEW;
END;
$$;

CREATE FUNCTION ww_guard_request_identity()
                RETURNS trigger
                LANGUAGE plpgsql
                AS $$
                BEGIN
                    IF NEW.id IS DISTINCT FROM OLD.id
                       OR NEW.snapshot_organization_name IS DISTINCT FROM OLD.snapshot_organization_name
                       OR NEW.organization_id IS DISTINCT FROM OLD.organization_id
                       OR NEW.created_at IS DISTINCT FROM OLD.created_at
                       OR NEW.created_by_id IS DISTINCT FROM OLD.created_by_id
                    THEN
                        RAISE EXCEPTION
                            'Request identity and origin are immutable'
                            USING
                                ERRCODE = '23514',
                                CONSTRAINT = 'ww_request_identity_immutable';
                    END IF;

                    RETURN NEW;
                END;
                $$;

CREATE FUNCTION ww_reject_event_change()
                RETURNS trigger
                LANGUAGE plpgsql
                AS $$
                BEGIN
                    RAISE EXCEPTION
                        'Workwear event history is append-only'
                        USING
                            ERRCODE = '23514',
                            CONSTRAINT = 'ww_event_append_only';

                    RETURN NULL;
                END;
                $$;

CREATE FUNCTION ww_guard_member_write()
                RETURNS trigger LANGUAGE plpgsql AS $$
                DECLARE
                    v_request_id bigint;
                    v_status varchar(12);
                    v_employee workwear_employee%ROWTYPE;
                BEGIN
                    IF TG_OP = 'INSERT' THEN
                        -- Тот же namespace, что ingest_lock.py; ключ миграции неизменяем.
                        PERFORM pg_advisory_xact_lock_shared(1448171348, 1);
                        IF NOT EXISTS (
                            SELECT 1 FROM workwear_employee e
                            WHERE e.id = NEW.employee_id AND e.last_seen_import_id = (
                                SELECT id FROM workwear_employeeimport ORDER BY accepted_at DESC, id DESC LIMIT 1
                            )
                        ) THEN
                            RAISE EXCEPTION 'Employee is absent from the latest accepted roster'
                                USING ERRCODE = '23514', CONSTRAINT = 'ww_member_current_import_guard';
                        END IF;
                        v_request_id := NEW.request_id;
                    ELSIF TG_OP = 'UPDATE' THEN
                        IF NEW IS DISTINCT FROM OLD THEN
                            RAISE EXCEPTION 'Membership identity is immutable'
                                USING ERRCODE = '23514',
                                      CONSTRAINT = 'ww_member_identity_immutable';
                        END IF;
                        v_request_id := OLD.request_id;
                    ELSE
                        v_request_id := OLD.request_id;
                    END IF;

                    SELECT status INTO v_status
                    FROM workwear_request
                    WHERE id = v_request_id
                    FOR UPDATE;

                    IF NOT FOUND THEN
                        IF TG_OP = 'DELETE' THEN
                            RETURN OLD;
                        END IF;
                        RAISE EXCEPTION 'Parent request does not exist'
                            USING ERRCODE = '23503';
                    END IF;

                    IF v_status <> 'draft' THEN
                        RAISE EXCEPTION 'Closed request membership cannot be modified'
                            USING ERRCODE = '23514',
                                  CONSTRAINT = 'ww_member_closed_guard';
                    END IF;

                    IF TG_OP = 'DELETE' THEN
                        RETURN OLD;
                    END IF;
                    IF TG_OP = 'INSERT' THEN
                        SELECT * INTO v_employee FROM workwear_employee WHERE id = NEW.employee_id;
                        NEW.snapshot_full_name := v_employee.full_name;
                        NEW.snapshot_personnel_number := v_employee.personnel_number;
                        NEW.snapshot_position_name := v_employee.position_name;
                        NEW.snapshot_department_name := v_employee.department_name;
                        SELECT name INTO NEW.snapshot_organization_name FROM workwear_organization
                            WHERE id = v_employee.organization_id;
                    END IF;
                    RETURN NEW;
                END;
                $$;

CREATE FUNCTION ww_guard_assignment_write()
                RETURNS trigger LANGUAGE plpgsql AS $$
                DECLARE
                    v_member_id bigint;
                    v_request_id bigint;
                    v_status varchar(12);
                    v_item workwear_workwearitem%ROWTYPE;
                BEGIN
                    IF TG_OP = 'INSERT' THEN
                        v_member_id := NEW.request_employee_id;
                    ELSIF TG_OP = 'UPDATE' THEN
                        IF NEW.id IS DISTINCT FROM OLD.id
                           OR NEW.request_employee_id IS DISTINCT FROM OLD.request_employee_id
                           OR NEW.item_id IS DISTINCT FROM OLD.item_id
                           OR NEW.snapshot_item_code IS DISTINCT FROM OLD.snapshot_item_code
                           OR NEW.snapshot_item_name IS DISTINCT FROM OLD.snapshot_item_name
                           OR NEW.snapshot_item_category IS DISTINCT FROM OLD.snapshot_item_category
                           OR NEW.snapshot_validity_days IS DISTINCT FROM OLD.snapshot_validity_days
                        THEN
                            RAISE EXCEPTION 'Assignment identity is immutable'
                                USING ERRCODE = '23514',
                                      CONSTRAINT = 'ww_assignment_identity_immutable';
                        END IF;
                        v_member_id := OLD.request_employee_id;
                    ELSE
                        v_member_id := OLD.request_employee_id;
                    END IF;

                    SELECT request_id INTO v_request_id
                    FROM workwear_requestemployee
                    WHERE id = v_member_id;

                    IF NOT FOUND THEN
                        IF TG_OP = 'DELETE' THEN
                            RETURN OLD;
                        END IF;
                        RAISE EXCEPTION 'Parent membership does not exist'
                            USING ERRCODE = '23503';
                    END IF;

                    SELECT status INTO v_status
                    FROM workwear_request
                    WHERE id = v_request_id
                    FOR UPDATE;

                    IF NOT FOUND THEN
                        IF TG_OP = 'DELETE' THEN
                            RETURN OLD;
                        END IF;
                        RAISE EXCEPTION 'Parent request does not exist'
                            USING ERRCODE = '23503';
                    END IF;

                    IF v_status <> 'draft' THEN
                        RAISE EXCEPTION 'Closed request assignment cannot be modified'
                            USING ERRCODE = '23514',
                                  CONSTRAINT = 'ww_assignment_closed_guard';
                    END IF;

                    IF TG_OP = 'DELETE' THEN
                        RETURN OLD;
                    END IF;
                    IF TG_OP = 'INSERT' THEN
                        SELECT * INTO v_item FROM workwear_workwearitem WHERE id = NEW.item_id FOR SHARE;
                        IF NOT FOUND THEN
                            RAISE EXCEPTION 'Unknown catalog item' USING ERRCODE = '23503';
                        END IF;
                        IF NOT v_item.is_active THEN
                            RAISE EXCEPTION 'Inactive item cannot be assigned'
                                USING ERRCODE = '23514', CONSTRAINT = 'ww_assignment_active_guard';
                        END IF;
                        NEW.snapshot_item_code := v_item.code;
                        NEW.snapshot_item_name := v_item.name;
                        NEW.snapshot_item_category := v_item.category;
                        NEW.snapshot_validity_days := v_item.validity_days;
                    END IF;
                    RETURN NEW;
                END;
                $$;

CREATE FUNCTION ww_guard_request_lifecycle()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF TG_OP = 'DELETE' THEN
                        IF OLD.status = 'closed' THEN
                            RAISE EXCEPTION 'Closed request cannot be deleted'
                                USING ERRCODE = '23514',
                                      CONSTRAINT = 'ww_request_closed_delete_guard';
                        END IF;
                        RETURN OLD;
                    END IF;

                    IF OLD.status = 'closed'
                       AND NEW.status = 'closed'
                       AND NEW IS DISTINCT FROM OLD
                    THEN
                        RAISE EXCEPTION 'Closed request cannot be edited'
                            USING ERRCODE = '23514',
                                  CONSTRAINT = 'ww_request_closed_update_guard';
                    END IF;

                    IF NEW.version < OLD.version THEN
                        RAISE EXCEPTION 'Request version cannot decrease'
                            USING ERRCODE = '23514', CONSTRAINT = 'ww_request_version_monotonic_guard';
                    END IF;

                    IF NEW.status IS DISTINCT FROM OLD.status
                       AND NEW.version <> OLD.version + 1
                    THEN
                        RAISE EXCEPTION 'Status transition must increment version'
                            USING ERRCODE = '23514',
                                  CONSTRAINT = 'ww_request_transition_version_guard';
                    END IF;

                    IF OLD.status = 'draft' AND NEW.status = 'closed' THEN

                        IF NOT EXISTS (
                            SELECT 1
                            FROM workwear_requestemployee m
                            JOIN workwear_requestassignment a
                              ON a.request_employee_id = m.id
                            WHERE m.request_id = NEW.id
                        ) THEN
                            RAISE EXCEPTION 'Request has no assignments'
                                USING ERRCODE = '23514',
                                      CONSTRAINT = 'ww_request_nonempty_guard';
                        END IF;

                        IF EXISTS (
                            SELECT 1
                            FROM workwear_requestemployee m
                            WHERE m.request_id = NEW.id
                              AND (
                                  NOT EXISTS (
                                      SELECT 1
                                      FROM workwear_requestassignment a
                                      WHERE a.request_employee_id = m.id
                                  )
                              )
                        ) THEN
                            RAISE EXCEPTION 'Request members are incomplete'
                                USING ERRCODE = '23514',
                                      CONSTRAINT = 'ww_request_member_completeness_guard';
                        END IF;

                    END IF;

                    RETURN NEW;
                END;
                $$;

CREATE FUNCTION ww_reject_structure_truncate()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION 'Workwear structural TRUNCATE is forbidden'
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'ww_structure_no_truncate';
                    RETURN NULL;
                END;
                $$;

CREATE FUNCTION ww_guard_request_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_org workwear_organization%ROWTYPE;
BEGIN
    IF NEW.status <> 'draft' THEN
        RAISE EXCEPTION 'New requests must start as drafts'
            USING ERRCODE = '23514', CONSTRAINT = 'ww_request_initial_draft_guard';
    END IF;
    IF NEW.version <> 1 THEN
        RAISE EXCEPTION 'New requests must start at version 1'
            USING ERRCODE = '23514', CONSTRAINT = 'ww_request_initial_version_guard';
    END IF;
    SELECT * INTO v_org FROM workwear_organization WHERE id = NEW.organization_id FOR SHARE;
    IF NOT FOUND OR NOT v_org.requests_enabled THEN
        RAISE EXCEPTION 'Organization is not enabled for new requests'
            USING ERRCODE = '23514', CONSTRAINT = 'ww_request_organization_enabled_guard';
    END IF;
    NEW.snapshot_organization_name := v_org.name;
    RETURN NEW;
END $$;

CREATE FUNCTION ww_guard_organization_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id OR
       (OLD.external_id IS NOT NULL AND NEW.external_id IS DISTINCT FROM OLD.external_id) THEN
        RAISE EXCEPTION 'Organization identity is immutable'
            USING ERRCODE = '23514', CONSTRAINT = 'ww_organization_identity_immutable';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION ww_guard_item_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.code IS DISTINCT FROM OLD.code THEN
        RAISE EXCEPTION 'Item identity is immutable'
            USING ERRCODE = '23514', CONSTRAINT = 'ww_item_identity_immutable';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER ww_employee_identity_bu
                BEFORE UPDATE ON workwear_employee
                FOR EACH ROW
                EXECUTE FUNCTION ww_guard_employee_identity();

CREATE TRIGGER ww_request_identity_bu
                BEFORE UPDATE ON workwear_request
                FOR EACH ROW
                EXECUTE FUNCTION ww_guard_request_identity();

CREATE TRIGGER ww_event_no_update_delete
                BEFORE UPDATE OR DELETE
                ON workwear_workwearevent
                FOR EACH ROW
                EXECUTE FUNCTION ww_reject_event_change();

CREATE TRIGGER ww_event_no_truncate
                BEFORE TRUNCATE
                ON workwear_workwearevent
                FOR EACH STATEMENT
                EXECUTE FUNCTION ww_reject_event_change();

CREATE TRIGGER ww_member_write_biud
                BEFORE INSERT OR UPDATE OR DELETE
                ON workwear_requestemployee
                FOR EACH ROW
                EXECUTE FUNCTION ww_guard_member_write();

CREATE TRIGGER ww_assignment_write_biud
                BEFORE INSERT OR UPDATE OR DELETE
                ON workwear_requestassignment
                FOR EACH ROW
                EXECUTE FUNCTION ww_guard_assignment_write();

CREATE TRIGGER ww_request_lifecycle_bud
                BEFORE UPDATE OR DELETE
                ON workwear_request
                FOR EACH ROW
                EXECUTE FUNCTION ww_guard_request_lifecycle();

CREATE TRIGGER ww_request_no_truncate
                BEFORE TRUNCATE ON workwear_request
                FOR EACH STATEMENT
                EXECUTE FUNCTION ww_reject_structure_truncate();

CREATE TRIGGER ww_member_no_truncate
                BEFORE TRUNCATE ON workwear_requestemployee
                FOR EACH STATEMENT
                EXECUTE FUNCTION ww_reject_structure_truncate();

CREATE TRIGGER ww_assignment_no_truncate
                BEFORE TRUNCATE ON workwear_requestassignment
                FOR EACH STATEMENT
                EXECUTE FUNCTION ww_reject_structure_truncate();

CREATE TRIGGER ww_request_initial_bi
BEFORE INSERT ON workwear_request
FOR EACH ROW EXECUTE FUNCTION ww_guard_request_insert();

CREATE TRIGGER ww_organization_identity_bu BEFORE UPDATE ON workwear_organization
FOR EACH ROW EXECUTE FUNCTION ww_guard_organization_identity();

CREATE TRIGGER ww_item_identity_bu BEFORE UPDATE ON workwear_workwearitem
FOR EACH ROW EXECUTE FUNCTION ww_guard_item_identity();

ALTER TABLE workwear_requestemployee ADD CONSTRAINT ww_member_req_org_fk
FOREIGN KEY (request_id, organization_id) REFERENCES workwear_request (id, organization_id)
ON UPDATE RESTRICT ON DELETE NO ACTION NOT DEFERRABLE;
ALTER TABLE workwear_requestemployee ADD CONSTRAINT ww_member_emp_org_fk
FOREIGN KEY (employee_id, organization_id) REFERENCES workwear_employee (id, organization_id)
ON UPDATE RESTRICT ON DELETE NO ACTION NOT DEFERRABLE;

""", reverse_sql=r"""
ALTER TABLE workwear_requestemployee DROP CONSTRAINT ww_member_req_org_fk;
ALTER TABLE workwear_requestemployee DROP CONSTRAINT ww_member_emp_org_fk;
DROP TRIGGER ww_item_identity_bu ON workwear_workwearitem;
DROP TRIGGER ww_organization_identity_bu ON workwear_organization;
DROP TRIGGER ww_request_initial_bi ON workwear_request;
DROP TRIGGER ww_assignment_no_truncate ON workwear_requestassignment;
DROP TRIGGER ww_member_no_truncate ON workwear_requestemployee;
DROP TRIGGER ww_request_no_truncate ON workwear_request;
DROP TRIGGER ww_request_lifecycle_bud ON workwear_request;
DROP TRIGGER ww_assignment_write_biud ON workwear_requestassignment;
DROP TRIGGER ww_member_write_biud ON workwear_requestemployee;
DROP TRIGGER ww_event_no_truncate ON workwear_workwearevent;
DROP TRIGGER ww_event_no_update_delete ON workwear_workwearevent;
DROP TRIGGER ww_request_identity_bu ON workwear_request;
DROP TRIGGER ww_employee_identity_bu ON workwear_employee;
DROP FUNCTION ww_guard_item_identity();
DROP FUNCTION ww_guard_organization_identity();
DROP FUNCTION ww_guard_request_insert();
DROP FUNCTION ww_reject_structure_truncate();
DROP FUNCTION ww_guard_request_lifecycle();
DROP FUNCTION ww_guard_assignment_write();
DROP FUNCTION ww_guard_member_write();
DROP FUNCTION ww_reject_event_change();
DROP FUNCTION ww_guard_request_identity();
DROP FUNCTION ww_guard_employee_identity();
"""),
    ]
