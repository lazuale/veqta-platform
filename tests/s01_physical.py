"""Independent frozen-catalog oracle and real runtime negative SQL on synthetic rows."""

import gzip
import json
from pathlib import Path
from uuid import UUID

import django
from django.db import DatabaseError, connection, transaction

django.setup()
from django.contrib import admin
from django.contrib.auth import get_user_model

physical = json.loads(
    gzip.decompress(Path("docs/VEQTA-N08-V01-V05-Final-Blueprint.json.gz").read_bytes())
)["effective_N08"]["physical"]
checks = []


def sql(statement, params=()):
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        return cursor.fetchall() if cursor.description else []


def reject(label, statement, params=(), state="23514"):
    try:
        with transaction.atomic():
            sql(statement, params)
            sql("SET CONSTRAINTS ALL IMMEDIATE")
    except DatabaseError as exc:
        assert exc.__cause__.sqlstate == state, (label, str(exc))
        checks.append(
            {
                "case": label,
                "sqlstate": state,
                "constraint": exc.__cause__.diag.constraint_name,
            }
        )
    else:
        raise AssertionError(label)


columns = sql("""SELECT table_name,column_name,data_type,is_nullable,is_identity,column_default
 FROM information_schema.columns WHERE table_schema='public' ORDER BY table_name,ordinal_position""")
# information_schema includes only accessible columns; runtime has SELECT on all subject columns.
actual = {
    (t, n): (typ, nullable, identity, default)
    for t, n, typ, nullable, identity, default in columns
    if t in physical
}
expected = {}
for t, spec in physical.items():
    for c in spec["columns"]:
        n = c["name"]
        typ = c.get("sql_type", c.get("type"))
        if "identity" in typ or "PK существующей" in typ or typ.startswith("FK"):
            dtype = "bigint"
        elif "jsonb" in typ:
            dtype = "jsonb"
        elif typ == "timestamptz":
            dtype = "timestamp with time zone"
        elif typ in ("bigint", "date", "boolean"):
            dtype = typ
        elif typ == "uuid PK":
            dtype = "uuid"
        else:
            dtype = "text"
        expected[t, n] = (
            dtype,
            "YES" if c["nullable"] else "NO",
            "YES" if n == "id" else "NO",
            None,
        )
assert actual == expected, {
    "missing": list(expected.keys() - actual.keys()),
    "mismatch": [
        (k, v, actual.get(k)) for k, v in expected.items() if actual.get(k) != v
    ],
}
constraints = sql("""SELECT c.conrelid::regclass::text,c.conname,c.contype,pg_get_constraintdef(c.oid),c.convalidated
 FROM pg_constraint c JOIN pg_class r ON r.oid=c.conrelid JOIN pg_namespace n ON n.oid=r.relnamespace
 WHERE n.nspname='public' ORDER BY 1,2""")
constraints = [r for r in constraints if r[0] in physical]
assert all(r[4] for r in constraints)
expected_fk = {
    (
        t,
        c["name"],
        "accounts_user"
        if c.get("foreign_key") == "auth_identity"
        else c.get("foreign_key"),
    )
    for t, s in physical.items()
    for c in s["columns"]
    if c.get("foreign_key")
}
expected_fk |= {
    ("command_attempt", "actor_id", "accounts_user"),
    ("command_attempt", "work_id", "work"),
}
import re

actual_fk = set()
for table, name, kind, definition, _ in constraints:
    if kind == "f":
        if name == "reminder_request_work_fk":
            assert (
                "FOREIGN KEY (request_id, work_id) REFERENCES request(id, work_id)"
                in definition
            )
        else:
            m = re.search(r"FOREIGN KEY \((\w+)\) REFERENCES (\w+)\(id\)", definition)
            assert m, definition
            actual_fk.add((table, *m.groups()))
assert actual_fk == expected_fk, (actual_fk - expected_fk, expected_fk - actual_fk)
assert sum(r[2] == "p" for r in constraints) == 20
assert sum(r[2] == "c" for r in constraints) == 46
assert sum(r[2] == "u" for r in constraints) == 14
assert sum(r[2] == "f" for r in constraints) == 37
expected_unique = {
    ("command_attempt", "relative_path"),
    ("command_attempt", "stage_key"),
    ("direction", "code"),
    ("operation_kind", "code"),
    ("document_kind", "code"),
    ("document", "relative_path"),
    ("request", "id, work_id"),
    ("work_organization", "work_id, organization_id"),
    ("work_site", "work_id, site_id"),
    ("document_organization", "document_id, organization_id"),
    ("document_site", "document_id, site_id"),
    ("work_document", "work_id, document_id, purpose"),
    ("history_document", "fact_id, document_id, slot"),
    ("history_reference", "fact_id, target_fact_id, role"),
}
assert {
    (r[0], r[3].removeprefix("UNIQUE (").removesuffix(")"))
    for r in constraints
    if r[2] == "u"
} == expected_unique

