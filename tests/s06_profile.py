"""B03/B04/B08 and isolated index experiments on actual read paths."""

import hashlib
import json
import math
import os
import statistics
import time
import tracemalloc
from datetime import UTC, date, datetime

import django
import psycopg
from django.db import connection, transaction

django.setup()
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import queries, search
from activity.models import (
    Direction,
    HistoryFact,
    OperationKind,
    Organization,
    Work,
    WorkIdentifier,
)

NOW = datetime(2026, 1, 3, 9, tzinfo=UTC)
actor = get_user_model().objects.create_user(
    username="s06-profile", password="synthetic"
)
actor.user_permissions.add(
    *Permission.objects.filter(
        content_type__app_label="activity",
        content_type__model="work",
        codename__in=("view_work", "read_control"),
    )
)
direction = Direction.objects.create(
    label="profile", code="S06_PROFILE_D", is_active=True
)
operation = OperationKind.objects.create(
    label="profile", code="S06_PROFILE_O", is_active=True
)
root = Work.objects.create(
    direction=direction,
    operation_kind=operation,
    state="open",
    priority="normal",
    description="long history",
)
profiles = []
plans = []
ids = []
keys = []


def seed(start, end):
    works = Work.objects.bulk_create(
        [
            Work(
                direction=direction,
                operation_kind=operation,
                state="open",
                priority="normal",
                due_date=date(2026, 1, 2) if i % 100 == 0 else date(2026, 1, 4),
                description="profile-common",
            )
            for i in range(start, end)
        ],
        batch_size=1000,
    )
    ids.extend([w.pk for w in works])
    keys.extend([f"profile-{i:06d}" for i in range(start, end)])
    WorkIdentifier.objects.bulk_create(
        [
            WorkIdentifier(work=w, kind="waybill", raw_value=f"profile-{i:06d}")
            for i, w in enumerate(works, start)
        ],
        batch_size=1000,
    )
    HistoryFact.objects.bulk_create(
        [
            HistoryFact(
                kind="FACT-01",
                work=w,
                actor=actor,
                actor_label="profile",
                recorded_at=NOW,
                payload={
                    "initial_context": {
                        "identifiers": [
                            {"kind": "waybill", "raw_value": f"profile-{i:06d}"}
                        ],
                        "description": "profile-common",
                    }
                },
            )
            for i, w in enumerate(works, start)
        ],
        batch_size=1000,
    )
    HistoryFact.objects.bulk_create(
        [
            HistoryFact(
                kind="FACT-07",
                work=root,
                actor=actor,
                actor_label="profile",
                recorded_at=NOW,
                payload={"content": f"long history item {i}"},
            )
            for i in range(start, end)
        ],
        batch_size=1000,
    )
    Organization.objects.bulk_create(
        [
            Organization(label=f"profile organization {i}", is_active=True)
            for i in range(start, end)
        ],
        batch_size=1000,
    )


HistoryFact.objects.create(
    kind="FACT-01",
    work=root,
    actor=actor,
    actor_label="profile",
    recorded_at=NOW,
    payload={"initial_context": {"description": "long history"}},
)
# A selectively matching latest lifecycle fact deep in a long other-kind history.
HistoryFact.objects.create(
    kind="FACT-04",
    work=root,
    actor=actor,
    actor_label="profile",
    recorded_at=NOW,
    payload={"performed_date": "2026-01-03", "result_text": "old result"},
)
HistoryFact.objects.create(
    kind="FACT-06",
    work=root,
    actor=actor,
    actor_label="profile",
    recorded_at=NOW,
    payload={"reason": "reopened"},
)


