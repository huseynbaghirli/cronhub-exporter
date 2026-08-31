"""`cronhub-fixup` - fills in the two fields nobody should have to type.

Run by the config repo's pipeline on the default branch, before deploy:

* **short_id** - the short, human-friendly job number (#12) the old UI got
  from a sqlite AUTOINCREMENT. Allocated from `short-ids.json`, written back
  into the job file, and never reused. See `cronhub.registry`.
* **$schema** - the relative path to `schema/job.schema.json`, which depends
  on how deep the job's folder is. Copy a job from one folder into another
  and the path is wrong; this fixes it rather than making the author count
  `../`s.

Files are edited textually so the diff stays to the lines that changed, and
every edit is verified by re-parsing (see `cronhub.jsonedit`).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .. import settings
from ..jsonedit import set_field
from ..loader import load_dir
from ..registry import REGISTRY_FILENAME, Registry

DEFAULT_SCHEMA_PATH = "schema/job.schema.json"


def schema_ref_for(folder: str, schema_path: str = DEFAULT_SCHEMA_PATH) -> str:
    """The `$schema` value for a job in `folder`.

    A job at `jobs/billing/subs.json` has to climb out of `billing` and out
    of `jobs` to reach the repo root, so it gets `../../schema/...`; one
    directly under `jobs/` only climbs once.
    """
    depth = len([p for p in folder.split("/") if p.strip()])
    return "../" * (depth + 1) + schema_path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cronhub-fixup",
        description="Assign short ids and correct $schema paths in a job tree.",
    )
    p.add_argument(
        "jobs_dir",
        nargs="?",
        default=None,
        help="job tree to fix up (default: jobs)",
    )
    p.add_argument(
        "--registry",
        default=None,
        help=f"short id registry (default: <jobs-dir>/../{REGISTRY_FILENAME})",
    )
    p.add_argument(
        "--schema-path",
        default=DEFAULT_SCHEMA_PATH,
        help=f"schema location relative to the repo root (default: {DEFAULT_SCHEMA_PATH})",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="exit 3 if anything would change; write nothing",
    )
    p.add_argument("--no-short-id", action="store_true", help="leave short_id alone")
    p.add_argument("--no-schema", action="store_true", help="leave $schema alone")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    jobs_root = Path(args.jobs_dir or "jobs")
    registry_path = (
        Path(args.registry) if args.registry else jobs_root.parent / REGISTRY_FILENAME
    )

    # A tree that does not load is a tree we must not rewrite: the errors
    # come first, and nothing is touched until they are gone.
    result = load_dir(jobs_root)
    if result.errors:
        print(f"cronhub-fixup: refusing to edit, {len(result.errors)} problem(s):", file=sys.stderr)
        for e in result.errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    try:
        registry = Registry.load(registry_path)
    except ValueError as e:
        print(f"cronhub-fixup: {e}", file=sys.stderr)
        return 1

    # Seed from what the files already carry, so a tree migrated from the old
    # UI keeps every number it had and new jobs continue above the highest.
    # A number two jobs both claim is given to the first and taken away from
    # the second, which then gets a fresh one below.
    contested: list[str] = []
    if not args.no_short_id:
        for spec in result.jobs:
            if spec.short_id and not registry.adopt(spec.id, spec.short_id):
                contested.append(f"{spec.source_path} (wanted #{spec.short_id})")

    if contested:
        print(
            f"{len(contested)} job(s) claimed a short id another job already "
            "holds and will be given a new one:"
        )
        for c in contested:
            print(f"  - {c}")
        print()

    conflicts = registry.conflicts()
    if conflicts:
        print(f"cronhub-fixup: {registry_path} has duplicate short ids:", file=sys.stderr)
        for c in conflicts:
            print(f"  - {c}", file=sys.stderr)
        return 1

    changed: list[str] = []

    for spec in result.jobs:
        path = jobs_root / spec.source_path
        text = path.read_text(encoding="utf-8")
        raw = json.loads(text)
        updated = text
        notes = []

        if not args.no_schema:
            want = schema_ref_for(spec.folder, args.schema_path)
            if raw.get("$schema") != want:
                updated = set_field(updated, "$schema", want)
                notes.append(f"$schema={want}")

        if not args.no_short_id:
            want_id = registry.assign(spec.id)
            # Compared against the raw value, not the spec's string form, so
            # a `"17"` carried over from the old UI's export is normalised to
            # the number 17 once and then left alone.
            if raw.get("short_id") != want_id:
                # `$schema` first, then short_id right after it - generated
                # keys stay together at the top instead of landing in the
                # middle of what someone wrote.
                updated = set_field(updated, "short_id", want_id, after="$schema")
                notes.append(f"short_id={want_id}")

        if updated != text:
            changed.append(spec.source_path)
            print(f"  {spec.source_path}: {', '.join(notes)}")
            if not args.check:
                path.write_text(updated, encoding="utf-8")

    registry_changed = registry.dirty or not registry_path.exists()
    if registry_changed and not args.check:
        registry.save(registry_path)

    if args.check:
        if changed or registry_changed:
            print(
                f"\ncronhub-fixup: {len(changed)} file(s) need fixing up"
                f"{' (plus the registry)' if registry_changed else ''}",
                file=sys.stderr,
            )
            return 3
        print("cronhub-fixup: nothing to do")
        return 0

    if changed or registry_changed:
        print(
            f"\ncronhub-fixup: updated {len(changed)} job file(s)"
            f"{f' and {registry_path.name}' if registry_changed else ''}"
        )
    else:
        print("cronhub-fixup: nothing to do")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
