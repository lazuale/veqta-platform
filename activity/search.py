"""E0: exact typed inputs and allowlisted SQL extraction; no search projection."""

import hashlib
import json
from datetime import datetime

from django.core.exceptions import ValidationError
from django.db import connection
from django.utils import timezone

from . import access

IDENTIFIER_KINDS = ("waybill", "memo", "vin", "plate", "garage", "inventory", "serial")
KINDS = (
    "work",
    "document",
    "request",
    "reminder",
    "direction",
    "operation_kind",
    "document_kind",
    "organization",
    "site",
)
# Literal paths copied from frozen E0; no arbitrary recursive JSON scan.
HISTORY_TEXT = {
    "FACT-01": (
        "initial_context.description",
        "initial_context.context_note",
        "initial_context.direction.label",
        "initial_context.operation.label",
        "initial_context.organizations[].label",
        "initial_context.sites[].label",
    ),
    "FACT-02": tuple(
        f"changes.{field}.{side}{suffix}"
        for field, suffix in (
            ("description", ""),
            ("context_note", ""),
            ("direction", ".label"),
            ("operation", ".label"),
            ("organizations", "[].label"),
            ("sites", "[].label"),
        )
        for side in ("before", "after")
    )
    + ("reason",),
    "FACT-03": ("previous_assignee.label", "new_assignee.label"),
    "FACT-04": ("result_text",),
    "FACT-05": ("reason",),
    "FACT-06": ("reason",),
    "FACT-07": ("content",),
    "FACT-08": tuple(
        "initial_archive_context." + p
        for p in (
            "context_note",
            "original_name",
            "number",
            "direction.label",
            "document_kind.label",
            "organizations[].label",
            "sites[].label",
        )
    ),
    "FACT-09": tuple(
        f"changes.{field}.{side}{suffix}"
        for field, suffix in (
            ("context_note", ""),
            ("number", ""),
            ("direction", ".label"),
            ("document_kind", ".label"),
            ("organizations", "[].label"),
            ("sites", "[].label"),
        )
        for side in ("before", "after")
    )
    + ("reason",),
    "FACT-11": ("reason",),
    "FACT-12": ("description",),
    "FACT-13": ("subject_and_recipient.subject", "subject_and_recipient.recipient"),
    "FACT-14": ("content",),
    "FACT-15": ("response_text",),
    "FACT-16": ("reason",),
    "FACT-17": ("reason_kind_and_text.text",),
    "FACT-18": ("reason",),
    "FACT-19": ("action_context.action_note", "request_identity_snapshot.label"),
    "FACT-20": ("reason",),
    "FACT-21": ("action",),
    "FACT-22": ("reason",),
    "FACT-23": ("changes.before.label", "changes.after.label"),
    "FACT-24": ("correction", "reason"),
}
HISTORY_IDS = {
    "FACT-01": ("initial_context.identifiers[]",),
    "FACT-02": ("changes.identifiers.before[]", "changes.identifiers.after[]"),
    "FACT-08": ("initial_archive_context.identifiers[]",),
    "FACT-09": ("changes.identifiers.before[]", "changes.identifiers.after[]"),
}
HISTORY_NUMBERS = {
    "FACT-08": ("initial_archive_context.number",),
    "FACT-09": ("changes.number.before", "changes.number.after"),
}
SNAPSHOT_TEXT = (
    "context_note",
    "display_name",
    "number",
    "direction.label",
    "document_kind.label",
    "organizations[].label",
    "sites[].label",
)
TEXT_FIELDS = {
    "work": ("description", "context_note"),
    "document": ("original_name", "context_note", "number"),
    "request": ("subject", "recipient"),
    "reminder": ("action_note",),
}
CONTEXT_FIELDS = {
    "direction_id",
    "assignee_id",
    "operation_kind_id",
    "document_kind_id",
    "organization_id",
    "site_id",
    "work_id",
    "state",
}


def _fail(code="invalid_filter"):
    raise ValidationError(code, code=code)


def _terms(terms, text):
    if not isinstance(terms, (list, tuple)):
        _fail("invalid_term")
    if len(terms) > 2000:
        _fail("too_large")
    out = {}
    for term in terms:
        if not isinstance(term, dict) or set(term) not in (
            {"raw_value"},
            {"kind", "raw_value"},
        ):
            _fail("invalid_term")
        raw = term["raw_value"]
        kind = term.get("kind", "ANY")
        if (
            not isinstance(raw, str)
            or not raw.strip()
            or "\x00" in raw
            or kind not in (*IDENTIFIER_KINDS, None, "ANY", "number")
            or term.get("kind") == "ANY"
        ):
            _fail("invalid_term")
        out.setdefault(raw, set()).add(
            "any" if kind == "ANY" else "null" if kind is None else kind
        )
    if text is not None and (
        not isinstance(text, str) or not text.strip() or "\x00" in text
    ):
        _fail("invalid_term")
    if not out and text is None:
        _fail("invalid_term")
    # Transparent provisional input safety guard, no truncation.
    raw_json = json.dumps(
        {key: sorted(modes) for key, modes in out.items()},
        ensure_ascii=False,
        sort_keys=True,
    )
    if len(raw_json.encode()) + len((text or "").encode()) > 768 * 1024:
        _fail("too_large")
    return raw_json


