"""Descriptive B12 measurements on bounded streams and an isolated resource."""

import hashlib
import json
import math
import statistics
import tempfile
import time
import tracemalloc
from pathlib import Path

import django

django.setup()

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import attempts, documents, storage, work
from activity.models import Direction, Document, DocumentKind, OperationKind

actor = get_user_model().objects.create_user(
    username="s05-profile", password="synthetic"
)
actor.user_permissions.add(
    *Permission.objects.filter(
        content_type__app_label="activity",
        content_type__model="work",
        codename__in=("view_work", "participate_activity"),
    )
)
direction = Direction.objects.create(
    label="profile", code="S05_PROFILE_D", is_active=True
)
kind = DocumentKind.objects.create(
    label="profile", code="S05_PROFILE_K", is_active=True
)
operation = OperationKind.objects.create(
    label="profile", code="S05_PROFILE_O", is_active=True
)
w = work.register_work(
    actor,
    {"direction": direction.pk, "operation": operation.pk, "context_note": "profile"},
    attempt=attempts.issue_attempt(actor.pk, "OP-01", {"kind": "creation"}),
)["subject"]["id"]
context = {"direction": direction.pk, "document_kind": kind.pk}
samples = []
for size, count in ((4096, 20), (1024**2, 3), (64 * 1024**2, 3)):
    with (
        tempfile.TemporaryDirectory(prefix="veqta-s05-profile-") as directory,
        tempfile.TemporaryFile() as ingress,
    ):
        digest = hashlib.sha256()
        for start in range(0, size, 1024**2):
            chunk = b"x" * min(1024**2, size - start)
            ingress.write(chunk)
            digest.update(chunk)
        resource = storage.LocalStorage(Path(directory))
        times, peaks = [], []
        for _ in range(count):
            attempt = attempts.issue_attempt(actor.pk, "OP-09", {"work_id": w})
            expected = documents.expected_registration(actor, w)
            tracemalloc.start()
            start = time.perf_counter_ns()
            result = documents.register_original(
                actor,
                w,
                documents.Upload("sample.bin", size, digest.hexdigest(), ingress),
                context,
                "material",
                attempt=attempt,
                expected=expected,
                resource=resource,
            )
            times.append((time.perf_counter_ns() - start) / 1e6)
            peaks.append(tracemalloc.get_traced_memory()[1])
            tracemalloc.stop()
            document = Document.objects.get(pk=result["subject"]["id"])
            with (Path(directory) / document.relative_path).open("rb") as stream:
                assert storage.measure(stream) == (size, digest.hexdigest())
        ordered = sorted(times)
        samples.append(
            {
                "size_bytes": size,
                "n": count,
                "ms": times,
                "peak_alloc_bytes": peaks,
                "median_ms": statistics.median(times),
                "p95_nearest_rank_ms": ordered[math.ceil(0.95 * count) - 1],
                "median_mib_s": size / 1024**2 / (statistics.median(times) / 1000),
            }
        )
print(
    json.dumps(
        {
            "profile": "B12 descriptive subset, local only, instrumented end-to-end including DB",
            "samples": samples,
        },
        indent=2,
    )
)
