# cronhub-exporter-config

The engine. Scheduled checks that turn into Prometheus metrics, defined
entirely in git.

A job is a JSON file in a **separate** repo (`cronhub-exporter-files`).
Pushing a branch schedules its jobs; deleting a file unschedules it and
removes its series. There is no UI, no database, and no way to change a job on
a server — if it is not committed, it is not running.

> **Step-by-step setup guide in Azerbaijani: [GUIDE.az.md](GUIDE.az.md)**

```
       jobs repo, branch AvisSystem
                 │  push
                 ▼
        CI: cronhub-validate ────────── a file that would not load never merges
                 │
                 ▼
        CI: cronhub-fixup ───▶ push back ── short_id + $schema filled in
                 │  ssh: sudo cronhub-sync AvisSystem <sha>
                 ▼
   ┌──────────────────────────────────────────────────────┐
   │ server                                               │
   │                                                      │
   │  fetch into /etc/cronhub/repo.git (bare mirror)      │
   │        │                                             │
   │        ▼  extract aside, validate there              │
   │  branches/AvisSystem/releases/<sha>/                 │
   │        │                                             │
   │        ▼  atomic rename                              │
   │  branches/AvisSystem/current ────▶ cronhub-render    │
   │                            │                         │
   │                            ▼                         │
   │                    /etc/cron.d/cronhub               │
   │                            │ every N minutes         │
   │                            ▼                         │
   │        cronhub-run --branch AvisSystem <job.json>    │
   │                            │ writes                  │
   │                            ▼                         │
   │      /var/lib/cronhub/textfile/AvisSystem/*.prom     │
   │                            │ reads                   │
   │                            ▼                         │
   │              cronhub-exporter  :9105/metrics ────────┼──▶ Prometheus
   └──────────────────────────────────────────────────────┘
```

Two repos:

- **this one** — the engine, the deploy scripts, the shared CI template and
  the offline package bundle. Changes rarely.
- **`cronhub-exporter-files`** — the jobs. Changes daily. Start it by copying
  [`examples/cronhub-exporter-files/`](examples/cronhub-exporter-files/).

## One branch, one system

A branch of the jobs repo is a monitored system. Each gets its own directory
on the server and its own `branch` label:

```
/etc/cronhub/
  repo.git/                            bare mirror, one fetch serves all
  branches/
    AvisSystem/
      releases/94bea67.../             extracted tree, no .git inside
      current -> releases/94bea67...   atomic symlink
    Haproxy/
      releases/...
      current -> ...
```

Cron lines are written against `<branch>/current/jobs/...`. Two properties
fall out of that, and both are the point:

- **A branch is never switched underneath a scheduled job.** Deploying
  `Haproxy` cannot change what an `AvisSystem` cron line resolves to, so one
  box can serve several branches at once.
- **A deploy is atomic.** The new commit is extracted into a fresh release
  directory, validated there, and only then does `current` move — by
  `rename(2)`. A job firing mid-deploy reads either the whole old tree or the
  whole new one, never a half-written file. An in-place `git checkout` cannot
  promise that.

## Commands

| command | run by | what it does |
|---|---|---|
| `cronhub-validate <jobs-dir>` | CI, and you | loads every job file and reports every problem at once |
| `cronhub-fixup <jobs-dir>` | the jobs pipeline | assigns `short_id` from the registry, corrects each `$schema` path |
| `cronhub-sync <branch> [sha]` | the deploy pipeline, over ssh | fetch, extract, validate, swap, re-render |
| `cronhub-render` | `cronhub-sync` | writes `/etc/cron.d/cronhub` across every deployed branch, prunes deleted jobs' metrics |
| `cronhub-run --branch B <job.json>` | cron | runs one job, writes one `.prom` file |
| `cronhub-exporter` | systemd | serves `:9105/metrics` |
| `cronhub-migrate <export.json> <jobs-dir>` | once | converts the old UI's export into a job tree |

Everything is standard library only — no wheels to keep patched on a host
with no container to rebuild.

## Installing a server

```bash
sudo ./deploy/install.sh \
  --config-repo git@gitlab.example.com:ops/cronhub-exporter-files.git \
  --ref AvisSystem \
  --deploy-user deploy

# the client tools jobs shell out to (the old Dockerfile carried these)
sudo ./deploy/install-job-tools.sh --oracle
```

Adding another system to the same box afterwards is one command:

```bash
sudo cronhub-sync Haproxy
```

