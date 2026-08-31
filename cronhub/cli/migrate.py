"""`cronhub-migrate <export.json> <jobs-dir>` - one-way move off the old UI.

Takes the file the old `/admin/export/jobs.json` endpoint produced and writes
the job tree for the config repo.

The job `id` is carried over verbatim rather than re-derived from the file
path. Every existing Grafana panel and Prometheus alert is keyed on
`job_id`, so a job that keeps its id keeps its history and its dashboard box;
one that gets a new id looks like a brand new job with no past. That single
detail is the difference between a migration nobody notices and one that
blanks every panel on the wall.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from ..model import slug, spec_from_dict

# Inline credentials in a command. The old UI kept commands in a database, so
# a password pasted into one was merely private; a jobs repo is shared and
# cloned, so the same string is a leak. These are found, lifted out into the
# server's env file, and replaced by a variable reference.
SECRET_PATTERNS = [
    # PGPASSWORD=hunter2 psql ...
    re.compile(r"(?P<pre>PGPASSWORD=)(?P<secret>[^\s]+)"),
    # postgresql://user:hunter2@host/db
    re.compile(r"(?P<pre>://(?P<user>[^/\s:]+):)(?P<secret>[^/\s@]+)(?P<post>@)"),
    # sqlplus / SQL*Plus: CONNECT user/hunter2@(DESCRIPTION=...)
    # Oracle's own connect syntax, which looks nothing like the two above and
    # is easy to miss - it hides inside a heredoc, not on the command line.
    re.compile(
        r"(?P<pre>\bCONNECT\s+(?P<user>[A-Za-z0-9_]+)\s*/)(?P<secret>[^\s@/]+)(?P<post>@)",
        re.I,
    ),
    # sqlplus -s user/hunter2@db
    re.compile(
        r"(?P<pre>sqlplus\s+(?:-\S+\s+)*(?P<user>[A-Za-z0-9_]+)/)(?P<secret>[^\s@/]+)(?P<post>@)",
        re.I,
    ),
]

# Lines every Oracle job repeated because the old deployment was a container
# whose Dockerfile set these as ENV. On a VM they come from
# /etc/cronhub/cronhub.env instead (written by install-job-tools.sh --oracle),
# so repeating them per job is noise - and worse: under `set -u` an
# `export LD_LIBRARY_PATH=$ORACLE_HOME/lib:$LD_LIBRARY_PATH` kills the job
# outright when LD_LIBRARY_PATH is not already set.
ENV_BOILERPLATE = [
    re.compile(r"^[ \t]*export[ \t]+ORACLE_HOME=\S*[ \t]*$", re.M),
    re.compile(r"^[ \t]*export[ \t]+PATH=\$\{?ORACLE_HOME\}?/bin:\$\{?PATH\}?[ \t]*$", re.M),
    re.compile(r"^[ \t]*export[ \t]+LD_LIBRARY_PATH=\$\{?ORACLE_HOME\}?/lib:\$\{?LD_LIBRARY_PATH\}?[ \t]*$", re.M),
]


def strip_env_boilerplate(cmd: str) -> tuple[str, int]:
    """Removes the repeated Oracle env exports. Returns (command, removed)."""
    removed = 0
    out = cmd
    for pattern in ENV_BOILERPLATE:
        out, n = pattern.subn("", out)
        removed += n
    if removed:
        # collapse the blank lines the removals left behind
        out = re.sub(r"\n{3,}", "\n\n", out)
        out = re.sub(r"(#!/[^\n]*\n)\n+", r"\1", out)
    return out, removed


def _lf(text: str) -> str:
    """CRLF -> LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def env_var_for(user: str | None, kind: str = "") -> str:
    """A readable, deterministic variable name for a lifted password.

    `kind` separates namespaces: a `monitoring` Oracle account and a
    `monitoring` Postgres account are different credentials and must not
    collapse onto one variable.
    """
    base = re.sub(r"[^A-Za-z0-9]+", "_", (user or "db")).strip("_").upper()
    prefix = f"{kind.upper()}_" if kind else ""
    return f"{prefix}{base or 'DB'}_PASSWORD"


