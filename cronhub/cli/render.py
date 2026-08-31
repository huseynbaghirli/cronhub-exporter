"""`cronhub-render` - reconciles the machine against every deployed branch.

This is the whole "apply" half of GitOps: read the job tree of each branch
under `/etc/cronhub/branches`, generate `/etc/cron.d/cronhub` from all of
them, and delete the artefacts of jobs that are no longer in git. The
generated crontab is owned entirely by this command - a hand edit on the
server survives exactly until the next sync, which is the point.

Cron lines are written against `<branch>/current/jobs/...`. That path is
stable: `current` is a symlink a deploy swaps atomically, so the file a cron
line names is always a complete tree, and a branch is never checked out in
place underneath a running job.

It fails closed: if any job file is invalid, nothing on the machine is
touched. A broken commit leaves the previous schedule running rather than
wiping it.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path

from .. import settings
from ..fsutil import atomic_write_text
from ..loader import load_dir
from ..model import JobSpec

BANNER = """\
# Managed by cronhub-render - DO NOT EDIT.
# Generated from the deployed branches under /etc/cronhub/branches; every
# change here is overwritten on the next `cronhub-sync`. Edit the JSON files
# in the jobs repo instead.
"""


def _escape_percent(s: str) -> str:
    """In a crontab an unescaped `%` means "end of command, rest is stdin"."""
    return s.replace("%", r"\%")


def prom_name(branch: str, spec: JobSpec) -> str:
    return f"{spec.id}.prom"


def cron_line(spec: JobSpec, branch: str, *, run_bin: str, jobs_root: Path,
              lock_dir: Path, log_dir: Path, user: str, flock_bin: str) -> str:
    # Quoted, because folder names come from the jobs repo and people put
    # spaces in them ("Bank Hesabatlari"). An unquoted path would split into
    # two arguments and the job would fail with a file-not-found nobody can
    # see from the schedule.
    job_file = shlex.quote((jobs_root / spec.source_path).as_posix())
    # Lock and log names carry the branch: two branches on one box may each
    # have an `infra/disk-usage.json`, and they must not share a lock file.
    # The path slug rather than the id, so a job migrated from the old UI
    # gets `AvisSystem.karg.db-job-1.log` and not its uuid.
    lock = shlex.quote((lock_dir / f"{branch}.{spec.path_slug}.lock").as_posix())
    log = shlex.quote((log_dir / f"{branch}.{spec.path_slug}.log").as_posix())

    # flock -n: if the previous run is still going, skip this tick instead of
    # stacking a second copy on top of it (APScheduler's max_instances=1).
    #
    # --branch is passed explicitly rather than worked out at run time: the
    # release directory has no .git to interrogate, and a label the schedule
    # states outright cannot drift from the one the exporter reports.
    command = (
        f"{flock_bin} -n {lock} {run_bin} --branch {shlex.quote(branch)} "
        f"{job_file} >> {log} 2>&1"
    )
    return f"{spec.cron} {user} {_escape_percent(command)}"


def render_crontab(
    per_branch: list[tuple[str, Path, list[JobSpec]]],
    *,
    run_bin: str | None = None,
    lock_dir: Path | None = None,
    log_dir: Path | None = None,
    user: str | None = None,
    flock_bin: str | None = None,
) -> str:
    """`per_branch` is (branch, jobs_root, specs) for every deployed branch."""
    run_bin = run_bin or settings.RUN_BIN
    lock_dir = Path(lock_dir or settings.LOCK_DIR)
    log_dir = Path(log_dir or settings.LOG_DIR)
    user = user or settings.RUN_USER
    flock_bin = flock_bin or settings.FLOCK_BIN

    out = [BANNER]
    out.append("SHELL=/bin/bash")
    out.append("PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    # Without this, cron mails every job's output to root on every tick.
    out.append('MAILTO=""')
    out.append("")

    for branch, jobs_root, specs in sorted(per_branch, key=lambda x: x[0]):
        # cron runs with its own working directory, so every path in the
        # generated file has to be absolute - a relative jobs root would
        # otherwise produce a crontab that silently never finds its files.
        #
        # abspath, not resolve: symlinks must survive. `current` is the whole
        # mechanism, and a resolved path would name one release instead.
        jobs_root = Path(os.path.abspath(jobs_root))
        out.append(f"# ===== branch: {branch} " + "=" * max(0, 50 - len(branch)))
        out.append("")
        # stable ordering keeps the generated file diffable across syncs
        for spec in sorted(specs, key=lambda j: (j.folder, j.name.lower(), j.id)):
            out.append(_escape_percent(f"# {branch}/{spec.source_path}  ->  {spec.name}"))
            if spec.description:
                out.append(_escape_percent(f"#   {spec.description}"))
            # CRON_TZ carries over to every entry after it, so it is written
            # before each job rather than only when it changes: jobs are
            # ordered by folder, which interleaves timezones, and a job
            # silently inheriting the previous one's timezone would run at
            # the wrong hour.
            out.append(f"CRON_TZ={spec.timezone}")
            out.append(
                cron_line(
                    spec, branch,
                    run_bin=run_bin, jobs_root=jobs_root, lock_dir=lock_dir,
                    log_dir=log_dir, user=user, flock_bin=flock_bin,
                )
            )
            out.append("")

    # cron ignores a crontab whose last line has no newline
    return "\n".join(out).rstrip("\n") + "\n"


def stale_prom_files(
    per_branch: list[tuple[str, Path, list[JobSpec]]], textfile_root: Path
) -> list[Path]:
    """`.prom` files with no matching job in git.

    Deleting a job from the repo has to delete its series too, otherwise the
    last value it ever produced would sit in Prometheus forever and the
    dashboard would keep a panel for a job that no longer exists. A branch
    removed from the machine takes its whole directory with it.
    """
    if not textfile_root.is_dir():
        return []

    live: dict[str, set[str]] = {}
    for branch, _root, specs in per_branch:
        live[branch] = {
            s.prom_file for s in specs if s.enabled and s.metrics_enabled
        }

    stale: list[Path] = []
    for entry in sorted(textfile_root.iterdir()):
        if entry.is_file():
            # `_`-prefixed files belong to the tooling, not to a job
            # (`_sync.prom` is written by cronhub-sync)
            if not entry.name.startswith("_") and entry.suffix == ".prom":
                stale.append(entry)
            continue
        if not entry.is_dir():
            continue
        if entry.name not in live:
            # a branch that is no longer deployed here
            stale.extend(sorted(entry.glob("*.prom")))
            continue
        stale.extend(
            sorted(
                p for p in entry.glob("*.prom")
                if not p.name.startswith("_") and p.name not in live[entry.name]
            )
        )
    return stale


def load_all_branches(
    branches_dir: Path | None = None,
) -> tuple[list[tuple[str, Path, list[JobSpec]]], list[str]]:
    """Loads every deployed branch. Returns (per_branch, errors)."""
    branches_dir = Path(branches_dir or settings.BRANCHES_DIR)
    per_branch: list[tuple[str, Path, list[JobSpec]]] = []
    errors: list[str] = []

    if not branches_dir.is_dir():
        return per_branch, [f"branches directory not found: {branches_dir}"]

    found = False
    for entry in sorted(branches_dir.iterdir()):
        if not entry.is_dir():
            continue
        jobs_root = entry / settings.CURRENT_LINK / settings.JOBS_SUBDIR
        if not jobs_root.is_dir():
            # a branch directory that has never had a successful deploy
            continue
        found = True
        result = load_dir(jobs_root)
        if result.errors:
            errors.extend(f"{entry.name}: {e}" for e in result.errors)
            continue
        # Deliberately NOT resolved: reading through the `current` symlink is
        # what makes the path in the crontab stable. Resolving it here would
        # bake `releases/<sha>` into every cron line, pinning the schedule to
        # one release and undoing the whole point of the swap.
        per_branch.append((entry.name, jobs_root, result.jobs))

    if not found and not errors:
        errors.append(f"no deployed branches under {branches_dir}")
    return per_branch, errors


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cronhub-render",
        description="Generate the system crontab from every deployed branch.",
    )
    p.add_argument(
        "--branches-dir",
        default=None,
        help=f"default: {settings.BRANCHES_DIR}",
    )
    # CI has a repo checkout, not a deployed tree, so it renders one branch
    # straight from `jobs/` to prove the crontab comes out.
    p.add_argument(
        "--jobs-dir",
        default=None,
        help="render a single job tree instead of the deployed branches "
             "(for validating a repo checkout in CI); requires --branch",
    )
    p.add_argument(
        "--branch",
        default=None,
        help="branch name to use with --jobs-dir",
    )
    p.add_argument("--cron-file", default=None, help=f"default: {settings.CRON_FILE}")
    p.add_argument("--textfile-dir", default=None, help=f"default: {settings.TEXTFILE_DIR}")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be written and pruned, change nothing",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="exit 3 if the machine is out of sync with git (changes nothing)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    branches_dir = Path(args.branches_dir) if args.branches_dir else settings.BRANCHES_DIR
    cron_file = Path(args.cron_file) if args.cron_file else settings.CRON_FILE
    textfile_root = Path(args.textfile_dir) if args.textfile_dir else settings.TEXTFILE_DIR

    if args.jobs_dir:
        if not args.branch:
            print("cronhub-render: --jobs-dir requires --branch", file=sys.stderr)
            return 2
        if not (args.dry_run or args.check):
            print(
                "cronhub-render: --jobs-dir is for validating a checkout; "
                "use it with --dry-run or --check",
                file=sys.stderr,
            )
            return 2
        jobs_root = Path(args.jobs_dir).resolve()
        result = load_dir(jobs_root)
        if result.errors:
            print(f"cronhub-render: {len(result.errors)} problem(s):", file=sys.stderr)
            for e in result.errors:
                print(f"  - {e}", file=sys.stderr)
            return 1
        content = render_crontab([(args.branch, jobs_root, result.enabled_jobs)])
        print(f"# {len(result.enabled_jobs)} enabled job(s) on branch {args.branch}")
        if args.dry_run:
            print(content)
        return 0

    per_branch, errors = load_all_branches(branches_dir)
    if errors:
        print(f"cronhub-render: refusing to apply, {len(errors)} problem(s):", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    enabled_per_branch = [
        (b, root, [s for s in specs if s.enabled]) for b, root, specs in per_branch
    ]
    total = sum(len(s) for _, _, s in enabled_per_branch)
    disabled = sum(len(s) for _, _, s in per_branch) - total

    content = render_crontab(enabled_per_branch)

    try:
        existing = cron_file.read_text(encoding="utf-8")
    except OSError:
        existing = None

    stale = stale_prom_files(per_branch, textfile_root)
    changed = (existing != content) or bool(stale)

    branch_names = ", ".join(b for b, _, _ in per_branch) or "<none>"

    if args.dry_run or args.check:
        print(f"# {total} enabled job(s), {disabled} disabled, across: {branch_names}")
        if args.dry_run:
            print(content)
        for p in stale:
            print(f"# would remove stale metrics file: {p}")
        if args.check:
            print("out of sync" if changed else "in sync")
            return 3 if changed else 0
        return 0

    if existing != content:
        # 0644 root:root - cron silently ignores a group/world-writable
        # file in /etc/cron.d.
        atomic_write_text(cron_file, content, mode=0o644)
        print(
            f"cronhub-render: wrote {cron_file} "
            f"({total} job(s), {disabled} disabled, branches: {branch_names})"
        )
    else:
        print(f"cronhub-render: {cron_file} already up to date ({total} job(s))")

    for p in stale:
        try:
            p.unlink()
            print(f"cronhub-render: pruned stale metrics file {p.parent.name}/{p.name}")
        except OSError as e:
            print(f"cronhub-render: could not prune {p}: {e}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
