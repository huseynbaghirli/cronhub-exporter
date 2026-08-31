"""`cronhub-exporter` - serves /metrics.

A tiny, resident HTTP server that does no scheduling and runs no jobs. It
reads the job tree of every deployed branch (to know what *should* exist) and
concatenates the `.prom` files the runs left behind (to know what *did*
happen).

Git stays the source of truth at scrape time too: a `.prom` file whose job is
no longer in the tree is not served, even if `cronhub-render` has not pruned
it yet. Nothing can be exposed that is not committed.

If node_exporter is already running on the box, point its
`--collector.textfile.directory` at the same directory and skip this server
entirely - the files are ordinary textfile-collector input. You lose
`cronhub_job_info` / `cronhub_job_enabled` that way, since those come from the
job tree rather than from a run.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import settings
from ..cli.render import load_all_branches
from ..model import JobSpec
from ..prom import HEADER, render_info

log = logging.getLogger("cronhub.exporter")

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class MetricsBuilder:
    """Builds the exposition, keeping the last good config in memory.

    A scrape landing in the middle of a deploy must not blank out every
    series, so a failed load keeps serving the previous job list and reports
    the failure as a metric instead.
    """

    def __init__(self, branches_dir: Path, textfile_root: Path):
        self.branches_dir = branches_dir
        self.textfile_root = textfile_root
        self._lock = threading.Lock()
        self._last_good: list[tuple[str, Path, list[JobSpec]]] | None = None

    def _load(self) -> tuple[list[tuple[str, Path, list[JobSpec]]], int]:
        per_branch, errors = load_all_branches(self.branches_dir)
        with self._lock:
            if errors:
                if self._last_good is not None:
                    return self._last_good, len(errors)
                return per_branch, len(errors)
            self._last_good = per_branch
            return per_branch, 0

    def build(self) -> str:
        started = time.time()
        per_branch, error_count = self._load()

        total = sum(len(specs) for _, _, specs in per_branch)

        parts: list[str] = [HEADER]
        parts.append("cronhub_up 1")
        parts.append(f"cronhub_config_jobs_total {total}")
        parts.append(f"cronhub_config_load_errors {error_count}")
        parts.append(f"cronhub_branches_total {len(per_branch)}")

        for branch, _root, specs in per_branch:
            for spec in specs:
                parts.append(render_info(spec, branch))

        for branch, _root, specs in per_branch:
            textfile_dir = self.textfile_root / branch
            for spec in specs:
                if not spec.enabled or not spec.metrics_enabled:
                    continue
                try:
                    body = (textfile_dir / spec.prom_file).read_text(
                        encoding="utf-8"
                    ).strip()
                except OSError:
                    # never run yet, or the run failed before writing - the
                    # job_info series above is what makes that visible
                    continue
                if body:
                    parts.append(body)

        # Deploy state, written by cronhub-sync rather than by a job - it is
        # what tells you the box is actually running the commits you think it
        # is, which is the one thing GitOps has to be able to prove.
        try:
            sync = (self.textfile_root / "_sync.prom").read_text(encoding="utf-8").strip()
            if sync:
                parts.append(sync)
        except OSError:
            pass

        parts.append(f"cronhub_scrape_duration_seconds {time.time() - started}")
        return "\n".join(parts) + "\n"

    def jobs_json(self) -> str:
        per_branch, _ = self._load()
        return json.dumps(
            {
                "branches": [
                    {
                        "branch": branch,
                        "path": str(settings.BRANCHES_DIR / branch / settings.CURRENT_LINK),
                        "jobs": [
                            {
                                "id": j.id, "name": j.name, "folder": j.folder,
                                "cron": j.cron, "timezone": j.timezone,
                                "type": j.type, "enabled": j.enabled,
                                "metrics_enabled": j.metrics_enabled,
                                "timeout": j.timeout, "labels": j.labels,
                                "file": j.source_path,
                            }
                            for j in specs
                        ],
                    }
                    for branch, _root, specs in per_branch
                ]
            },
            indent=2,
            ensure_ascii=False,
        )


def make_handler(builder: MetricsBuilder):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cronhub-exporter"
        protocol_version = "HTTP/1.1"

        def _respond(self, code: int, body: str, content_type: str = "text/plain; charset=utf-8"):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802 - stdlib naming
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/metrics":
                try:
                    self._respond(200, builder.build(), CONTENT_TYPE)
                except Exception as e:  # never let one bad file kill the scrape
                    log.exception("failed to build metrics")
                    self._respond(500, f"# error building metrics: {e}\n", CONTENT_TYPE)
            elif path == "/healthz":
                self._respond(200, "ok\n")
            elif path == "/jobs":
                self._respond(200, builder.jobs_json(), "application/json; charset=utf-8")
            elif path == "/":
                self._respond(
                    200,
                    "cronhub-exporter\n\n"
                    "  /metrics   Prometheus exposition\n"
                    "  /jobs      jobs currently deployed, by branch (read-only)\n"
                    "  /healthz   liveness\n\n"
                    "Jobs are defined in the jobs repo and applied by cronhub-sync;\n"
                    "there is nothing to change here.\n",
                )
            else:
                self._respond(404, "not found\n")

        def log_message(self, fmt, *fmt_args):
            log.debug("%s - %s", self.address_string(), fmt % fmt_args)

    return Handler


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cronhub-exporter",
        description="Serve cronhub job metrics over HTTP.",
    )
    p.add_argument("--branches-dir", default=None, help=f"default: {settings.BRANCHES_DIR}")
    p.add_argument("--textfile-dir", default=None, help=f"default: {settings.TEXTFILE_DIR}")
    p.add_argument("--host", default=None, help=f"default: {settings.LISTEN_HOST}")
    p.add_argument("--port", type=int, default=None, help=f"default: {settings.LISTEN_PORT}")
    p.add_argument(
        "--once",
        action="store_true",
        help="print one exposition to stdout and exit (for testing)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    branches_dir = Path(args.branches_dir) if args.branches_dir else settings.BRANCHES_DIR
    textfile_root = Path(args.textfile_dir) if args.textfile_dir else settings.TEXTFILE_DIR
    builder = MetricsBuilder(branches_dir, textfile_root)

    if args.once:
        sys.stdout.write(builder.build())
        return 0

    host = args.host or settings.LISTEN_HOST
    port = args.port or settings.LISTEN_PORT

    httpd = ThreadingHTTPServer((host, port), make_handler(builder))
    httpd.daemon_threads = True
    log.info(
        "cronhub-exporter listening on %s:%s (branches=%s textfiles=%s)",
        host, port, branches_dir, textfile_root,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