Verified end to end on Ubuntu 24.04 (apt); the scripts also carry the
RHEL 9 / Rocky / Alma (dnf) paths.

### When the server has no internet

`vendor/packages/` already holds the Ubuntu 24.04 bundle. To rebuild it, run
this on a connected machine **of the same distro and release** — packages are
built against a specific libc and python, so a noble server cannot be
installed from debs fetched on jammy:

```bash
sudo ./deploy/fetch-offline-packages.sh
```

Then copy the whole directory to the server and run the two install commands.
Both find `vendor/` and install from it with no network.

Four things make this work rather than half-work:

- The **full dependency closure** is resolved with `apt-cache depends
  --recurse`, not `apt-get install --download-only`. The latter skips whatever
  is already installed on the machine doing the fetching — including the
  `python3` that ran the script, which is exactly what the target then cannot
  find.
- The bundle is offered as a **repository** (`apt-ftparchive` / `createrepo_c`),
  not a pile of files. `dpkg -i *.deb` forces every download onto the box and
  collides with what it already has; as a repo, apt resolves against the real
  system and pulls only what is missing.
- A prebuilt **wheel**, not the source tree: `pip install <dir>` fetches a
  build backend from PyPI, `pip install <wheel>` is just an unpack.
- The Oracle Instant Client zips are already vendored in
  [`vendor/db-arsenal/`](vendor/db-arsenal/), so `--oracle` works offline too.

The engine itself has no Python dependencies, so the only wheel that has to
exist is its own. `install.sh` warns when that vendored wheel is older than
the source tree, and `--from-source` overrides it.

### What lands on the box

| path | what |
|---|---|
| `/opt/cronhub/venv` | the runner and exporter |
| `/etc/cronhub/repo.git` | bare mirror of the jobs repo |
| `/etc/cronhub/branches/<branch>/current` | that branch's live tree (symlink) |
| `/etc/cronhub/branches/<branch>/releases/` | last 5 releases, for instant rollback |
| `/etc/cronhub/cronhub.env` | secrets for jobs, `0640`, **never in git** |
| `/etc/cron.d/cronhub` | generated — every edit is overwritten on the next deploy |
| `/var/lib/cronhub/textfile/<branch>/` | one `.prom` per job |
| `/var/log/cronhub/` | `<branch>.<job-id>.log`, rotated daily |

The server needs a read-only deploy key for the jobs repo (it fetches the repo
itself), and the pipeline needs an ssh user whose sudo rights are exactly one
command:

```
deploy ALL=(root) NOPASSWD: /usr/local/bin/cronhub-sync, /usr/local/bin/cronhub-sync *
```

`--deploy-user` writes that line for you.

Point Prometheus at `<host>:9105`. If node_exporter already runs on the box,
you can instead point its `--collector.textfile.directory` at
`/var/lib/cronhub/textfile` and skip the exporter service — the files are
ordinary textfile-collector input. You lose `cronhub_job_info` /
`cronhub_job_enabled` that way, since those come from the job tree rather than
from a run.

## CI

Both pipelines run on a **shell runner** — there is no `image:` anywhere. The
runner host needs only `git`, `python3` with `python3-venv`, and `ssh`. The
engine is not pulled from PyPI either: the jobs pipeline installs the wheel
this repo ships, with `--no-index`.

[`ci/jobs-repo.yml`](ci/jobs-repo.yml) is the shared pipeline. A jobs repo
includes it and holds no pipeline logic of its own:

```yaml
include:
  - project: 'ops/cronhub-exporter-config'
    ref: main
    file: 'ci/jobs-repo.yml'

variables:
  CRONHUB_ENGINE_PATH: ops/cronhub-exporter-config
```

## Upgrading the engine

`install.sh` is idempotent, so the upgrade is the install:

```bash
git pull && sudo ./deploy/install.sh
```

Deliberately not wired to CI: `install.sh` runs as root and installs whatever
source it is handed, so automating it would hand a CI key root on every box.
The jobs pipeline only ever gets `cronhub-sync`, which does exactly one thing.

## Why it fails closed

The properties that matter are the ones the
[integration test](tests/integration.sh) checks on every pipeline:

- **A broken commit never goes live.** The release is extracted aside and
  validated there; if it fails, `current` never moves, the crontab is
  untouched, no half-extracted directory is left behind, and
  `cronhub_deploy_success{branch=...}` goes to 0.
- **A commit from another branch is refused.** Deploying a `Haproxy` sha into
  the `AvisSystem` directory would run those jobs under the wrong label, so
  `merge-base --is-ancestor` rejects it.
