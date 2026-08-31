"""Loads the job tree from the config repo.

Layout (the folder name is what shows up as the `folder` label, exactly like
the old UI's folders did):

    jobs/
      billing/
        active-subscriptions.json
        failed-payments.json
      infra/
        disk-usage.json

A file directly under `jobs/` gets an empty folder label. Nested folders are
joined with `/`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .model import JobSpec, spec_from_dict


@dataclass
class LoadResult:
    jobs: list[JobSpec] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def enabled_jobs(self) -> list[JobSpec]:
        return [j for j in self.jobs if j.enabled]


def _iter_job_files(root: Path):
    for path in sorted(root.rglob("*.json")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        # skip dotted/underscored dirs and files (.git, _template.json, ...)
        if any(p.startswith((".", "_")) for p in rel_parts):
            continue
        yield path


def load_dir(root: str | Path) -> LoadResult:
    """Reads every job file under `root`. Collects errors instead of raising
    so CI can report all of them in one run."""
    root = Path(root)
    result = LoadResult()

    if not root.is_dir():
        result.errors.append(f"jobs directory not found: {root}")
        return result

    by_id: dict[str, str] = {}
    by_folder_name: dict[tuple[str, str], str] = {}

    for path in _iter_job_files(root):
        rel = path.relative_to(root)
        folder = rel.parent.as_posix()
        if folder == ".":
            folder = ""
        display = rel.as_posix()

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            result.errors.append(f"{display}: invalid JSON ({e})")
            continue
        except OSError as e:
            result.errors.append(f"{display}: cannot read ({e})")
            continue

        spec, errors = spec_from_dict(raw, folder, path.stem, source_path=display)
        if errors:
            result.errors.extend(f"{display}: {e}" for e in errors)
            continue

        # Two jobs sharing an id would overwrite each other's .prom file and
        # collapse into one Grafana series - always a mistake, never intent.
        if spec.id in by_id:
            result.errors.append(
                f"{display}: duplicate job id {spec.id!r} (already used by {by_id[spec.id]})"
            )
            continue
        by_id[spec.id] = display

        key = (spec.folder, spec.name.strip().lower())
        if key in by_folder_name:
            result.errors.append(
                f"{display}: duplicate job name {spec.name!r} in folder "
                f"{spec.folder or '<root>'!r} (already used by {by_folder_name[key]})"
            )
            continue
        by_folder_name[key] = display

        result.jobs.append(spec)

    if not result.jobs and not result.errors:
        result.errors.append(f"no job files found under {root}")

    return result


def load_file(path: str | Path, jobs_root: str | Path | None = None) -> JobSpec:
    """Loads a single job file - what `cronhub-run` gets handed by cron.

    The folder label is derived from the path relative to `jobs_root` so a
    job run straight from a file produces the same labels it would in a full
    reconcile."""
    path = Path(path)
    raw = json.loads(path.read_text(encoding="utf-8"))

    folder = ""
    if jobs_root:
        try:
            rel = path.resolve().relative_to(Path(jobs_root).resolve())
            folder = rel.parent.as_posix()
            if folder == ".":
                folder = ""
        except ValueError:
            folder = ""

    spec, errors = spec_from_dict(raw, folder, path.stem, source_path=str(path))
    if errors:
        raise ValueError(f"{path}: " + "; ".join(errors))
    return spec