def capture(fn, memory=False):
    captured = []

    def wrapper(execute, sql, params, many, context):
        t = time.perf_counter_ns()
        try:
            return execute(sql, params, many, context)
        finally:
            captured.append((sql, params, (time.perf_counter_ns() - t) / 1e6))

    if memory:
        tracemalloc.start()
    start = time.perf_counter_ns()
    with connection.execute_wrapper(wrapper):
        result = fn()
    elapsed = (time.perf_counter_ns() - start) / 1e6
    peak = tracemalloc.get_traced_memory()[1] if memory else None
    if memory:
        tracemalloc.stop()
    # Auth SELECT uses account table, SET TRANSACTION separately.
    app = [
        (sql, params, ms)
        for sql, params, ms in captured
        if sql.lstrip().upper().startswith(("SELECT", "WITH"))
        and not (
            sql.lstrip().upper().startswith("SELECT")
            and '"accounts_user"' in sql
            and '"auth_permission"' in sql
        )
    ]
    return result, elapsed, peak, app, len(captured)


def explain(sql, params):
    with transaction.atomic(), connection.cursor() as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        c.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
        raw = c.fetchone()[0]
        return json.loads(raw)[0] if isinstance(raw, str) else raw[0]


def check_result(result, expected):
    if expected is not None:
        assert [x["id"] for x in result["rows"]] == expected
    if "rows" in result:
        assert len(result["rows"]) <= 25
        assert all(len(x.get("explanations", [])) <= 10 for x in result["rows"])


def measure(name, fn, expected, scale, ceiling):
    print(f"profile {scale} {name}", file=__import__("sys").stderr, flush=True)
    check_result(fn(), expected)
    samples = []
    sqls = None
    for _ in range(5):
        result, elapsed, peak, app, total = capture(fn, True)
        check_result(result, expected)
        assert len(app) <= ceiling, (name, len(app))
        assert peak < 8 * 1024**2, (name, peak)
        samples.append(
            {
                "elapsed_ms": elapsed,
                "peak_bytes": peak,
                "application_sql": len(app),
                "all_statements": total,
                "sql_ms": [x[2] for x in app],
            }
        )
        sqls = app
    profiles.append(
        {
            "name": name,
            "scale": scale,
            "samples": samples,
            "median_ms": statistics.median(s["elapsed_ms"] for s in samples),
            "p95_nearest_rank_ms": sorted(s["elapsed_ms"] for s in samples)[
                math.ceil(0.95 * len(samples)) - 1
            ],
            "max_peak_bytes": max(s["peak_bytes"] for s in samples),
        }
    )
    if scale == 10000:
        for i, (sql, params, _) in enumerate(sqls):
            plans.append(
                {
                    "name": name,
                    "statement": i,
                    "sql": sql,
                    "params": params,
                    "plan": explain(sql, params),
                }
            )
    return sqls


registry = lambda: queries.read_activity(
    actor=actor, kind="work", as_of=NOW, filters={"direction_id": direction.pk}
)
card = lambda: queries.read_activity(
    actor=actor, kind="work", as_of=NOW, subject_id=root.pk, collection="card"
)
history = lambda: queries.read_activity(
    actor=actor, kind="work", as_of=NOW, subject_id=root.pk, collection="history"
)
selector = lambda: queries.read_activity(
    actor=actor, kind="organization", as_of=NOW, collection="selector"
)
control = lambda: queries.read_control(
    actor=actor,
    metric="work_overdue",
    as_of=NOW,
    filters={"direction_id": direction.pk},
)
assert (
    os.environ["VEQTA_ENV"] == "clean-ci"
    and os.environ["DB_NAME"] == "veqta_clean_ci"
    and os.environ["DB_HOST"] == "127.0.0.1"
)
owner = psycopg.connect(
    host=os.environ["DB_HOST"],
    port=os.environ["DB_PORT"],
    dbname=os.environ["DB_NAME"],
    user="veqta_clean_migrator",
    password=os.environ["VEQTA_INDEX_OWNER_PASSWORD"],
    autocommit=True,
)
for start, end in ((0, 25), (25, 100), (100, 1000), (1000, 10000)):
    seed(start, end)
    for table in ("work", "history_fact", "work_identifier"):
        owner.execute("ANALYZE " + table)
    q_registry = measure("registry", registry, list(reversed(ids))[:25], end, 6)
    q_card = measure("card", card, None, end, 12)
    q_history = measure("history", history, None, end, 4)
    measure("selector", selector, None, end, 5)
    overdue = [pk for i, pk in enumerate(ids) if i % 100 == 0]
    q_control = measure("control", control, list(reversed(overdue))[:25], end, 8)
    assert control()["count"] == len(overdue)
    for count in (1, 20, 200, 2000):
        terms = [{"kind": "waybill", "raw_value": k} for k in keys[: min(count, end)]]
        terms += [
            {"kind": "waybill", "raw_value": f"profile-miss-{i}"}
            for i in range(count - len(terms))
        ]
        expected = list(reversed(ids[: min(count, end)]))[:25]

        def find(terms=terms):
            return search.search_activity(
                actor=actor,
                kind="work",
                typed_terms=terms,
                mode="direct",
                filters={"direction_id": direction.pk},
                as_of=NOW,
            )

        measure(f"search_{count}", find, expected, end, 8)

    def broad():
        return search.search_activity(
            actor=actor,
            kind="work",
            text="profile-common",
            mode="related",
            filters={"direction_id": direction.pk},
            as_of=NOW,
        )

    measure("search_text_related", broad, list(reversed(ids))[:25], end, 8)

