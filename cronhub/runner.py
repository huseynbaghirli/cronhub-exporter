"""Runs one job and turns its output into numbers.

Carried over from the old `scheduler/executor.py`, minus APScheduler and
minus `requests` - this now runs as a short-lived process started by cron, so
it stays on the standard library and exits.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .model import JobSpec

logger = logging.getLogger("cronhub.runner")


@dataclass
class JobResult:
    job_id: str
    job_name: str
    type: str
    ts: float
    duration: float
    value: float | None = None
    metrics: dict[str, float] = field(default_factory=dict)
    list_metrics: list[dict] = field(default_factory=list)
    output_preview: str = ""
    error: str = ""
    exit_code: int = 0

    @property
    def ok(self) -> bool:
        return not self.error


# =========================
# Output parsing
# =========================

def _try_parse_json(text: str):
    if not isinstance(text, str):
        return None
    t = text.strip()
    if not t:
        return None
    try:
        return json.loads(t)
    except Exception:
        return None


def _coerce_float(x) -> float | None:
    try:
        if isinstance(x, bool) or x is None:
            return None
        if isinstance(x, (int, float)):
            return float(x)
        if isinstance(x, str) and x.strip() != "":
            return float(x.strip())
    except Exception:
        return None
    return None


def _extract_number(text: str, regex: str | None) -> float | None:
    if not isinstance(text, str):
        return None
    if regex:
        try:
            m = re.search(regex, text, re.MULTILINE)
            if m:
                if "value" in m.groupdict():
                    return float(m.group("value"))
                elif m.lastindex and m.group(1) is not None:
                    return float(m.group(1))
                else:
                    return float(m.group(0))
        except Exception:
            pass
    m = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", text)
    if m:
        try:
            return float(m.group(0))
        except Exception:
            return None
    return None


def _infer_list_label_key_from_payload(payload) -> str | None:
    for row in payload:
        if isinstance(row, dict) and row:
            # first key of the dict (python 3.7+ keeps insertion order)
            return next(iter(row.keys()))
    return None


def _list_payload_to_list_metrics(payload, list_label_key: str | None = None) -> list[dict]:
    """A JSON array of flat objects becomes one series per (row, column):
    the first column is the row label, every numeric column is a subjob."""
    if not isinstance(payload, list):
        return []

    if list_label_key is None:
        list_label_key = _infer_list_label_key_from_payload(payload)

    if not list_label_key:
        return []

    out = []
    for row in payload:
        if not isinstance(row, dict):
            continue

        label_val = row.get(list_label_key)
        if label_val is None:
            continue

        for k, v in row.items():
            if k == list_label_key:
                continue
            fv = _coerce_float(v)
            if fv is None:
                continue
            out.append({"list": str(label_val), "subjob": str(k), "value": float(fv)})

    return out


# =========================
# Execution
# =========================

def _run_multiline_bash(script_text: str, timeout_s: int) -> tuple[str, str, int]:
    fd, path = tempfile.mkstemp(prefix="cronhub_", suffix=".sh")
    try:
        # CRLF -> LF, so a job edited on Windows still runs
        script_text = (script_text or "").replace("\r\n", "\n").replace("\r", "\n")

        with os.fdopen(fd, "w") as f:
            f.write("#!/usr/bin/env bash\n")
            f.write("set -euo pipefail\n")
            # Trap is registered BEFORE `set -x` so its own definition never
            # gets traced to stderr - otherwise the literal word "ERROR"
            # (from the trap's echo command) showed up in every job's
            # STDERR, even on success, since `set -x` echoes commands as
            # they execute, including the `trap` builtin call that sets it
            # up.
            f.write(
                "trap 'rc=$?; echo \"[cronhub] ERROR rc=$rc line=$LINENO cmd=$BASH_COMMAND\" >&2' ERR\n"
            )
            f.write("export PS4='+ [${LINENO}] '\n")
            f.write("set -x\n")
            f.write("\n")
            f.write(script_text.rstrip() + "\n")

        os.chmod(path, 0o700)
        logger.info("[cronhub] RUN script=%s timeout=%ss", path, timeout_s)

        p = subprocess.run(
            ["/usr/bin/env", "bash", path],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )

        ok = (p.returncode == 0)
        log = logger.info if ok else logger.warning
        log("[cronhub] rc=%s script=%s", p.returncode, path)

        if p.stdout:
            log("[cronhub] STDOUT:\n%s", p.stdout)
        if p.stderr:
            log("[cronhub] STDERR:\n%s", p.stderr)

        stdout = (p.stdout or "").strip()

        if ok:
            # `set -x` always writes a trace of every command to stderr, even
            # on success - that's debug noise, not a real error. Surfacing it
            # as the job's error made cronhub_job_success report failure for
            # every successful shell job.
            stderr = ""
        else:
            stderr = (p.stderr or "").strip()
            stderr = (f"[cronhub] rc={p.returncode}\n" + stderr).strip()

        return stdout, stderr, p.returncode

    except subprocess.TimeoutExpired:
        logger.error("[cronhub] TIMEOUT after %ss script=%s", timeout_s, path)
        return "", f"[cronhub] TIMEOUT after {timeout_s}s", 124

    finally:
        try:
            os.remove(path)
        except Exception:
            pass


def _run_http(spec: JobSpec) -> tuple[str, str, int]:
    data: bytes | None = None
    if spec.body is not None and spec.method not in ("GET", "HEAD"):
        data = str(spec.body).encode("utf-8")

    req = urllib.request.Request(spec.url, data=data, method=spec.method)
    for k, v in (spec.headers or {}).items():
        req.add_header(k, v)

    try:
        with urllib.request.urlopen(req, timeout=spec.timeout) as resp:
            text = resp.read().decode("utf-8", "replace").strip()
            return text, "", 0
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace").strip()
        except Exception:
            pass
        # An HTTP error status is a job failure, but the body may still hold
        # the number, so it is returned as output rather than discarded.
        return body, f"[cronhub] HTTP {e.code} {e.reason}", e.code
    except Exception as e:
        return "", f"[cronhub] {type(e).__name__}: {e}", 1


def run_job(spec: JobSpec) -> JobResult:
    """Executes the job and parses its stdout into metrics. Never raises: a
    failure becomes a JobResult with `error` set, so the exporter can publish
    `cronhub_job_success 0` instead of silently going stale."""
    started = time.time()
    output, err, rc = "", "", 0

    try:
        if spec.type == "shell":
            output, err, rc = _run_multiline_bash(spec.command, spec.timeout)
        elif spec.type == "http":
            output, err, rc = _run_http(spec)
        else:
            raise ValueError(f"Unknown job type: {spec.type}")
    except Exception as e:
        return JobResult(
            job_id=spec.id,
            job_name=spec.name,
            type=spec.type,
            ts=time.time(),
            duration=time.time() - started,
            output_preview=(output or "")[:8192],
            error=f"{type(e).__name__}: {e}",
            exit_code=1,
        )

    payload = _try_parse_json(output)
    metrics: dict[str, float] = {}
    list_metrics: list[dict] = []
    val: float | None = None

    # a JSON object becomes one series per numeric key
    if isinstance(payload, dict):
        for k, v in payload.items():
            fv = _coerce_float(v)
            if fv is not None:
                metrics[k] = fv
        if "value" in payload:
            val = _coerce_float(payload.get("value"))

    # a JSON array becomes the dynamic list/subjob series
    if isinstance(payload, list):
        list_metrics = _list_payload_to_list_metrics(payload)

    # not JSON (or no explicit "value"): fall back to scraping a number out
    if val is None:
        val = _extract_number(output, spec.value_regex)

    if val is not None and "value" not in metrics:
        metrics["value"] = float(val)

    return JobResult(
        job_id=spec.id,
        job_name=spec.name,
        type=spec.type,
        ts=time.time(),
        duration=time.time() - started,
        value=val,
        metrics=metrics,
        list_metrics=list_metrics,
        output_preview=(output or "")[:8192],
        error=err,
        exit_code=rc,
    )
