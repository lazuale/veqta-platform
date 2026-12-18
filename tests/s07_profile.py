"""Warm full HTTP latency, response bytes, SQL and Python allocations."""

import http.cookiejar
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import django
import psycopg
from django.conf import settings
from django.utils import timezone

django.setup()
from django.contrib.auth import get_user_model

from activity.models import Direction, HistoryFact, OperationKind, Work, WorkIdentifier

actor = get_user_model().objects.get(username="s07-owner")
direction = Direction.objects.create(
    code="S07_PROFILE_D", label="S07 profile direction", is_active=True
)
operation = OperationKind.objects.create(
    code="S07_PROFILE_O", label="S07 profile kind", is_active=True
)
now = timezone.now()
root = Work.objects.create(
    direction=direction,
    operation_kind=operation,
    state="open",
    priority="normal",
    description="S07 long card",
)
HistoryFact.objects.create(
    kind="FACT-01",
    work=root,
    actor=actor,
    actor_label="S07",
    recorded_at=now,
    payload={"initial_context": {"description": "S07 long card"}},
)
e = Path(os.environ["VEQTA_EVIDENCE"]).resolve()
log = e / "s07-http-server.jsonl"
server = subprocess.Popen(
    [sys.executable, "-m", "tests.s07_server", "--evidence", str(log)],
    stdout=subprocess.PIPE,
    text=True,
)
base = server.stdout.readline().strip()
assert base.startswith("http://127.0.0.1:")
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
samples = []
ids = []
keys = []


def call(path, data=None):
    if data is not None:
        data = {
            **data,
            "csrfmiddlewaretoken": next(
                c.value for c in jar if c.name == settings.CSRF_COOKIE_NAME
            ),
        }
        payload = urllib.parse.urlencode(data).encode()
    else:
        payload = None
    start = time.perf_counter_ns()
    with opener.open(base + path, data=payload, timeout=30) as resp:
        body = resp.read()
        assert resp.status == 200, path
    return body, (time.perf_counter_ns() - start) / 1e6, len(payload or b"")


def seed(start, end):
    works = Work.objects.bulk_create(
        [
            Work(
                direction=direction,
                operation_kind=operation,
                state="open",
                priority="normal",
                description="S07 HTTP work",
                due_date=timezone.localdate(),
            )
            for _ in range(start, end)
        ],
        batch_size=1000,
    )
    ids.extend(w.pk for w in works)
    batch = [f"s07-http-{i:06d}" for i in range(start, end)]
    keys.extend(batch)
    WorkIdentifier.objects.bulk_create(
        [
            WorkIdentifier(work=w, kind="waybill", raw_value=k)
            for w, k in zip(works, batch)
        ],
        batch_size=1000,
    )
    HistoryFact.objects.bulk_create(
        [
            HistoryFact(
                kind="FACT-01",
                work=w,
                actor=actor,
                actor_label="S07",
                recorded_at=now,
                payload={
                    "initial_context": {
                        "description": "S07 HTTP work",
                        "identifiers": [{"kind": "waybill", "raw_value": k}],
                    }
                },
            )
            for w, k in zip(works, batch)
        ],
        batch_size=1000,
    )
    HistoryFact.objects.bulk_create(
        [
            HistoryFact(
                kind="FACT-07",
                work=root,
                actor=actor,
                actor_label="S07",
                recorded_at=now,
                payload={"content": f"S07 history {i}"},
            )
            for i in range(start, end)
        ],
        batch_size=1000,
    )


def last():
    for _ in range(50):
        lines = log.read_text().splitlines()
        if lines:
            return json.loads(lines[-1])
        time.sleep(0.01)
    raise RuntimeError("missing server instrumentation")


def measure(name, scale, path, data=None):
    call(path, data)
    result = []
    for _ in range(5):
        body, elapsed, request_bytes = call(path, data)
        # server closes response and writes instrumentation before next request.
        time.sleep(0.03)
        record = last()
        assert record["path"] == urllib.parse.urlparse(path).path
        assert record["status"].startswith("200")
        assert b'id="main"' in body
        assert len(body) <= (768 * 1024 if name.startswith("search") else 256 * 1024)
        assert request_bytes <= 768 * 1024
        assert record["peak_bytes"] <= 8 * 1024**2
        result.append(
            {
                **record,
                "http_ms": elapsed,
                "response_bytes": len(body),
                "request_bytes": request_bytes,
            }
        )
    ceiling = (
        1500 if name == "search_2000" else 750 if name.startswith("search") else 500
    )
    p95 = max(x["http_ms"] for x in result)
    assert p95 <= ceiling, (name, scale, p95)
    assert max(x["application_sql"] for x in result) <= (
        {"registry": 6, "card": 12, "history": 4, "selector": 5, "control": 8}.get(
            name, 8
        )
    )
    samples.append(
        {
            "name": name,
            "scale": scale,
            "samples": result,
            "median_ms": statistics.median(x["http_ms"] for x in result),
            "p95_nearest_rank_ms": p95,
            "max_peak_bytes": max(x["peak_bytes"] for x in result),
            "max_response_bytes": max(x["response_bytes"] for x in result),
        }
    )


try:
    call("/activity/login/")
    call(
        "/activity/login/",
        {"username": "s07-owner", "password": "synthetic-s07-password"},
    )
    for start, end in ((0, 25), (25, 100), (100, 1000), (1000, 10000)):
        seed(start, end)
        with psycopg.connect(
            host=os.environ["DB_HOST"],
            port=os.environ["DB_PORT"],
            dbname=os.environ["DB_NAME"],
            user="veqta_clean_migrator",
            password=os.environ["VEQTA_INDEX_OWNER_PASSWORD"],
            autocommit=True,
        ) as db:
            for table in ("work", "history_fact", "work_identifier", "organization"):
                db.execute("ANALYZE " + table)
        prefix = "/activity/"
        filt = f"direction_id={direction.pk}"
        measure("registry", end, prefix + "registry/work/?" + filt)
        measure("card", end, prefix + f"card/work/{root.pk}/")
        measure("history", end, prefix + f"card/work/{root.pk}/history/")
        measure("selector", end, prefix + "catalog/organization/")
        measure("control", end, prefix + "control/work/?metric=work_today&" + filt)
        for count in (1, 20, 200, 2000):
            terms = keys[: min(count, end)] + [
                f"miss-{i}" for i in range(max(0, count - end))
            ]
            measure(
                f"search_{count}",
                end,
                prefix + "search/work/",
                {
                    "direction_id": direction.pk,
                    "typed_terms": "\n".join("waybill:" + k for k in terms),
                    "mode": "direct",
                },
            )
        measure(
            "search_text_related",
            end,
            prefix + "search/work/",
            {"direction_id": direction.pk, "text": "S07 HTTP work", "mode": "related"},
        )
    for name in {s["name"] for s in samples}:
        pair = [s for s in samples if s["name"] == name]
        for level in pair[1:]:
            assert level["max_peak_bytes"] - pair[0]["max_peak_bytes"] <= 2 * 1024**2
            assert {x["application_sql"] for x in pair[0]["samples"]} == {
                x["application_sql"] for x in level["samples"]
            }, name
    print(
        json.dumps(
            {
                "profiles": samples,
                "samples": len(samples) * 5,
                "http": "actual loopback WSGI with login cookie and templates",
                "p95": "nearest rank n=5 max",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
finally:
    server.terminate()
    server.wait(timeout=10)
