"""Job specification: the in-memory form of one `jobs/<folder>/<name>.json` file.

Under GitOps the JSON files in the config repo are the only source of truth,
so everything the old UI used to store in the APScheduler jobstore now has to
be expressible - and validatable - here. Validation is strict on purpose: a
bad file must fail in CI, never on the server at cron time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

VALID_TYPES = ("shell", "http")
VALID_DIRECTIONS = ("above", "below")

# Prometheus label names, and the ones the exporter already puts on every
# series - a job may not override these via `labels`.
LABEL_KEY_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
RESERVED_LABEL_KEYS = {
    "job_id", "short_id", "job_name", "branch", "folder", "subjob", "list",
}

# Job ids end up in a filename (<id>.prom) and in a cron.d line, so keep them
# to a conservative character set.
ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")

CRON_ALIASES = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun",
           "jul", "aug", "sep", "oct", "nov", "dec"]
_DOWS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]

# (min, max, names) per cron field
_FIELDS = [
    (0, 59, None),
    (0, 23, None),
    (1, 31, None),
    (1, 12, _MONTHS),
    (0, 7, _DOWS),
]


class SpecError(ValueError):
    """Raised for a job file that cannot be loaded at all (bad JSON, etc.)."""


def _cron_field_ok(part: str, lo: int, hi: int, names: list[str] | None) -> bool:
    for chunk in part.split(","):
        if not chunk:
            return False
        if "/" in chunk:
            chunk, _, step_s = chunk.partition("/")
            if not step_s.isdigit() or int(step_s) < 1:
                return False
        if chunk == "*":
            continue
        bounds = chunk.split("-")
        if len(bounds) > 2:
            return False
        for b in bounds:
            b = b.strip().lower()
            if names is not None and b in names:
                continue
            if not b.isdigit():
                return False
            if not lo <= int(b) <= hi:
                return False
    return True


def validate_cron(expr: str) -> str | None:
    """Returns an error message, or None when `expr` is a valid 5-field
    crontab expression. Deliberately independent of APScheduler: the schedule
    is executed by the system crontab now, so it has to match cron's grammar,
    not a library's."""
    if not isinstance(expr, str) or not expr.strip():
        return "cron is required"
    e = expr.strip()
    if e.startswith("@"):
        if e.lower() in CRON_ALIASES:
            return None
        if e.lower() == "@reboot":
            return "@reboot is not supported (metrics would never refresh on a schedule)"
        return f"unknown cron alias: {e}"
    parts = e.split()
    if len(parts) != 5:
        return f"cron must have 5 fields (got {len(parts)}): {expr!r}"
    for part, (lo, hi, names) in zip(parts, _FIELDS):
        if not _cron_field_ok(part, lo, hi, names):
            return f"invalid cron field {part!r} in {expr!r}"
    return None


def parse_labels(raw: Any) -> tuple[dict[str, str], list[str]]:
    """Normalises the `labels` object into Prometheus-safe label names.

    Carried over from the old UI's free-text parser, minus the free text: in
    a JSON file this must already be an object, so anything else is an error
    rather than something to guess at."""
    errors: list[str] = []
    if raw is None:
        return {}, errors
    if not isinstance(raw, dict):
        return {}, ["labels must be an object of name -> value"]

    out: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k).strip()
        if not key:
            errors.append("labels contains an empty label name")
            continue
        if not LABEL_KEY_RE.match(key):
            errors.append(
                f"label name {key!r} is not a valid Prometheus label "
                "(letters, digits, underscore; must not start with a digit)"
            )
            continue
        if key in RESERVED_LABEL_KEYS:
            errors.append(f"label name {key!r} is reserved by the exporter")
            continue
        if isinstance(v, (dict, list)):
            errors.append(f"label {key!r} must be a scalar value")
            continue
        out[key] = "" if v is None else str(v)
    return out, errors