# Candidate index only in isolated cluster; no migration or runtime owner privilege.
candidates = []
for name, ddl, fn, statements in (
    (
        "I01",
        "CREATE INDEX s06_exp_i ON history_fact(work_id,kind,id DESC) WHERE work_id IS NOT NULL",
        card,
        q_card,
    ),
    (
        "I17",
        "CREATE INDEX s06_exp_i ON history_fact(work_id,recorded_at DESC,id DESC) WHERE work_id IS NOT NULL",
        history,
        q_history,
    ),
    (
        "I08",
        "CREATE INDEX s06_exp_i ON work(due_date,id) WHERE state='open' AND due_date IS NOT NULL",
        control,
        q_control,
    ),
):
    # Choose the actual query of interest, not a reduced approximation.
    if name == "I01":
        selected = [
            x for x in statements if '"history_fact"' in x[0] and "ORDER BY" in x[0]
        ]
        sql, params, _ = selected[-1]
    elif name == "I17":
        sql, params, _ = statements[-1]
    else:
        sql, params, _ = statements[0]  # authoritative count
    original = fn()
    base_plan = explain(sql, params)
    samples = []

    def timed(sql=sql, params=params):
        with connection.cursor() as c:
            t = time.perf_counter_ns()
            c.execute(sql, params)
            c.fetchall()
            return (time.perf_counter_ns() - t) / 1e6

    for run in range(3):
        baseline = [timed() for _ in range(3)]
        owner.execute(ddl)
        try:
            indexed = [timed() for _ in range(3)]
            actual = fn()
            assert (
                actual.get("rows") == original.get("rows")
                and actual.get("subject") == original.get("subject")
                and actual.get("count") == original.get("count")
                and actual.get("latest_transition") == original.get("latest_transition")
            )
            indexed_plan = explain(sql, params)
            size = owner.execute("SELECT pg_relation_size('s06_exp_i')").fetchone()[0]
        finally:
            owner.execute("DROP INDEX s06_exp_i")
        samples.append({"baseline_ms": baseline, "indexed_ms": indexed})
    candidates.append(
        {
            "id": name,
            "sql": sql,
            "params": params,
            "ddl": ddl,
            "baseline_plan": base_plan,
            "indexed_plan": indexed_plan,
            "index_bytes": size,
            "paired": samples,
            "baseline_median_ms": statistics.median(
                v for r in samples for v in r["baseline_ms"]
            ),
            "indexed_median_ms": statistics.median(
                v for r in samples for v in r["indexed_ms"]
            ),
            "equivalent": True,
            "admitted": False,
        }
    )
assert owner.execute("SELECT to_regclass('s06_exp_i')").fetchone()[0] is None
owner.close()
print(
    json.dumps(
        {
            "profiles": profiles,
            "plans": plans,
            "index_candidates": candidates,
            "no_candidate_index_retained": True,
            "profile_fixture_sha256": hashlib.sha256(
                json.dumps(keys).encode()
            ).hexdigest(),
        },
        default=str,
        indent=2,
    )
)