def scrub_command(cmd: str, default_user: str | None = None) -> tuple[str, dict[str, str]]:
    """Returns (command with secrets replaced, {var: secret}).

    `PGPASSWORD=x psql` becomes `PGPASSWORD="$ALERT_METRICS_PASSWORD" psql`
    rather than being dropped: keeping the assignment means the command still
    says out loud that it authenticates, and it does not depend on a global
    PGPASSWORD that would also apply to jobs connecting as a different user.
    """
    found: dict[str, str] = {}
    if not cmd:
        return cmd, found

    # the user this command connects as, for naming the variable
    m = re.search(r"-U\s+(\S+)", cmd)
    user = m.group(1) if m else default_user

    def make_replacer(kind: str):
        def replace(match: re.Match) -> str:
            secret = match.group("secret")
            local_user = match.groupdict().get("user") or user
            var = env_var_for(local_user, kind)
            found[var] = secret
            if match.group("pre").startswith("PGPASSWORD"):
                return f'PGPASSWORD="${{{var}}}"'
            # Oracle connect strings live inside an unquoted heredoc, so the
            # shell expands ${VAR} there just as it does on a command line.
            return f"{match.group('pre')}${{{var}}}{match.group('post')}"
        return replace

    kinds = ["", "", "oracle", "oracle"]
    out = cmd
    for pattern, kind in zip(SECRET_PATTERNS, kinds):
        out = pattern.sub(make_replacer(kind), out)
    return out, found


def branch_name_for(tenant: str) -> str:
    """Default tenant -> branch name: squash to CamelCase, no spaces.

    A branch name becomes a directory name and a metric label, so it has to
    survive both. Override with --branch-map when you want something shorter.
    """
    parts = re.split(r"[^A-Za-z0-9]+", tenant or "")
    name = "".join(p[:1].upper() + p[1:] for p in parts if p)
    return name or "default"

# Old UI fields with no meaning once cron owns the schedule and Prometheus
# owns the history.
DROPPED = {
    "created_at",      # git history records this now
    "retention_days",  # history lived in sqlite; Prometheus retention replaces it
}


def _parse_headers(raw) -> dict[str, str]:
    """The old form stored headers as free text: either a JSON object or
    `Name: value` lines."""
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return {str(k): str(v) for k, v in obj.items()}
    except Exception:
        pass
    out = {}
    for line in raw.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def convert(cfg: dict) -> tuple[dict, list[str]]:
    """Old job config -> new job file. Returns (job, notes)."""
    notes: list[str] = []
    job: dict = {}

    for key in DROPPED:
        if cfg.get(key) not in (None, "", 0):
            notes.append(f"dropped {key}={cfg[key]!r}")

    job["name"] = str(cfg.get("name") or "").strip() or str(cfg.get("id") or "job")
    if cfg.get("description"):
        job["description"] = _lf(str(cfg["description"]))[:300]

    job["cron"] = str(cfg.get("cron") or "").strip()

    job_type = str(cfg.get("type") or "").strip().lower()
    job["type"] = job_type

    if job_type == "shell":
        # The old UI stored whatever the browser submitted, so commands come
        # out with CRLF. The runner strips them before executing, but leaving
        # them in the file makes every line end in a stray \r that regexes
        # and diffs both trip over.
        job["command"] = _lf(cfg.get("command") or "")
    else:
        job["method"] = str(cfg.get("method") or "GET").upper()
        job["url"] = cfg.get("url") or ""
        headers = _parse_headers(cfg.get("headers"))
        if headers:
            job["headers"] = headers
        if cfg.get("body"):
            job["body"] = cfg["body"]

    # The old form stored timeout as a string and often left it empty.
    raw_timeout = cfg.get("timeout")
    if raw_timeout not in (None, ""):
        try:
            t = int(float(raw_timeout))
            if t > 0:
                job["timeout"] = t
            else:
                notes.append(f"ignored timeout={raw_timeout!r}")
        except (TypeError, ValueError):
            notes.append(f"ignored unparseable timeout={raw_timeout!r}")

    if cfg.get("value_regex"):
        job["value_regex"] = cfg["value_regex"]

    # The old default was metrics off; being explicit avoids a silent flip if
    # that default ever changes.
    job["metrics_enabled"] = bool(cfg.get("metrics_enabled", False))
    if not job["metrics_enabled"]:
        notes.append("metrics were disabled on this job in the UI")

    red, yellow = cfg.get("threshold_red"), cfg.get("threshold_yellow")
    direction = cfg.get("threshold_direction") or "above"
    if red is not None or yellow is not None:
        job["thresholds"] = {"red": red, "yellow": yellow, "direction": direction}

    labels = cfg.get("extra_labels") or {}
    if isinstance(labels, dict) and labels:
        job["labels"] = {str(k): str(v) for k, v in labels.items()}

    # `tenant` is gone: the metric label in its place is `branch`, which comes
    # from the config repo's git branch rather than from the job file, so
    # there is nothing to carry over. Reported so a non-default one is not
    # lost silently.
    tenant = str(cfg.get("tenant") or "business")
    if tenant != "business":
        notes.append(f"dropped tenant={tenant!r} (replaced by the branch label)")

    # Identity, kept exactly as it was - see the module docstring.
    if cfg.get("id"):
        job["id"] = str(cfg["id"])
    if cfg.get("short_id") not in (None, ""):
        # A number, matching what the old sqlite sequence handed out and what
        # cronhub-fixup allocates from here on.
        try:
            job["short_id"] = int(str(cfg["short_id"]).strip())
        except (TypeError, ValueError):
            job["short_id"] = str(cfg["short_id"])

    return job, notes


