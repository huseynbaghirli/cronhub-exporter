"""`cronhub-validate [jobs-dir]` - the CI gate for the config repo.

Runs on every merge request, before anything reaches a server. Reports every
problem in the tree in one pass rather than stopping at the first, so a
contributor fixes their whole file in one round trip.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .. import settings
from ..loader import load_dir
from ..model import JobSpec


def _interval_seconds(cron: str) -> int | None:
    """Rough lower bound on the gap between two runs.

    Only the easy, common shapes are recognised - this exists to catch
    "timeout is longer than the schedule", not to reimplement cron.
    """
    parts = cron.split()
    if len(parts) != 5:
        return None
    minute, hour = parts[0], parts[1]
    if minute == "*":
        return 60
    m = re.fullmatch(r"\*/(\d+)", minute)
    if m:
        return int(m.group(1)) * 60
    if hour == "*":
        return 3600
    m = re.fullmatch(r"\*/(\d+)", hour)
    if m:
        return int(m.group(1)) * 3600
    return None


def warnings_for(spec: JobSpec) -> list[str]:
    out: list[str] = []

    # Only nagged about when the file chose the timeout: the defaults
    # (3600s / 60s) are longer than most schedules, and warning on every
    # single job would train people to ignore the output.
    interval = _interval_seconds(spec.cron)
    if spec.timeout_explicit and interval is not None and spec.timeout > interval:
        out.append(
            f"timeout ({spec.timeout}s) is longer than the schedule interval "
            f"(~{interval}s); if a run overruns, the next ticks are skipped by the lock"
        )

    if not spec.metrics_enabled:
        if spec.threshold_red is not None or spec.threshold_yellow is not None:
            out.append("thresholds are set but metrics_enabled is false, so nothing is exported")
        else:
            out.append("metrics_enabled is false: this job runs but exports no metrics")

    if not spec.enabled:
        out.append("enabled is false: no cron entry will be generated")

    if spec.type == "shell":
        # Secrets belong in /etc/cronhub/cronhub.env on the server, never in
        # a file that lives in git.
        #
        # A variable reference is the correct form, not a finding:
        # `PGPASSWORD="$PG_PW"` reads from the env file, which is the whole
        # point. Only a literal value is flagged.
        for m in re.finditer(
            r"(password|passwd|secret|token|api[_-]?key)\s*=\s*(?P<value>\S+)",
            spec.command, re.I,
        ):
            value = m.group("value").strip("\"'")
            if value.startswith("$"):
                continue
            out.append(
                "command looks like it contains an inline credential - "
                "put it in the server env file and reference it as \"$VAR\""
            )
            break

        # A password inside a connection URL, e.g. postgresql://u:pw@host/db
        for m in re.finditer(r"://[^/\s:]+:(?P<value>[^/\s@]+)@", spec.command):
            if m.group("value").startswith("$"):
                continue
            out.append("command has a password inside a connection URL - use the server env file")
            break

    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cronhub-validate",
        description="Validate every job file in a config repo.",
    )
    p.add_argument(
        "jobs_dir",
        nargs="?",
        default=None,
        help="job tree to validate (default: jobs)",
    )
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument(
        "--strict",
        action="store_true",
        help="treat warnings as failures",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    jobs_root = Path(args.jobs_dir or "jobs")

    result = load_dir(jobs_root)
    warns: list[tuple[str, str]] = []
    for spec in result.jobs:
        for w in warnings_for(spec):
            warns.append((spec.source_path, w))

    if args.json:
        print(json.dumps({
            "ok": result.ok and (not warns or not args.strict),
            "jobs": [
                {
                    "id": j.id, "name": j.name, "folder": j.folder,
                    "cron": j.cron, "type": j.type, "enabled": j.enabled,
                    "file": j.source_path,
                }
                for j in result.jobs
            ],
            "errors": result.errors,
            "warnings": [{"file": f, "message": m} for f, m in warns],
        }, indent=2, ensure_ascii=False))
        return 0 if result.ok and (not warns or not args.strict) else 1

    for path, message in warns:
        print(f"warning: {path}: {message}")

    if result.errors:
        print(f"\ncronhub-validate: {len(result.errors)} error(s) in {jobs_root}:", file=sys.stderr)
        for e in result.errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    enabled = len(result.enabled_jobs)
    folders = sorted({j.folder or "<root>" for j in result.jobs})
    print(
        f"\ncronhub-validate: OK - {len(result.jobs)} job(s) "
        f"({enabled} enabled) across {len(folders)} folder(s): {', '.join(folders)}"
    )
    if warns and args.strict:
        print(f"cronhub-validate: {len(warns)} warning(s), --strict is on", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