def _jsonpath(path, category):
    """Strict JSONPath with guards before *every* accessor, no lax unwrapper."""
    result = "strict $"
    for component in path.split("."):
        key = component.removesuffix("[]")
        result += f' ? (@.type() == "object" && exists(@.{key})).{key}'
        if component.endswith("[]"):
            result += ' ? (@.type() == "array")[*]'
    return result + (
        ' ? (@.type() == "object")'
        if category == "identifier"
        else ' ? (@.type() == "string")'
    )


def _path_table(want_text, want_ids, snapshot=False):
    """The constant allowlist is relational, filtered by FACT type before traversal."""
    paths = []
    if snapshot:
        if want_text:
            paths.extend(("", "text", path) for path in SNAPSHOT_TEXT)
        if want_ids:
            paths.extend(
                (("", "identifier", "identifiers[]"), ("", "number", "number"))
            )
    else:
        for enabled, category, group in (
            (want_text, "text", HISTORY_TEXT),
            (want_ids, "identifier", HISTORY_IDS),
            (want_ids, "number", HISTORY_NUMBERS),
        ):
            if enabled:
                paths.extend(
                    (kind, category, path)
                    for kind, fields in group.items()
                    for path in fields
                )
    return ",".join(
        f"('{kind}','{category}','{path}','{_jsonpath(path, category)}'::jsonpath)"
        for kind, category, path in paths
    )


HISTORICAL_RAW = """CASE WHEN x.category='identifier' THEN v->>'raw_value' ELSE v #>> '{}' END,
 CASE WHEN x.category='identifier' THEN v->>'kind' WHEN x.category='number' THEN 'number' END"""
HISTORICAL_VALID = """(x.category<>'identifier' OR (
 v ? 'kind' AND (v->'kind'='null'::jsonb OR (jsonb_typeof(v->'kind')='string' AND
 v->>'kind' IN ('waybill','memo','vin','plate','garage','inventory','serial')))
 AND jsonb_typeof(v->'raw_value')='string' AND v->>'raw_value' ~ '[^[:space:]]'))"""


def _subject_filter(filters):
    if not isinstance(filters, dict) or set(filters) - CONTEXT_FIELDS:
        _fail()
    conditions = []
    params = []
    for field, value in filters.items():
        if field == "state":
            if value not in (
                "open",
                "completed",
                "cancelled",
                "pending",
                "fulfilled",
                "active",
                "handled",
                "stopped",
            ):
                _fail()
        elif value is None and field == "assignee_id":
            pass
        elif type(value) is not int or not 0 < value < 2**63:
            _fail()
        if field in ("organization_id", "site_id"):
            relation = field.removesuffix("_id")
            conditions.append(f"""((s.kind='document' AND EXISTS(SELECT 1 FROM document_{relation} a WHERE a.document_id=s.id AND a.{field}=%s))
              OR (s.work_id IS NOT NULL AND EXISTS(SELECT 1 FROM work_{relation} a WHERE a.work_id=s.work_id AND a.{field}=%s)))""")
            params.extend((value, value))
        elif field == "assignee_id" and value is None:
            conditions.append("s.work_id IS NOT NULL AND s.assignee_id IS NULL")
        else:
            conditions.append(f"s.{field}=%s")
            params.append(value)
    return " AND ".join(conditions) or "TRUE", params


SUBJECTS = """
SELECT 'work' AS kind,w.id,w.id AS work_id,w.direction_id,w.assignee_id,w.operation_kind_id,NULL::bigint AS document_kind_id,w.state FROM work w
UNION ALL SELECT 'document',d.id,NULL,d.direction_id,NULL,NULL,d.document_kind_id,NULL FROM document d
UNION ALL SELECT 'request',r.id,w.id,w.direction_id,w.assignee_id,w.operation_kind_id,NULL,r.state FROM request r JOIN work w ON w.id=r.work_id
UNION ALL SELECT 'reminder',r.id,w.id,w.direction_id,w.assignee_id,w.operation_kind_id,NULL,r.state FROM reminder r JOIN work w ON w.id=r.work_id
"""
SUBJECTS += "".join(
    f" UNION ALL SELECT '{k}',id,NULL,NULL,NULL,NULL,NULL,NULL FROM {k}"
    for k in KINDS[4:]
)