- **A running job is never disturbed.** The swap is a rename; the old release
  directory stays on disk, so a job already reading it finishes against a
  consistent tree.
- **A deleted job stops reporting.** Removing a file removes its cron entry
  *and* its `.prom`. The exporter also refuses to serve a `.prom` whose job is
  not in the tree, so a stale file cannot outlive its job even between
  deploys. Removing a whole branch directory takes its metrics with it.
- **A slow job never stacks up.** Each cron line is wrapped in `flock -n`, with
  a per-branch lock name, so an overrunning run makes the next tick skip
  rather than pile a second copy on top.
- **A job that never runs is visible.** `cronhub_job_enabled == 1 unless
  cronhub_job_success` catches a job that is scheduled but has never produced
  a result — the failure mode a scheduler-less design would otherwise hide.
- **You can prove what a box is running.**
  `cronhub_deploy_timestamp_seconds{branch=...,sha=...}` carries the commit.

## Metrics

Metric names are unchanged from the previous version, so the dashboard in
[`grafana/`](grafana/) keeps working. The one label change is `tenant` →
`branch`, in the same position.

| metric | |
|---|---|
| `cronhub_job_value` | the parsed value. `subjob` / `list` labels for multi-value output |
| `cronhub_job_success` | 1 or 0 for the last run |
| `cronhub_job_duration_seconds` | how long the last run took |
| `cronhub_job_last_run_timestamp_seconds` | when it last ran — alert on staleness |
| `cronhub_job_status` | 0 OK, 1 WARNING, 2 CRITICAL against the job's own thresholds |
| `cronhub_job_threshold_red` / `_yellow` / `_direction` | what the dashboard colours by |
| `cronhub_job_info` / `cronhub_job_enabled` | every job in git, whether it has ever run or not |
| `cronhub_config_jobs_total` / `_load_errors` / `cronhub_branches_total` | config health |
| `cronhub_deploy_success` / `_timestamp_seconds` | last deploy per branch, with the commit sha |

Every job series carries `job_id`, `short_id`, `job_name`, `branch`, `folder`
plus whatever is in the job's `labels`.

### The `branch` label

`branch` is which branch of the jobs repo a job came from —
`branch="AvisSystem"`, `branch="Haproxy"`. It is taken from the directory the
job file lives in, so it cannot drift: the schedule states it (`--branch` on
every cron line) and the exporter reads it off the same path.

A job that tries to declare `branch` in its own `labels` is rejected, the same
as `folder` or `job_id`.

Because job ids are scoped by branch, the same `infra/disk-usage.json` can
exist on two branches and produce two distinct series. If you run several
branches on one box, add `branch` to your Grafana joins or scope panels with a
template variable: `label_values(cronhub_job_info, branch)`.

### Alerts worth having

```yaml
- alert: CronhubJobFailing
  expr: cronhub_job_success == 0
  for: 15m

- alert: CronhubJobNeverRan
  expr: cronhub_job_enabled == 1 unless on(job_id, branch) cronhub_job_success
  for: 1h

- alert: CronhubJobStale
  expr: time() - cronhub_job_last_run_timestamp_seconds > 86400
  for: 30m

- alert: CronhubDeployFailed
  expr: cronhub_deploy_success == 0

- alert: CronhubConfigBroken
  expr: cronhub_config_load_errors > 0
```

## Migrating off the old UI

While the old app is still up, as an admin:

```bash
curl -sS -b "$COOKIE" https://cronhub.example.com/admin/export/jobs.json -o export.json
cronhub-migrate export.json ./cronhub-exporter-files/jobs
```

`cronhub-migrate` carries every job's `id` across verbatim. Grafana panels and
Prometheus alerts are keyed on `job_id`, so preserving it is what keeps a job's
history and its dashboard box intact — a re-derived id would look like a brand
new job with no past. Existing `short_id`s are adopted into `short-ids.json`
rather than renumbered.

It reports what it dropped: `retention_days` (Prometheus retention replaces the
sqlite history), `created_at` (git records that now), and `tenant` (replaced by
`branch`, which comes from the branch a job is committed on).

## Developing

```bash
pip install -e ".[dev]"
pytest -q
bash tests/integration.sh .    # exercises the real deploy path under /tmp
```

To see what a job would export, without writing anything:

```bash
cronhub-run --branch AvisSystem examples/cronhub-exporter-files/jobs/infra/queue-depth.json --stdout
```
