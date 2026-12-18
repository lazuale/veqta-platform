"""Loopback-only WSGI test server with exact per-request instrumentation."""

import argparse
import json
import time
import tracemalloc
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

import django
from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.core.wsgi import get_wsgi_application
from django.db import connection

parser = argparse.ArgumentParser()
parser.add_argument("--evidence", required=True)
args = parser.parse_args()
django.setup()
app = StaticFilesHandler(get_wsgi_application())
log = Path(args.evidence)


def instrument(env, start_response):
    statements = []

    def wrapper(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    status = []

    def start(value, headers, exc_info=None):
        status.append(value)
        return start_response(value, headers, exc_info)

    start_time = time.perf_counter_ns()
    tracemalloc.start()
    try:
        with connection.execute_wrapper(wrapper):
            response = app(env, start)
            try:
                yield from response
            finally:
                if hasattr(response, "close"):
                    response.close()
    finally:
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        row = {
            "path": env["PATH_INFO"],
            "method": env["REQUEST_METHOD"],
            "status": status[0] if status else "unknown",
            "server_ms": (time.perf_counter_ns() - start_time) / 1e6,
            "peak_bytes": peak,
            "total_statements": len(statements),
            "application_sql": sum(
                not (
                    s.lstrip().startswith("SET TRANSACTION")
                    or '"django_session"' in s
                    or '"accounts_user"' in s
                )
                for s in statements
            ),
        }
        with log.open("a") as out:
            out.write(json.dumps(row) + "\n")


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


with make_server("127.0.0.1", 0, instrument, handler_class=Quiet) as server:
    print(f"http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()
