"""Prometheus text rendering.

The metric names and label set are carried over unchanged from the old
`/metrics` endpoint, because the Grafana dashboard in `grafana/` joins its
four queries on `job_id` and groups by `folder`. Renaming anything here
silently breaks every existing panel and alert.

HELP/TYPE lines are deliberately NOT written into the per-job `.prom` files:
those files are concatenated at scrape time, and a repeated HELP line for the
same metric name makes Prometheus reject the whole scrape. The exporter emits
the header once instead (see `HEADER`).
"""

from __future__ import annotations

from .model import JobSpec
from .runner import JobResult

HEADER = """\
# HELP cronhub_up 1 when the exporter is serving.
# TYPE cronhub_up gauge
# HELP cronhub_job_info Static metadata for every job defined in the config repo.
# TYPE cronhub_job_info gauge
# HELP cronhub_job_enabled 1 when the job has a cron entry, 0 when it is switched off in git.
# TYPE cronhub_job_enabled gauge
# HELP cronhub_job_success Whether the job's last run succeeded (1) or failed (0).
# TYPE cronhub_job_success gauge
# HELP cronhub_job_value Value parsed out of the job's last run.
# TYPE cronhub_job_value gauge
# HELP cronhub_job_duration_seconds How long the job's last run took.
# TYPE cronhub_job_duration_seconds gauge
# HELP cronhub_job_last_run_timestamp_seconds Unix time of the job's last run.
# TYPE cronhub_job_last_run_timestamp_seconds gauge
# HELP cronhub_job_threshold_red Critical threshold configured for the job.
# TYPE cronhub_job_threshold_red gauge
# HELP cronhub_job_threshold_yellow Warning threshold configured for the job.
# TYPE cronhub_job_threshold_yellow gauge
# HELP cronhub_job_threshold_direction 0 = higher is worse, 1 = lower is worse.
# TYPE cronhub_job_threshold_direction gauge
# HELP cronhub_job_status Last value against the job's own thresholds: 0 OK, 1 WARNING, 2 CRITICAL.
# TYPE cronhub_job_status gauge
# HELP cronhub_config_jobs_total Jobs currently defined in the config repo.
# TYPE cronhub_config_jobs_total gauge
# HELP cronhub_config_load_errors Job files the exporter could not load.
# TYPE cronhub_config_load_errors gauge
# HELP cronhub_branches_total Branches of the jobs repo deployed on this machine.
# TYPE cronhub_branches_total gauge
# HELP cronhub_deploy_timestamp_seconds Unix time of the last cronhub-sync.
# TYPE cronhub_deploy_timestamp_seconds gauge
# HELP cronhub_deploy_success Whether the last cronhub-sync applied cleanly.
# TYPE cronhub_deploy_success gauge
"""


def escape(s: str, keep_quotes: bool = True) -> str:
    s = str(s).replace("\\", "\\\\").replace("\n", "\\n")
    if not keep_quotes:
        s = s.replace('"', '\\"')
    return s


def label_value(s) -> str:
    """Full escaping for a label value: backslash, newline and quote."""
    return str(s).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def base_labels(spec: JobSpec, branch: str = "") -> str:
    """The labels every series for this job carries.

    `branch` is which branch of the jobs repo the job came from, taken from
    the directory it lives in (`<branches>/<branch>/current/jobs/...`), not
    from anything the job file sets. It sits where `tenant` used to, so the
    shape of the label set is unchanged.
    """
    extra = "".join(
        f',{k}="{label_value(v)}"' for k, v in (spec.labels or {}).items()
    )
    return (
        f'job_id="{label_value(spec.id)}",short_id="{label_value(spec.short_id)}",'
        f'job_name="{label_value(spec.name)}",'
        f'branch="{label_value(branch)}",folder="{label_value(spec.folder)}"'
        f"{extra}"
    )


def job_status(value, red, yellow, direction: str):
    """Severity of a job's last value against its own thresholds:
    0 = OK, 1 = WARNING (yellow), 2 = CRITICAL (red).

    Computed here rather than in the dashboard so that a single panel can
    mix 'higher is worse' and 'lower is worse' jobs - Grafana threshold
    steps are panel-wide and always ascending, so they can't express both.
    """
    if value is None or (red is None and yellow is None):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None

    if direction == "below":
        if red is not None and v <= float(red):
            return 2
        if yellow is not None and v <= float(yellow):
            return 1
    else:
        if red is not None and v >= float(red):
            return 2
        if yellow is not None and v >= float(yellow):
            return 1
    return 0


def render_info(spec: JobSpec, branch: str = "") -> str:
    """The `cronhub_job_info` / `cronhub_job_enabled` pair for a defined job.

    This is what makes a never-run job visible: with cron there is no
    scheduler holding the job list in memory, so without these series a job
    that has never produced output is indistinguishable from one that does
    not exist.

    `cronhub_job_enabled` is separate so that "switched off in git" does not
    look like "silently broken" - alert on
    `cronhub_job_enabled == 1 unless cronhub_job_success` and a deliberately
    disabled job stays quiet.
    """
    base = base_labels(spec, branch)
    info_labels = (
        base
        + f',cron="{label_value(spec.cron)}"'
        + f',type="{label_value(spec.type)}"'
        + f',timezone="{label_value(spec.timezone)}"'
        + f',file="{label_value(spec.source_path)}"'
    )
    return (
        f"cronhub_job_info{{{info_labels}}} 1\n"
        f"cronhub_job_enabled{{{base}}} {1 if spec.enabled else 0}"
    )


def render_result(spec: JobSpec, result: JobResult, branch: str = "") -> str:
    """Renders one job's last run - the body of its `.prom` file."""
    lines: list[str] = []

    if not spec.metrics_enabled:
        return ""

    base = base_labels(spec, branch)

    lines.append(f"cronhub_job_success{{{base}}} {0 if result.error else 1}")
    lines.append(f"cronhub_job_duration_seconds{{{base}}} {float(result.duration)}")
    lines.append(f"cronhub_job_last_run_timestamp_seconds{{{base}}} {float(result.ts)}")

    if result.value is not None:
        lines.append(f"cronhub_job_value{{{base}}} {float(result.value)}")

    if spec.threshold_red is not None:
        lines.append(f"cronhub_job_threshold_red{{{base}}} {float(spec.threshold_red)}")

    if spec.threshold_yellow is not None:
        lines.append(
            f"cronhub_job_threshold_yellow{{{base}}} {float(spec.threshold_yellow)}"
        )

    # 0 = above (higher is worse), 1 = below (lower is worse)
    if spec.threshold_red is not None or spec.threshold_yellow is not None:
        lines.append(
            f"cronhub_job_threshold_direction{{{base}}} "
            f"{1 if spec.threshold_direction == 'below' else 0}"
        )

    status = job_status(
        result.value, spec.threshold_red, spec.threshold_yellow, spec.threshold_direction
    )
    if status is not None:
        lines.append(f"cronhub_job_status{{{base}}} {status}")

    for k, v in (result.metrics or {}).items():
        if k == "value":
            continue
        if not isinstance(v, (int, float)):
            continue
        lines.append(f'cronhub_job_value{{{base},subjob="{label_value(k)}"}} {float(v)}')

    for it in result.list_metrics or []:
        row = it.get("list")
        subjob = it.get("subjob")
        v = it.get("value")
        if row is None or subjob is None or v is None:
            continue
        if not isinstance(v, (int, float)):
            continue
        lines.append(
            f'cronhub_job_value{{{base},subjob="{label_value(subjob)}",'
            f'list="{label_value(row)}"}} {float(v)}'
        )

    return "\n".join(lines) + "\n"