FACT_SUBJECT = (
    "CASE " + " ".join(f"WHEN f.{k}_id IS NOT NULL THEN '{k}'" for k in KINDS) + " END"
)
FACT_ID = "COALESCE(" + ",".join(f"f.{k}_id" for k in KINDS) + ")"
ERRORS = """EXISTS (SELECT 1 FROM history_reference hr WHERE hr.target_fact_id=f.id
    AND hr.role IN ('corrected_assignment','corrected_assertion','corrected_sufficiency'))"""


def _current_values(want_text, want_ids):
    branches = []
    if want_text:
        for kind, fields in TEXT_FIELDS.items():
            branches += [
                f"SELECT '{kind}' AS kind,id,'text' AS category,'{field}' AS path,{field} AS raw,NULL::text AS identifier_kind,NULL::bigint AS fact_id,'direct_current' AS label FROM {kind}"
                for field in fields
            ]
        for kind in ("work", "document"):
            for field in (
                "direction",
                "operation_kind" if kind == "work" else "document_kind",
            ):
                branches.append(
                    f"SELECT '{kind}',a.id,'text','{field}.label',b.label,NULL,NULL,'direct_current' FROM {kind} a JOIN {field} b ON a.{field}_id=b.id"
                )
            for relation in ("organization", "site"):
                branches.append(
                    f"SELECT '{kind}',a.{kind}_id,'text','{relation}.label',b.label,NULL,NULL,'direct_current' FROM {kind}_{relation} a JOIN {relation} b ON a.{relation}_id=b.id"
                )
    if want_ids:
        for kind in ("work", "document"):
            branches.append(
                f"SELECT '{kind}' AS kind,{kind}_id AS id,'identifier' AS category,'identifier.raw_value' AS path,raw_value AS raw,kind AS identifier_kind,NULL::bigint AS fact_id,'direct_current' AS label FROM {kind}_identifier"
            )
        branches.append(
            "SELECT 'document',id,'number','number',number,'number',NULL,'direct_current' FROM document"
        )
    return branches


def _value_sql(want_text, want_ids):
    branches = _current_values(want_text, want_ids)
    branches.append(f"""SELECT {FACT_SUBJECT}, {FACT_ID}, x.category,x.path,{HISTORICAL_RAW},f.id,
      CASE WHEN {ERRORS} THEN 'historical_erroneous' ELSE 'direct_historical' END
      FROM history_fact f JOIN (VALUES {_path_table(want_text, want_ids)}) x(kind,category,path,jpath) ON x.kind=f.kind
      CROSS JOIN LATERAL jsonb_path_query(f.payload,x.jpath) v WHERE {HISTORICAL_VALID}""")
    branches.append(f"""SELECT 'document',hd.document_id,x.category,'snapshot.'||x.path,{HISTORICAL_RAW},f.id,
      CASE WHEN {ERRORS} THEN 'historical_erroneous' ELSE 'direct_historical' END
      FROM history_document hd JOIN history_fact f ON f.id=hd.fact_id
      CROSS JOIN (VALUES {_path_table(want_text, want_ids, True)}) x(kind,category,path,jpath)
      CROSS JOIN LATERAL jsonb_path_query(hd.snapshot,x.jpath) v WHERE {HISTORICAL_VALID}""")
    return " UNION ALL ".join(branches)


# Edges are explicit current assignment, stored history membership, and child scopes.
# A corrected assignment remains searchable only as a historical erroneous edge.
EDGES = f"""
SELECT 'work' AS sk,work_id AS si,'document' AS tk,document_id AS ti,'related' AS label,NULL::bigint AS fact_id,'assignment' AS path FROM work_document
UNION ALL SELECT {FACT_SUBJECT},{FACT_ID},'document',hd.document_id,
 CASE WHEN {ERRORS} THEN 'historical_erroneous' ELSE 'related_historical' END,f.id,hd.slot
 FROM history_document hd JOIN history_fact f ON f.id=hd.fact_id
UNION ALL SELECT 'request',id,'work',work_id,'related',NULL,'parent' FROM request
UNION ALL SELECT 'reminder',id,'work',work_id,'related',NULL,'parent' FROM reminder
UNION ALL SELECT 'reminder',id,'request',request_id,'related',NULL,'parent' FROM reminder WHERE request_id IS NOT NULL
"""


