"""`cronhub-run <job.json>` - what every generated cron line invokes.

One job, one process, one `.prom` file. The process exits when the job is
done; nothing stays resident. Exit status mirrors the job so `cron` (and
anything reading the log) sees failures.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .. import settings
from ..fsutil import atomic_write_text, remove_quietly
from ..loader import load_file
from ..prom import render_result
from ..runner import run_job


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cronhub-run",
        description="Run a single job file and write its Prometheus metrics.",
    )
    p.add_argument("job_file", help="path to the job's .json file")
    p.add_argument(
        "--textfile-dir",
        default=None,
        help=f"where to write <job_id>.prom (default: {settings.TEXTFILE_DIR})",
    )
    p.add_argument(
        "--branch",
        default=None,
        help="branch label for this job (default: taken from the file's path "
             "under the branches directory)",
    )
    p.add_argument(
        "--jobs-root",
        default=None,
        help="job tree root, used to derive the folder label "
             "(default: the jobs/ dir of the job file's branch)",
    )
    p.add_argument(
        "--stdout",
        action="store_true",
        help="print the metrics instead of writing them (for testing a job locally)",
    )
    p.add_argument("--quiet", action="store_true", help="only log warnings and errors")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("cronhub.run")

    # cron gives a job almost no environment; everything a command needs
    # comes from the root-owned env file.
    settings.load_env_file()

    # The generated cron line always passes --branch; deriving it from the
    # path is the fallback for running a job by hand.
    branch = args.branch or settings.branch_of_path(args.job_file)

    if args.jobs_root:
        jobs_root = Path(args.jobs_root)
    elif branch:
        jobs_root = settings.jobs_dir(branch)
    else:
        # a job file outside the managed tree: folder comes from its parent
        jobs_root = Path(args.job_file).resolve().parent.parent

    if args.textfile_dir:
        textfile_dir = Path(args.textfile_dir)
    elif branch:
        textfile_dir = settings.textfile_dir(branch)
    else:
        textfile_dir = settings.TEXTFILE_DIR

    try:
        spec = load_file(args.job_file, jobs_root)
    except Exception as e:
        log.error("[cronhub] cannot load %s: %s", args.job_file, e)
        return 2

    if not spec.enabled:
        log.info("[cronhub] job %s is disabled, skipping", spec.id)
        remove_quietly(textfile_dir / spec.prom_file)
        return 0

    log.info(
        "[cronhub] START branch=%s job=%s name=%s type=%s",
        branch, spec.id, spec.name, spec.type,
    )
    result = run_job(spec)

    body = render_result(spec, result, branch)

    if args.stdout:
        sys.stdout.write(body or "# metrics_enabled is false for this job\n")
    elif body:
        atomic_write_text(textfile_dir / spec.prom_file, body)
    else:
        # metrics_enabled: false - the job still runs (it may have its own
        # side effects), it just publishes nothing.
        remove_quietly(textfile_dir / spec.prom_file)

    log.info(
        "[cronhub] DONE job=%s ok=%s value=%s duration=%.3fs",
        spec.id,
        result.ok,
        result.value,
        result.duration,
    )

    if result.error:
        log.error("[cronhub] job=%s error: %s", spec.id, result.error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