def filename_for(name: str, key, taken: dict) -> str:
    base = slug(name)[:60] or "job"
    candidate = base
    n = 2
    while candidate in taken[key]:
        candidate = f"{base}-{n}"
        n += 1
    taken[key].add(candidate)
    return candidate


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cronhub-migrate",
        description="Convert an old /admin/export/jobs.json into a config repo job tree.",
    )
    p.add_argument("export_file", help="the file downloaded from /admin/export/jobs.json")
    p.add_argument("out_dir", help="directory to write into")
    p.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    p.add_argument(
        "--split-by-tenant",
        action="store_true",
        help="write <out_dir>/<branch>/jobs/... - one directory per tenant, "
             "each of which becomes a branch of the jobs repo",
    )
    p.add_argument(
        "--branch-map",
        action="append",
        default=[],
        metavar="TENANT=BRANCH",
        help="name the branch for a tenant (repeatable). Without it the "
             "tenant name is squashed to CamelCase.",
    )
    p.add_argument(
        "--scrub-secrets",
        action="store_true",
        help="lift inline passwords out of commands into env variables. "
             "Without this, a command containing one is refused.",
    )
    p.add_argument(
        "--strip-oracle-env",
        action="store_true",
        help="remove the repeated `export ORACLE_HOME/PATH/LD_LIBRARY_PATH` "
             "lines from commands - the server's env file provides them, and "
             "under `set -u` the LD_LIBRARY_PATH one kills the job",
    )
    p.add_argument(
        "--env-out",
        default=None,
        help="where to write the lifted secrets (default: <out_dir>/cronhub.env.SECRET). "
             "This file must never be committed - copy it to the server.",
    )
    p.add_argument(
        "--schema-ref",
        default="../../schema/job.schema.json",
        help="value for the $schema key in each generated file",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        raw = json.loads(Path(args.export_file).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"cannot read {args.export_file}: {e}", file=sys.stderr)
        return 1

    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        print('expected {"items": [...]} or a list of job configs', file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir)

    overrides = {}
    for spec_s in args.branch_map:
        if "=" not in spec_s:
            print(f"--branch-map needs TENANT=BRANCH, got {spec_s!r}", file=sys.stderr)
            return 1
        tenant, _, name = spec_s.partition("=")
        overrides[tenant.strip()] = name.strip()

    # (branch, folder) -> filenames already used
    taken: dict[tuple[str, str], set] = defaultdict(set)
    written, skipped = 0, 0
    problems: list[str] = []
    secrets: dict[str, str] = {}
    scrubbed: list[str] = []
    refused: list[str] = []
    renamed: list[str] = []
    stripped = 0
    seen_names: set[tuple[str, str, str]] = set()
    per_branch: dict[str, int] = defaultdict(int)

    for cfg in items:
        if not isinstance(cfg, dict):
            problems.append("skipped a non-object entry")
            skipped += 1
            continue

        tenant = str(cfg.get("tenant") or "").strip()
        branch = overrides.get(tenant) or branch_name_for(tenant)
        folder = str(cfg.get("folder") or "").strip().strip("/")
        job, notes = convert(cfg)

        if job.get("command") and args.strip_oracle_env:
            job["command"], n = strip_env_boilerplate(job["command"])
            if n:
                stripped += n
                notes.append(f"removed {n} redundant env export(s)")

        if job.get("command"):
            cleaned, found = scrub_command(job["command"])
            if found:
                if not args.scrub_secrets:
                    refused.append(f"{branch}/{folder}/{job['name']}")
                    skipped += 1
                    continue
                job["command"] = cleaned
                secrets.update(found)
                scrubbed.append(f"{branch}/{folder}/{job['name']}")
                notes.append("lifted " + ", ".join(sorted(found)) + " into the env file")

        # Two jobs in one folder may not share a display name - the label
        # would be ambiguous on a dashboard. The old UI let it happen, so a
        # real export can contain one; the collision is broken mechanically
        # rather than by inventing a name, and reported so a human can pick
        # a better one.
        name_key = (branch, folder, job["name"].strip().lower())
        if name_key in seen_names:
            n = 2
            while (branch, folder, f"{job['name']}-{n}".lower()) in seen_names:
                n += 1
            renamed.append(f"{branch}/{folder}: {job['name']!r} -> {job['name']}-{n}")
            job["name"] = f"{job['name']}-{n}"
            name_key = (branch, folder, job["name"].lower())
            notes.append("renamed: another job in this folder had the same name")
        seen_names.add(name_key)

        stem = filename_for(job["name"], (branch, folder), taken)
        rel = Path(folder) / f"{stem}.json" if folder else Path(f"{stem}.json")

        # Validate the converted job the same way the loader will, so a bad
        # export surfaces here rather than in the first CI run.
        spec, errors = spec_from_dict(job, folder, stem, source_path=str(rel))
        if errors:
            problems.append(f"{branch}/{rel}: " + "; ".join(errors))
            skipped += 1
            continue

        payload = {"$schema": args.schema_ref, **job}
        target = (out_dir / branch / "jobs" / rel) if args.split_by_tenant else (out_dir / rel)
        if not args.dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        written += 1
        per_branch[branch] += 1

        note_s = f"   ({'; '.join(notes)})" if notes else ""
        print(f"  {branch}/{rel}  id={spec.id}{note_s}")

    print()

    if refused:
        print(
            f"REFUSED: {len(refused)} job(s) have a password written into the "
            "command itself.\nA jobs repo is cloned and shared, so committing "
            "one would leak it. Re-run with\n--scrub-secrets to lift them into "
            "the server's env file instead:\n",
            file=sys.stderr,
        )
        for r in refused:
            print(f"  - {r}", file=sys.stderr)
        print(file=sys.stderr)

    if stripped:
        print(
            f"removed {stripped} redundant `export ORACLE_HOME/PATH/"
            "LD_LIBRARY_PATH` line(s).\nThey come from /etc/cronhub/cronhub.env "
            "now (install-job-tools.sh --oracle writes them).\n"
        )

    if renamed:
        print(
            f"{len(renamed)} job(s) shared a name with another job in the same "
            "folder and were renamed.\nThe job ids are untouched, so metrics and "
            "dashboards still match; only the\ndisplay name changed. Pick better "
            "names by hand if these matter:\n"
        )
        for r in renamed:
            print(f"  - {r}")
        print()

    if problems:
        print(f"{len(problems)} job(s) could not be converted:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print(file=sys.stderr)

    verb = "would write" if args.dry_run else "wrote"
    print(f"cronhub-migrate: {verb} {written} job file(s), skipped {skipped}")
    for branch in sorted(per_branch):
        location = f"{out_dir / branch / 'jobs'}" if args.split_by_tenant else str(out_dir)
        print(f"  {branch:<24} {per_branch[branch]:>4} job(s)  ->  {location}")

    if secrets:
        env_path = Path(args.env_out) if args.env_out else out_dir / "cronhub.env.SECRET"
        body = [
            "# Lifted out of job commands by cronhub-migrate.",
            "#",
            "# These belong in /etc/cronhub/cronhub.env on the server",
            "# (root:cronhub, 0640). NEVER commit this file.",
            "",
        ]
        for var in sorted(secrets):
            body.append(f"{var}={secrets[var]}")
        if not args.dry_run:
            env_path.parent.mkdir(parents=True, exist_ok=True)
            env_path.write_text("\n".join(body) + "\n", encoding="utf-8")
            env_path.chmod(0o600)
        print(
            f"\n{len(scrubbed)} command(s) had a password lifted out into "
            f"{len(secrets)} variable(s):"
        )
        for var in sorted(secrets):
            print(f"  {var}")
        print(f"\nWritten to {env_path} (0600).")
        print("Copy its contents into /etc/cronhub/cronhub.env on the server,")
        print("then DELETE it. It must never be committed.")

    if written and not args.dry_run:
        print("\nNext: copy schema/, .gitlab-ci.yml and README.md from")
        print("      examples/cronhub-exporter-files/ into each branch, then run")
        print("      cronhub-validate <branch>/jobs")
    return 1 if (problems or refused) else 0


if __name__ == "__main__":
    raise SystemExit(main())