def _threshold(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        raise SpecError(f"must be a number, got {v!r}")


@dataclass
class JobSpec:
    id: str
    name: str
    cron: str
    type: str
    folder: str = ""
    description: str = ""
    enabled: bool = True
    short_id: str = ""
    timezone: str = "Asia/Baku"
    timeout: int = 3600
    # whether the file set `timeout` itself - the validator only nags about
    # an overlong timeout when someone actually chose it
    timeout_explicit: bool = False
    value_regex: str | None = None
    metrics_enabled: bool = True
    labels: dict[str, str] = field(default_factory=dict)
    threshold_red: float | None = None
    threshold_yellow: float | None = None
    threshold_direction: str = "above"
    # shell
    command: str = ""
    # http
    method: str = "GET"
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    body: str | None = None
    # provenance - not part of the file, filled in by the loader
    source_path: str = ""

    @property
    def prom_file(self) -> str:
        return f"{self.id}.prom"

    @property
    def path_slug(self) -> str:
        """A readable, unique-within-a-branch name derived from the file path.

        Used for lock and log filenames instead of `id`, because a job
        migrated from the old UI keeps its uuid as an id - and
        `AvisSystem.266cb6f309af4d9e84fada90e731c4e7.log` tells nobody
        anything. File paths are unique within a branch, so this is too.
        """
        from pathlib import PurePosixPath

        stem = PurePosixPath(self.source_path).stem if self.source_path else self.id
        return derive_id(self.folder, stem)


def slug(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return s or "job"


def derive_id(folder: str, stem: str) -> str:
    """Default job id: `<folder>.<filename>`. Deterministic, so renaming a
    file is a delete + create (old series stop, new ones start) while editing
    a file in place keeps its identity and its Grafana panel."""
    parts = [slug(p) for p in folder.split("/") if p.strip()]
    parts.append(slug(stem))
    return ".".join(parts)


KNOWN_FIELDS = {
    "$schema", "id", "short_id", "name", "description", "enabled", "cron",
    "timezone", "type", "command", "method", "url", "headers", "body",
    "timeout", "value_regex", "metrics_enabled", "labels",
    "thresholds", "threshold_red", "threshold_yellow", "threshold_direction",
    "extra_labels",
}


def spec_from_dict(
    data: Any, folder: str, stem: str, source_path: str = ""
) -> tuple[JobSpec | None, list[str]]:
    """Builds a validated JobSpec. Returns (spec, errors); spec is None when
    the file is unusable."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return None, ["job file must contain a JSON object"]

    for key in data:
        if key not in KNOWN_FIELDS:
            errors.append(f"unknown field {key!r}")

    name = str(data.get("name") or "").strip() or stem
    if len(name) > 200:
        errors.append("name must be at most 200 characters")

    description = str(data.get("description") or "")
    if len(description) > 300:
        errors.append("description must be at most 300 characters")

    job_id = str(data.get("id") or "").strip() or derive_id(folder, stem)
    if not ID_RE.match(job_id):
        errors.append(
            f"id {job_id!r} is invalid (letters, digits, and . _ : - only, max 128 chars)"
        )

    cron = str(data.get("cron") or "").strip()
    cron_err = validate_cron(cron)
    if cron_err:
        errors.append(cron_err)

    job_type = str(data.get("type") or "").strip().lower()
    if job_type not in VALID_TYPES:
        errors.append(f"type must be one of {'|'.join(VALID_TYPES)} (got {job_type!r})")

    timeout_raw = data.get("timeout")
    if timeout_raw is None:
        timeout = 60 if job_type == "http" else 3600
    else:
        try:
            timeout = int(timeout_raw)
            if timeout < 1:
                raise ValueError
        except (TypeError, ValueError):
            errors.append("timeout must be a positive integer (seconds)")
            timeout = 3600

    # `thresholds: {red, yellow, direction}` is the documented shape; the flat
    # threshold_* keys are the shape the old UI exported, accepted so a
    # migrated export stays valid without being rewritten.
    thr = data.get("thresholds")
    if thr is None:
        thr = {}
    if not isinstance(thr, dict):
        errors.append("thresholds must be an object")
        thr = {}

    red = yellow = None
    try:
        red = _threshold(thr.get("red", data.get("threshold_red")))
    except SpecError as e:
        errors.append(f"thresholds.red {e}")
    try:
        yellow = _threshold(thr.get("yellow", data.get("threshold_yellow")))
    except SpecError as e:
        errors.append(f"thresholds.yellow {e}")

    direction = str(
        thr.get("direction", data.get("threshold_direction")) or "above"
    ).strip().lower()
    if direction not in VALID_DIRECTIONS:
        errors.append(f"thresholds.direction must be above|below (got {direction!r})")
        direction = "above"

    labels, label_errors = parse_labels(data.get("labels", data.get("extra_labels")))
    errors.extend(label_errors)

    value_regex = data.get("value_regex")
    if value_regex is not None:
        value_regex = str(value_regex)
        try:
            re.compile(value_regex)
        except re.error as e:
            errors.append(f"value_regex is not a valid regex: {e}")

    command = str(data.get("command") or "")
    method = str(data.get("method") or "GET").upper()
    url = str(data.get("url") or "")
    headers = data.get("headers") or {}

    if job_type == "shell":
        if not command.strip():
            errors.append("command is required for a shell job")
        for extra in ("method", "url", "body", "headers"):
            if data.get(extra):
                errors.append(f"{extra} is only valid on an http job")
    elif job_type == "http":
        if not url.strip():
            errors.append("url is required for an http job")
        elif not url.startswith(("http://", "https://")):
            errors.append("url must start with http:// or https://")
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            errors.append(f"unsupported http method {method!r}")
        if data.get("command"):
            errors.append("command is only valid on a shell job")
        if not isinstance(headers, dict):
            errors.append("headers must be an object of name -> value")
            headers = {}

    timezone = str(data.get("timezone") or "Asia/Baku").strip()

    if errors:
        return None, errors

    return JobSpec(
        id=job_id,
        name=name,
        cron=CRON_ALIASES.get(cron.lower(), cron),
        type=job_type,
        folder=folder,
        description=description,
        enabled=bool(data.get("enabled", True)),
        short_id=str(data.get("short_id") or ""),
        timezone=timezone,
        timeout=timeout,
        timeout_explicit=timeout_raw is not None,
        value_regex=value_regex,
        metrics_enabled=bool(data.get("metrics_enabled", True)),
        labels=labels,
        threshold_red=red,
        threshold_yellow=yellow,
        threshold_direction=direction,
        command=command,
        method=method,
        url=url,
        headers={str(k): str(v) for k, v in (headers or {}).items()},
        body=data.get("body"),
        source_path=source_path or "",
    ), []
