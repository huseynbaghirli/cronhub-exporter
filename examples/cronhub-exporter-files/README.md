# cronhub-exporter-files

Every scheduled job we monitor, as a JSON file. Pushing a branch deploys it.
There is no UI and no way to change a job on a server: if it is not in this
repo, it is not running.

```
jobs/
  billing/
    active-subscriptions.json     ->  folder="billing"
    payment-failures.json
  infra/
    queue-depth.json              ->  folder="infra"
    api-health.json
```

## Branches are systems

One branch per monitored system, one set of servers per branch:

| branch | deploys to | its metrics carry |
|---|---|---|
| `AvisSystem` | `CRONHUB_SSH_HOSTS_AvisSystem` | `branch="AvisSystem"` |
| `Haproxy` | `CRONHUB_SSH_HOSTS_Haproxy` | `branch="Haproxy"` |

So a job only reaches the servers of the branch it is committed on, and
Grafana can be scoped with `cronhub_job_value{branch="AvisSystem"}`.

A branch with no `CRONHUB_SSH_HOSTS_<branch>` variable still validates but
does not deploy — that is how a work-in-progress branch behaves.

To add a system: branch off, add its jobs, set the variable, push.

```bash
git checkout -b Haproxy
# add jobs/proxy/backend-health.json
git push -u origin Haproxy
```

The **directory name becomes the `folder` label**, which is what the Grafana
dashboard groups its boxes by. The **filename becomes the job id**
(`billing.active-subscriptions`), which is what Prometheus series and Grafana
panels are keyed on — so renaming a file retires the old series and starts a
new one. Rename deliberately.

## Adding a job

1. Copy `jobs/_template.json` into the right folder under a descriptive
   filename. Files starting with `_` or `.` are ignored, which is why the
   template itself never runs.
2. Fill it in. Your editor validates it as you type — the `$schema` line
   points at `schema/job.schema.json`.
3. Open a merge request. CI loads every file, checks the cron grammar, the
   label names, the regexes, and that no two jobs collide.
4. Merge into the branch for that system. The pipeline fills in `short_id`
   and `$schema` (see below), pushes that back, then tells that branch's
   servers to fetch the exact commit and reconcile themselves. Within a
   minute or two the job is scheduled and its metrics appear.

## Two fields you never fill in

The pipeline writes these on `main` and pushes the result back, so they are
correct in git without anyone counting or looking anything up:

**`short_id`** — the short job number (#12) that used to come from the UI's
database. It is handed out from `short-ids.json` at the repo root, and the
rules there are what make it safe to regenerate from CI:

- numbers are never reused, so a new job can never inherit a retired job's
  identity in a dashboard or an alert
- an assignment is permanent, so deleting a job and re-adding it later gets
  its old number back

Do not renumber or delete entries in `short-ids.json` by hand.

**`$schema`** — the relative path to the schema depends on how deep the job's
folder is (`jobs/x.json` needs `../schema/…`, `jobs/billing/x.json` needs
`../../schema/…`). Copy a job from one folder to another and it is wrong; the
pipeline just fixes it.

Both edits are made in place, so the diff is the one or two lines that
changed — your blank lines, key order and formatting survive.

## What a job looks like

```json
{
  "$schema": "../../schema/job.schema.json",
  "name": "Active subscriptions",
  "description": "Subscriptions currently in a paying state.",
  "cron": "*/10 * * * *",
  "type": "shell",
  "command": "psql -h db01 -d billing -t -A -c \"SELECT count(*) FROM subscriptions WHERE status = 'active'\"",
  "timeout": 120,
  "thresholds": { "red": 500, "yellow": 800, "direction": "below" },
  "labels": { "panelname": "Active subscriptions", "team": "billing" }
}
```

`schema/job.schema.json` documents every field. The ones that matter most:

| field | what it does |
|---|---|
| `cron` | 5-field crontab expression, read in `timezone` (default `Asia/Baku`) |
| `type` | `shell` (a bash script) or `http` (a request) |
| `command` | the script. Runs under `set -euo pipefail`, so it fails on the first failing line |
| `timeout` | seconds before the run is killed. Keep it below the schedule interval |
| `thresholds` | turns the value into `cronhub_job_status`: 0 OK, 1 WARNING, 2 CRITICAL |
| `labels` | extra Prometheus labels. `panelname` overrides the dashboard box title |
| `enabled` | `false` parks a job without deleting its history from git |

## How output becomes metrics

Whatever the command prints on stdout is parsed, in this order:

**A single number** → `cronhub_job_value`.

```
1284
```

**A JSON object** → one series per numeric key. `value` is the primary one;
every other numeric key becomes a `subjob` label.

```json
{ "value": 12, "oldest_seconds": 940 }
```
```
cronhub_job_value{...}                          12
cronhub_job_value{...,subjob="oldest_seconds"}  940
```

**A JSON array of flat objects** → one series per row and column. The first
key labels the row (`list`), every other numeric key becomes a `subjob`.

```json
[ { "branch": "A", "inbound": 5, "outbound": 2 },
  { "branch": "B", "inbound": 1, "outbound": 9 } ]
```
```
cronhub_job_value{...,subjob="inbound",list="A"}   5
cronhub_job_value{...,subjob="outbound",list="A"}  2
cronhub_job_value{...,subjob="inbound",list="B"}   1
cronhub_job_value{...,subjob="outbound",list="B"}  9
```

**Noisy text** → set `value_regex` to pull the number out. A named group
`value` wins, then group 1, then the whole match. With no regex, the first
number in the output is used.

Whether the run *succeeded* is separate from its value: a non-zero exit sets
`cronhub_job_success 0`, and the job's stderr goes to
`/var/log/cronhub/<job-id>.log` on the server.

## Never put a credential in this repo

The repo is the schedule, not the secret store. Passwords, tokens and
connection strings live in `/etc/cronhub/cronhub.env` on the server
(root-owned, `0640`), which is loaded into every job's environment. Commands
should rely on that:

```json
"command": "psql -h db01 -d billing -t -A -c \"SELECT 1\""
```

`PGUSER`/`PGPASSWORD` come from the env file, so the command needs neither.
CI warns when a command looks like it carries an inline credential.

## Testing a job before you merge

```bash
pip install "git+$CRONHUB_ENGINE_REPO@main"
cronhub-validate jobs
```

To see the metrics a job would produce, without writing anything:

```bash
cronhub-run jobs/billing/active-subscriptions.json --stdout
```

## Rolling back

Reverting the commit and merging is the normal path. When you need it faster,
run the `rollback` job in CI with `ROLLBACK_SHA` set to the last good commit,
or on the server directly:

```bash
sudo cronhub-sync <good-sha>
```

The server prints the sha to roll back to at the end of every successful sync,
and `cronhub_deploy_timestamp_seconds{sha="..."}` in Prometheus always shows
which commit a box is actually running.
