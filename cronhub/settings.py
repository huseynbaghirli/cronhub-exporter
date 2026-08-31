"""Filesystem layout on the target VM.

Every path is env-overridable so the whole thing can be exercised from a
throwaway directory in CI without touching /etc.
"""

from __future__ import annotations

import os
from pathlib import Path

# One directory per branch of the jobs repo:
#
#   /etc/cronhub/branches/AvisSystem/current -> releases/<sha>/
#   /etc/cronhub/branches/Haproxy/current    -> releases/<sha>/
#
# Cron lines point at `<branch>/current/jobs/...`, a path that never changes
# meaning. Nothing is ever checked out in place: a deploy extracts the new
# commit into a fresh `releases/<sha>` and swaps the `current` symlink with a
# rename, which is atomic - so a job firing mid-deploy reads either the whole
# old tree or the whole new one, never a half-written file.
BRANCHES_DIR = Path(os.getenv("CRONHUB_BRANCHES_DIR", "/etc/cronhub/branches"))
JOBS_SUBDIR = os.getenv("CRONHUB_JOBS_SUBDIR", "jobs")

# The symlink each branch directory exposes, and where releases pile up.
CURRENT_LINK = "current"
RELEASES_SUBDIR = "releases"

# Bare mirror of the jobs repo. One fetch serves every branch on the box.
MIRROR_DIR = Path(os.getenv("CRONHUB_MIRROR_DIR", "/etc/cronhub/repo.git"))

# Where each run drops its rendered metrics. Node-exporter's textfile
# collector can be pointed at this same directory instead of running the
# bundled exporter, since the files are plain .prom.
TEXTFILE_DIR = Path(os.getenv("CRONHUB_TEXTFILE_DIR", "/var/lib/cronhub/textfile"))

LOG_DIR = Path(os.getenv("CRONHUB_LOG_DIR", "/var/log/cronhub"))

# Secrets (DB passwords, tokens) live here, root-owned and never in git.
ENV_FILE = Path(os.getenv("CRONHUB_ENV_FILE", "/etc/cronhub/cronhub.env"))

# The generated crontab. Owned entirely by `cronhub-render` - hand edits are
# overwritten on the next sync, which is the point.
CRON_FILE = Path(os.getenv("CRONHUB_CRON_FILE", "/etc/cron.d/cronhub"))

# Unix user the cron lines run as.
RUN_USER = os.getenv("CRONHUB_RUN_USER", "cronhub")

# Absolute path to the runner, baked into every cron line (cron's PATH is
# famously minimal, so this must not rely on PATH lookup).
RUN_BIN = os.getenv("CRONHUB_RUN_BIN", "/opt/cronhub/venv/bin/cronhub-run")

# Lock files that stop a slow job from piling up on itself - the cron
# equivalent of APScheduler's max_instances=1. Kept under /var/lib rather
# than /run so the directory survives a reboot without a tmpfiles rule.
LOCK_DIR = Path(os.getenv("CRONHUB_LOCK_DIR", "/var/lib/cronhub/locks"))

# flock(1), used to serialise each job against itself.
FLOCK_BIN = os.getenv("CRONHUB_FLOCK_BIN", "/usr/bin/flock")

LISTEN_HOST = os.getenv("CRONHUB_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.getenv("CRONHUB_LISTEN_PORT", "9105"))


def branch_root(branch: str) -> Path:
    """The stable path for one branch - what cron lines are written against."""
    return BRANCHES_DIR / branch / CURRENT_LINK


def jobs_dir(branch: str) -> Path:
    return branch_root(branch) / JOBS_SUBDIR


def textfile_dir(branch: str) -> Path:
    """Metrics are kept per branch so two branches on one box can both have,
    say, an `infra/disk-usage.json` without overwriting each other's file."""
    return TEXTFILE_DIR / branch


def list_branches() -> list[str]:
    """Branches currently deployed on this machine, in a stable order."""
    if not BRANCHES_DIR.is_dir():
        return []
    out = []
    for entry in sorted(BRANCHES_DIR.iterdir()):
        if entry.is_dir() and (entry / CURRENT_LINK).exists():
            out.append(entry.name)
    return out


def load_env_file(path: Path | None = None) -> dict[str, str]:
    """Reads `KEY=value` lines into a dict and applies them to os.environ.

    Jobs are started by cron with an almost empty environment, so anything a
    command needs (PGPASSWORD, ORACLE_HOME, proxy settings) has to be
    injected here. Values are taken literally; surrounding quotes are
    stripped, nothing is expanded.

    The file wins over what is already in the environment. It has to: cron
    always sets its own PATH, so an ORACLE_HOME/bin entry added here would
    never take effect if the inherited value were kept. Running a job by
    hand therefore sees the same environment cron gives it, which is the
    whole point of testing one by hand.
    """
    path = path or ENV_FILE
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return out

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            out[k] = v
            os.environ[k] = v
    return out


def branch_of_path(path: Path | str) -> str:
    """The branch a job file belongs to, taken from its location under
    BRANCHES_DIR.

    The path is the authority. An earlier version read the branch back out
    of git, which meant guessing: `cronhub-sync` leaves a detached checkout,
    so `rev-parse --abbrev-ref HEAD` answers "HEAD". Now every job lives at
    `<branches>/<branch>/current/jobs/...`, so the answer is simply there.
    """
    try:
        rel = Path(path).resolve().relative_to(BRANCHES_DIR.resolve())
    except (ValueError, OSError):
        return ""
    return rel.parts[0] if rel.parts else ""