indexes = sql(
    """SELECT tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 1,2"""
)
indexes = [r for r in indexes if r[0] in physical]
assert sum(" WHERE " in r[2] and "UNIQUE INDEX" in r[2] for r in indexes) == 8
assert len(indexes) == 80
assert not any("pattern_ops" in r[2] for r in indexes)

assert {r[0] for r in indexes if " USING hash " in r[2]} == {
    "work_identifier",
    "document_identifier",
}
seq = sql(
    "SELECT sequencename,cache_size,cycle FROM pg_sequences WHERE schemaname='public' ORDER BY 1"
)
assert ("history_fact_id_seq", 1, False) in seq
assert all(m._meta.app_label != "activity" for m in admin.site._registry)
from activity.models import Organization

synthetic = Organization.objects.create(label="ORM synthetic catalog", is_active=True)
assert Organization.objects.get(pk=synthetic.pk).label == "ORM synthetic catalog"
synthetic.label = "ORM updated"
synthetic.save(update_fields=["label"])
assert Organization.objects.get(pk=synthetic.pk).label == "ORM updated"
actor = get_user_model().objects.get(username="runtime-owner").pk
d = sql(
    "INSERT INTO direction(label,is_active,code) VALUES ('D',true,'D') RETURNING id"
)[0][0]
o = sql(
    "INSERT INTO operation_kind(label,is_active,code) VALUES ('O',true,'OTHER') RETURNING id"
)[0][0]
k = sql(
    "INSERT INTO document_kind(label,is_active,code) VALUES ('K',true,'OTHER') RETURNING id"
)[0][0]


def work():
    return sql(
        "INSERT INTO work(direction_id,operation_kind_id,state,priority) VALUES (%s,%s,'open','normal') RETURNING id",
        (d, o),
    )[0][0]