def _search_sql(want_text, want_ids, mode, condition):
    values = _value_sql(want_text, want_ids)
    relation = (
        ""
        if mode == "direct"
        else """, edge_base AS MATERIALIZED ("""
        + EDGES
        + """),
      edges AS (SELECT * FROM edge_base UNION ALL SELECT tk,ti,sk,si,label,fact_id,path FROM edge_base)"""
    )
    related = (
        ""
        if mode == "direct"
        else """
      UNION ALL SELECT e.tk,e.ti,e.label,e.path,e.fact_id,e.sk,e.si
      FROM edges e JOIN direct d ON (d.kind,d.id)=(e.sk,e.si)
      JOIN subjects s ON (s.kind,s.id)=(e.tk,e.ti)"""
    )
    # Materialize only matching values before the subject join. This prevents a
    # nested-loop plan from rescanning JSONPath expansion per subject; scope is
    # still applied before direct/related hits and no stored projection is added.
    return f"""
WITH params AS MATERIALIZED (SELECT %s::jsonb AS terms, %s::text AS txt),
subjects AS MATERIALIZED (SELECT * FROM ({SUBJECTS}) s WHERE {condition}),
vals(kind,id,category,path,raw,identifier_kind,fact_id,label) AS ({values}),
evaluated AS NOT MATERIALIZED (
 SELECT v.kind,v.id,v.path,v.fact_id,v.label,
   (v.category='text' AND strpos(v.raw COLLATE "C",p.txt)>0) IS TRUE AS text_hit,
   (v.category IN ('identifier','number') AND v.raw ~ '[^[:space:]]' AND (
        (p.terms->v.raw) ? 'any'
        OR (p.terms->v.raw) ? COALESCE(v.identifier_kind,'null')
   )) IS TRUE AS term_hit
 FROM vals v CROSS JOIN params p
 WHERE v.raw IS NOT NULL),
matched_raw AS MATERIALIZED (SELECT * FROM evaluated WHERE text_hit OR term_hit),
matched AS MATERIALIZED (SELECT m.* FROM matched_raw m JOIN subjects s ON (s.kind,s.id)=(m.kind,m.id)),
direct AS MATERIALIZED (SELECT kind,id FROM matched GROUP BY kind,id
 HAVING (NOT %s OR bool_or(text_hit)) AND (NOT %s OR bool_or(term_hit)))
{relation},
hits AS MATERIALIZED (
 SELECT m.kind,m.id,m.label,m.path,m.fact_id,m.kind AS source_kind,m.id AS source_id
 FROM matched m JOIN direct d USING(kind,id) WHERE m.text_hit OR m.term_hit
 {related}),
page AS (SELECT DISTINCT kind,id FROM hits WHERE kind=%s AND (%s::bigint IS NULL OR id<%s)
 ORDER BY id DESC LIMIT %s)
SELECT p.kind,p.id, coalesce(x.explanations,'[]'::jsonb)::text
 FROM page p CROSS JOIN LATERAL (
 SELECT jsonb_agg(to_jsonb(z) ORDER BY z.label,z.path,z.fact_id,z.source_kind,z.source_id) explanations
 FROM (SELECT DISTINCT label,path,fact_id,source_kind,source_id FROM hits h WHERE (h.kind,h.id)=(p.kind,p.id)
 ORDER BY label,path,fact_id,source_kind,source_id LIMIT 11) z
 ) x ORDER BY p.id DESC
"""


def search_activity(
    *,
    actor,
    kind,
    typed_terms=(),
    text=None,
    filters=None,
    mode="related",
    limit=25,
    cursor=None,
    as_of=None,
):
    """Each result kind has an independent cursor. Match explanations are bounded."""
    with access.read_snapshot(actor, "OP-27"):
        if kind not in KINDS or mode not in ("direct", "related"):
            _fail()
        raw = _terms(typed_terms, text)
        if as_of is None:
            as_of = timezone.now()
        if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
            _fail()
        filters = {} if filters is None else filters
        condition, filter_params = _subject_filter(filters)
        digest = hashlib.sha256(
            json.dumps(
                [typed_terms, text, filters, mode, kind, as_of.isoformat()],
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        binding, position = access.page_position(actor, "OP-27", digest, limit, cursor)
        if position is not None and (
            type(position) is not int or not 0 < position < 2**63
        ):
            _fail("invalid_cursor")
        sql = _search_sql(text is not None, bool(typed_terms), mode, condition)
        with connection.cursor() as c:
            c.execute(
                sql,
                [
                    raw,
                    text,
                    *filter_params,
                    text is not None,
                    bool(typed_terms),
                    kind,
                    position,
                    position,
                    limit + 1,
                ],
            )
            rows = c.fetchall()
        out = []
        for result_kind, pk, explanations in rows[:limit]:
            matches = json.loads(explanations)
            out.append(
                {
                    "kind": result_kind,
                    "id": pk,
                    "explanations": matches[:10],
                    "explanations_more": len(matches) > 10,
                }
            )
        more = len(rows) > limit
        return {
            "rows": out,
            "has_more": more,
            "next_cursor": access.next_position(binding, out[-1]["id"])
            if more
            else None,
            "as_of": as_of,
            "grain": kind,
        }