w = work()
w2 = work()
path = "d-1/2026/k-1/" + "1" * 32 + ".pdf"
doc = sql(
    "INSERT INTO document(direction_id,document_kind_id,original_name,size_bytes,sha256,relative_path) VALUES (%s,%s,'a.pdf',0,%s,%s) RETURNING id",
    (d, k, "a" * 64, path),
)[0][0]
req = sql(
    "INSERT INTO request(work_id,subject,recipient,due_date,state) VALUES (%s,'s','r','2026-12-18','pending') RETURNING id",
    (w,),
)[0][0]
sql(
    "INSERT INTO reminder(work_id,request_id,attention_at,state) VALUES (%s,%s,now(),'active')",
    (w, req),
)
sql("INSERT INTO reminder(work_id,attention_at,state) VALUES (%s,now(),'active')", (w,))
reject(
    "request belonging",
    "INSERT INTO reminder(work_id,request_id,attention_at,state) VALUES (%s,%s,now(),'active')",
    (w2, req),
    "23503",
)
reject(
    "period incomplete", "UPDATE work SET period_start='2026-01-01' WHERE id=%s", (w,)
)
reject(
    "period reversed",
    "UPDATE work SET period_start='2026-02-01',period_end='2026-01-01' WHERE id=%s",
    (w,),
)
reject("state", "UPDATE work SET state='waiting' WHERE id=%s", (w,))
reject("priority", "UPDATE work SET priority='low' WHERE id=%s", (w,))
reject(
    "catalog blank",
    "INSERT INTO direction(label,is_active,code) VALUES (E'\\t',true,'X')",
)
reject(
    "catalog duplicate",
    "INSERT INTO direction(label,is_active,code) VALUES ('x',true,'D')",
    state="23505",
)
reject(
    "catalog invalid code",
    "INSERT INTO direction(label,is_active,code) VALUES ('x',true,'bad code')",
)
reject("FK", "UPDATE work SET direction_id=-1 WHERE id=%s", (w,), "23503")
reject(
    "document unsafe path",
    "INSERT INTO document(direction_id,document_kind_id,original_name,size_bytes,sha256,relative_path) VALUES (%s,%s,'x',0,%s,'../x')",
    (d, k, "a" * 64),
)
reject(
    "document negative size",
    "INSERT INTO document(direction_id,document_kind_id,original_name,size_bytes,sha256,relative_path) VALUES (%s,%s,'x',-1,%s,%s)",
    (d, k, "a" * 64, path.replace("1" * 32, "2" * 32)),
)
reject(
    "document invalid hash",
    "INSERT INTO document(direction_id,document_kind_id,original_name,size_bytes,sha256,relative_path) VALUES (%s,%s,'x',0,'BAD',%s)",
    (d, k, path.replace("1" * 32, "2" * 32)),
)
sql(
    "INSERT INTO work_identifier(work_id,raw_value) VALUES (%s,%s)",
    (w, "000" + "x" * 9000),
)
reject(
    "identifier kind",
    "INSERT INTO work_identifier(work_id,raw_value,kind) VALUES (%s,'x','unknown')",
    (w,),
)
sql(
    "INSERT INTO work_document(work_id,document_id,purpose) VALUES (%s,%s,'basis')",
    (w, doc),
)
reject(
    "assignment duplicate",
    "INSERT INTO work_document(work_id,document_id,purpose) VALUES (%s,%s,'basis')",
    (w, doc),
    "23505",
)
fact_sql = "INSERT INTO history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) VALUES (%s,%s,%s,'actor',now(),%s::jsonb) RETURNING id"
f = sql(fact_sql, ("FACT-01", w, actor, "{}"))[0][0]
f2 = sql(fact_sql, ("FACT-02", w, actor, "{}"))[0][0]
reject("initial fact duplicate", fact_sql, ("FACT-01", w, actor, "{}"), "23505")
reject("fact wrong subject", fact_sql, ("FACT-08", w, actor, "{}"))
reject("fact missing subject", fact_sql, ("FACT-01", None, actor, "{}"))
reject("fact nonobject", fact_sql, ("FACT-02", w, actor, "[]"))
reject(
    "fact two subjects",
    "INSERT INTO history_fact(kind,work_id,document_id,actor_id,actor_label,recorded_at,payload) VALUES ('FACT-01',%s,%s,%s,'actor',now(),'{}')",
    (w, doc, actor),
)
sql(
    "INSERT INTO history_document(fact_id,document_id,slot,snapshot) VALUES (%s,%s,'assignment_basis','{}')",
    (f, doc),
)
reject(
    "single assignment slot",
    "INSERT INTO history_document(fact_id,document_id,slot,snapshot) VALUES (%s,%s,'assignment_material','{}')",
    (f, doc),
    "23505",
)
reject(
    "self reference",
    "INSERT INTO history_reference(fact_id,target_fact_id,role) VALUES (%s,%s,'previous_closure')",
    (f, f),
)
sql(
    "INSERT INTO history_reference(fact_id,target_fact_id,role) VALUES (%s,%s,'previous_closure')",
    (f2, f),
)
token = UUID("11111111-1111-1111-1111-111111111111")
receipt = "INSERT INTO command_attempt(token,actor_id,operation,intent_digest,scope,status,created_at,work_id,relative_path,size_bytes,sha256) VALUES (%s,%s,%s,%s,'{}','pending',now(),%s,%s,%s,%s)"
reject(
    "file attempt missing",
    "INSERT INTO command_attempt(token,actor_id,operation,intent_digest,scope,status,created_at) VALUES (%s,%s,'OP-09',%s,'{}','pending',now())",
    (token, actor, "a" * 64),
)
reject(
    "nonfile has file fields",
    receipt,
    (token, actor, "OP-01", "a" * 64, w, path, 0, "a" * 64),
)
reject(
    "path token mismatch",
    receipt,
    (token, actor, "OP-09", "a" * 64, w, path.replace("1" * 32, "2" * 32), 0, "a" * 64),
)
sql(receipt, (token, actor, "OP-09", "a" * 64, w, path, 0, "a" * 64))
reject(
    "confirm without stage",
    "UPDATE command_attempt SET status='confirmed',result='{}' WHERE token=%s",
    (token,),
)
reject(
    "stage pair", "UPDATE command_attempt SET stage_key='one' WHERE token=%s", (token,)
)
reject(
    "result pending", "UPDATE command_attempt SET result='{}' WHERE token=%s", (token,)
)
sql(
    "UPDATE command_attempt SET stage_key='one',stage_identity='{}' WHERE token=%s",
    (token,),
)
sql(
    "UPDATE command_attempt SET status='confirmed',result='{}' WHERE token=%s", (token,)
)
for t in physical:
    if t not in {
        "work_organization",
        "work_site",
        "document_organization",
        "document_site",
        "work_identifier",
        "document_identifier",
        "work_document",
    }:
        reject("delete " + t, f"DELETE FROM {t} WHERE false", state="42501")
for t, col in [
    ("history_fact", "payload"),
    ("history_document", "snapshot"),
    ("history_reference", "role"),
    ("document", "relative_path"),
    ("document", "sha256"),
    ("document", "size_bytes"),
    ("document", "original_name"),
    ("command_attempt", "intent_digest"),
    ("command_attempt", "relative_path"),
    ("direction", "code"),
    ("request", "work_id"),
    ("reminder", "request_id"),
]:
    reject(
        "immutable " + t + "." + col,
        f"UPDATE {t} SET {col}={col} WHERE false",
        state="42501",
    )
reject(
    "manual history id",
    "INSERT INTO history_fact(id,kind,actor_id,actor_label,recorded_at,payload) VALUES (123,'FACT-01',%s,'actor',now(),'{}')",
    (actor,),
    "42501",
)
reject(
    "history sequence reset", "SELECT setval('history_fact_id_seq',1)", state="42501"
)
print(
    json.dumps(
        {
            "tables": len(physical),
            "columns": len(actual),
            "foreign_keys": len(actual_fk) + 1,
            "constraints": constraints,
            "indexes": indexes,
            "sequences": seq,
            "negative_checks": checks,
            "positive_synthetic": "PASS",
        },
        indent=2,
    )
)
