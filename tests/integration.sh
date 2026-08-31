#!/usr/bin/env bash
# Integration test for the deploy path: install the engine, deploy two
# branches of a throwaway jobs repo, run a generated cron line for real, and
# prove a broken commit is refused.
#
#   bash tests/integration.sh <source-dir>
#
# Every path is redirected under $ROOT, so this can run on a developer's
# machine without touching /etc, /var or the package set. CI runs it on a
# shell runner.

set -euo pipefail

ROOT=/tmp/cronhub-itest
SRC="${1:?usage: integration.sh <source-dir>}"

rm -rf "$ROOT"
mkdir -p "$ROOT"/{textfile,locks,logs,state,etc}

export CRONHUB_BRANCHES_DIR="$ROOT/etc/branches"
export CRONHUB_MIRROR_DIR="$ROOT/etc/repo.git"
export CRONHUB_TEXTFILE_DIR="$ROOT/textfile"
export CRONHUB_LOCK_DIR="$ROOT/locks"
export CRONHUB_LOG_DIR="$ROOT/logs"
export CRONHUB_STATE_DIR="$ROOT/state"
export CRONHUB_CRON_FILE="$ROOT/etc/cron.d-cronhub"
export CRONHUB_VENV_BIN="$ROOT/venv/bin"
export CRONHUB_RUN_USER="$(id -un)"
export CRONHUB_RUN_BIN="$ROOT/venv/bin/cronhub-run"

command -v /usr/bin/flock >/dev/null || { echo "FAIL: /usr/bin/flock missing"; exit 1; }
echo "== flock present =="

# --- build the runner exactly as install.sh does --------------------------
python3 -m venv "$ROOT/venv"
"$ROOT/venv/bin/pip" install --quiet --upgrade pip

# Install the way a server does: a prebuilt wheel with --no-index. The
# vendored copy is tried first so this whole test can run on a box with no
# network, exactly like the real install.
VENDORED_WHEEL="$(ls -1 "$SRC"/vendor/wheels/cronhub-*.whl 2>/dev/null | sort -V | tail -1 || true)"
# Same staleness guard install.sh applies: a vendored wheel older than the
# source would make this test pass against code nobody is going to ship.
if [[ -n "$VENDORED_WHEEL" ]] \
   && [[ -n "$(find "$SRC/cronhub" -name '*.py' -newer "$VENDORED_WHEEL" -print -quit 2>/dev/null)" ]]; then
  echo "== vendored wheel is older than cronhub/, ignoring it =="
  VENDORED_WHEEL=""
fi

if [[ -n "$VENDORED_WHEEL" ]]; then
  "$ROOT/venv/bin/pip" install --quiet --no-index --force-reinstall "$VENDORED_WHEEL"
  echo "== engine installed from the vendored wheel, --no-index (offline path) =="
elif "$ROOT/venv/bin/pip" install --quiet build 2>/dev/null; then
  "$ROOT/venv/bin/python" -m build --wheel --outdir "$ROOT/wheels" "$SRC" >/dev/null
  "$ROOT/venv/bin/pip" install --quiet --no-index --force-reinstall "$ROOT"/wheels/cronhub-*.whl
  echo "== engine installed from a freshly built wheel, --no-index =="
else
  "$ROOT/venv/bin/pip" install --quiet "$SRC"
  echo "== engine installed from source =="
fi

for cmd in cronhub-run cronhub-render cronhub-validate cronhub-exporter cronhub-fixup cronhub-migrate; do
  [[ -x "$ROOT/venv/bin/$cmd" ]] || { echo "FAIL: $cmd not installed"; exit 1; }
done
install -m 0755 "$SRC/deploy/cronhub-sync" "$ROOT/cronhub-sync"
echo "== all 6 entry points present =="

# --- stand up a fake jobs repo with two branches --------------------------
export GIT_AUTHOR_NAME=CI GIT_AUTHOR_EMAIL=ci@example.com
export GIT_COMMITTER_NAME=CI GIT_COMMITTER_EMAIL=ci@example.com

REPO="$ROOT/srv/jobs-repo"
mkdir -p "$REPO/jobs/billing" "$REPO/jobs/infra"
cat > "$REPO/jobs/billing/active-subs.json" <<'J'
{"name":"Active subscriptions","cron":"*/10 * * * *","type":"shell",
 "command":"echo 1284","thresholds":{"red":500,"yellow":800,"direction":"below"}}
J
cat > "$REPO/jobs/infra/disk-usage.json" <<'J'
{"name":"Disk usage","cron":"*/5 * * * *","type":"shell","command":"echo 42"}
J
git -C "$REPO" init -q -b AvisSystem
git -C "$REPO" add -A
git -C "$REPO" commit -qm "initial jobs"
AVIS_SHA=$(git -C "$REPO" rev-parse HEAD)

# a second system, deliberately reusing infra/disk-usage.json
git -C "$REPO" checkout -q -b Haproxy
rm -rf "$REPO/jobs/billing"
cat > "$REPO/jobs/infra/disk-usage.json" <<'J'
{"name":"Disk usage","cron":"*/5 * * * *","type":"shell","command":"echo 77"}
J
git -C "$REPO" add -A
git -C "$REPO" commit -qm "haproxy jobs"
HAPROXY_SHA=$(git -C "$REPO" rev-parse HEAD)
git -C "$REPO" checkout -q AvisSystem
echo "== jobs repo: AvisSystem@${AVIS_SHA:0:8} Haproxy@${HAPROXY_SHA:0:8} =="

git clone -q --mirror "$REPO" "$CRONHUB_MIRROR_DIR"

# --- deploy branch 1 ------------------------------------------------------
echo; echo "===== DEPLOY AvisSystem ====="
"$ROOT/cronhub-sync" AvisSystem "$AVIS_SHA"

BRANCH_DIR="$CRONHUB_BRANCHES_DIR/AvisSystem"
[[ -d "$BRANCH_DIR" ]] || { echo "FAIL: branch directory not created"; exit 1; }
[[ -L "$BRANCH_DIR/current" ]] || { echo "FAIL: current is not a symlink"; exit 1; }
[[ -d "$BRANCH_DIR/current/jobs" ]] || { echo "FAIL: no jobs in the release"; exit 1; }
[[ ! -e "$BRANCH_DIR/current/.git" ]] || { echo "FAIL: release contains a .git"; exit 1; }
grep -q "billing.active-subs" "$CRONHUB_CRON_FILE" || { echo "FAIL: job missing"; exit 1; }
echo "PASS: per-branch directory created, current -> releases/<sha>, no .git inside"

# The cron line must name the SYMLINK, not the release it happens to point at.
# A resolved path would pin the schedule to one release and undo the swap.
grep -q "/AvisSystem/current/jobs/" "$CRONHUB_CRON_FILE" \
  || { echo "FAIL: cron line does not use the current symlink"; exit 1; }
grep -q "/releases/" "$CRONHUB_CRON_FILE" \
  && { echo "FAIL: cron line pins a specific release"; exit 1; }
echo "PASS: cron lines point at <branch>/current, never at a release"

echo; echo "----- generated crontab -----"
cat "$CRONHUB_CRON_FILE"

# --- deploy branch 2 alongside it ----------------------------------------
echo; echo "===== DEPLOY Haproxy (alongside, not instead) ====="
"$ROOT/cronhub-sync" Haproxy "$HAPROXY_SHA"

[[ -d "$CRONHUB_BRANCHES_DIR/Haproxy/current/jobs" ]] || { echo "FAIL: Haproxy not deployed"; exit 1; }
# the first branch must be untouched by the second deploy
[[ -f "$CRONHUB_BRANCHES_DIR/AvisSystem/current/jobs/billing/active-subs.json" ]] \
  || { echo "FAIL: deploying Haproxy disturbed AvisSystem"; exit 1; }
grep -q "branch: AvisSystem" "$CRONHUB_CRON_FILE" || { echo "FAIL: AvisSystem gone from crontab"; exit 1; }
grep -q "branch: Haproxy" "$CRONHUB_CRON_FILE" || { echo "FAIL: Haproxy not in crontab"; exit 1; }
echo "PASS: both branches live side by side, neither switched under the other"

# the same job id on both branches must not share a lock or a log
grep -q "locks/AvisSystem.infra.disk-usage.lock" "$CRONHUB_CRON_FILE" \
  || { echo "FAIL: AvisSystem lock name wrong"; exit 1; }
grep -q "locks/Haproxy.infra.disk-usage.lock" "$CRONHUB_CRON_FILE" \
  || { echo "FAIL: Haproxy lock name wrong"; exit 1; }
echo "PASS: the shared job id gets a separate lock and log per branch"

# --- run one generated cron line per branch, verbatim ---------------------
echo; echo "===== executing generated cron lines verbatim ====="
run_line() {
  local pattern="$1"
  local cmd
  cmd=$(grep -m1 "$pattern" "$CRONHUB_CRON_FILE" \
        | sed "s|^[^ ]* [^ ]* [^ ]* [^ ]* [^ ]* $CRONHUB_RUN_USER ||")
  echo "\$ $cmd"
  bash -c "$cmd"
}
run_line "AvisSystem.infra.disk-usage.lock"
run_line "Haproxy.infra.disk-usage.lock"

AVIS_PROM="$CRONHUB_TEXTFILE_DIR/AvisSystem/infra.disk-usage.prom"
HAP_PROM="$CRONHUB_TEXTFILE_DIR/Haproxy/infra.disk-usage.prom"
[[ -f "$AVIS_PROM" && -f "$HAP_PROM" ]] || { echo "FAIL: per-branch .prom files missing"; exit 1; }
grep -q 'branch="AvisSystem"' "$AVIS_PROM" || { echo "FAIL: wrong branch label"; exit 1; }
grep -q 'branch="Haproxy"'    "$HAP_PROM"  || { echo "FAIL: wrong branch label"; exit 1; }
grep -q ' 42' "$AVIS_PROM" || { echo "FAIL: AvisSystem got the wrong job body"; exit 1; }
grep -q ' 77' "$HAP_PROM"  || { echo "FAIL: Haproxy got the wrong job body"; exit 1; }
echo "PASS: same job id on two branches produced two distinct, correctly labelled series"

# --- a deploy must not disturb a job that is already running --------------
echo; echo "===== deploy while a job is mid-run ====="
JOB_FILE="$CRONHUB_BRANCHES_DIR/AvisSystem/current/jobs/infra/disk-usage.json"
OLD_RELEASE="$(readlink -f "$CRONHUB_BRANCHES_DIR/AvisSystem/current")"
# hold the file open the way a slow job would
( exec 9< "$JOB_FILE"; sleep 4; cat <&9 >/dev/null ) &
HOLDER=$!
sleep 0.5

git -C "$REPO" checkout -q AvisSystem
echo '{"name":"Disk usage","cron":"*/5 * * * *","type":"shell","command":"echo 99"}' \
  > "$REPO/jobs/infra/disk-usage.json"
git -C "$REPO" add -A
git -C "$REPO" commit -qm "change disk job"
NEW_SHA=$(git -C "$REPO" rev-parse HEAD)
"$ROOT/cronhub-sync" AvisSystem "$NEW_SHA"

wait "$HOLDER"
NEW_RELEASE="$(readlink -f "$CRONHUB_BRANCHES_DIR/AvisSystem/current")"
[[ "$OLD_RELEASE" != "$NEW_RELEASE" ]] || { echo "FAIL: the release did not move"; exit 1; }
[[ -d "$OLD_RELEASE" ]] || { echo "FAIL: the old release vanished under a running job"; exit 1; }
grep -q "echo 99" "$NEW_RELEASE/jobs/infra/disk-usage.json" || { echo "FAIL: new release has old content"; exit 1; }
grep -q "echo 42" "$OLD_RELEASE/jobs/infra/disk-usage.json" || { echo "FAIL: the old release was rewritten in place"; exit 1; }
echo "PASS: the swap left the running job's tree intact and untouched"

# --- the lock really serialises a job against itself ----------------------
echo; echo "===== overlap protection ====="
LOCK="$CRONHUB_LOCK_DIR/test.lock"
( /usr/bin/flock -n "$LOCK" sleep 3 ) &
sleep 0.4
if /usr/bin/flock -n "$LOCK" true; then
  echo "FAIL: second run acquired the lock"; exit 1
fi
wait
echo "PASS: a second run is skipped while the first is still going"

# --- a sha from another branch must be refused ---------------------------
echo; echo "===== cross-branch sha must be refused ====="
if "$ROOT/cronhub-sync" AvisSystem "$HAPROXY_SHA" 2>/dev/null; then
  echo "FAIL: accepted a commit from a different branch"; exit 1
fi
grep -q "echo 99" "$CRONHUB_BRANCHES_DIR/AvisSystem/current/jobs/infra/disk-usage.json" \
  || { echo "FAIL: AvisSystem was modified by the refused deploy"; exit 1; }
echo "PASS: a commit belonging to another branch cannot be deployed here"

# --- a broken commit must NOT go live -------------------------------------
echo; echo "===== broken commit must be refused ====="
cat > "$REPO/jobs/infra/broken.json" <<'J'
{"name":"Broken","cron":"not a cron","type":"shell","command":"echo 1"}
J
git -C "$REPO" add -A
git -C "$REPO" commit -qm "break it"
BAD_SHA=$(git -C "$REPO" rev-parse HEAD)

BEFORE=$(readlink -f "$CRONHUB_BRANCHES_DIR/AvisSystem/current")
CRON_BEFORE=$(sha256sum "$CRONHUB_CRON_FILE" | cut -d' ' -f1)
if "$ROOT/cronhub-sync" AvisSystem "$BAD_SHA" 2>/dev/null; then
  echo "FAIL: sync accepted a broken commit"; exit 1
fi
[[ "$(readlink -f "$CRONHUB_BRANCHES_DIR/AvisSystem/current")" == "$BEFORE" ]] \
  || { echo "FAIL: current moved to the broken release"; exit 1; }
[[ "$(sha256sum "$CRONHUB_CRON_FILE" | cut -d' ' -f1)" == "$CRON_BEFORE" ]] \
  || { echo "FAIL: crontab changed on a failed deploy"; exit 1; }
# no half-extracted release left lying around
[[ -z "$(find "$CRONHUB_BRANCHES_DIR/AvisSystem/releases" -maxdepth 1 -name '*.staging.*' -print -quit)" ]] \
  || { echo "FAIL: a staging release was left behind"; exit 1; }
grep -q 'cronhub_deploy_success{branch="AvisSystem"} 0' "$CRONHUB_TEXTFILE_DIR/_sync.prom" \
  || { echo "FAIL: failed deploy not reported as a metric"; exit 1; }
grep -q 'cronhub_deploy_success{branch="Haproxy"} 1' "$CRONHUB_TEXTFILE_DIR/_sync.prom" \
  || { echo "FAIL: the other branch's deploy record was clobbered"; exit 1; }
echo "PASS: broken commit refused, machine untouched, per-branch failure exported"

# --- deleting a job removes its schedule AND its series -------------------
echo; echo "===== delete a job ====="
git -C "$REPO" rm -q jobs/infra/broken.json jobs/billing/active-subs.json
git -C "$REPO" commit -qm "retire active-subs"
DEL_SHA=$(git -C "$REPO" rev-parse HEAD)
"$ROOT/cronhub-sync" AvisSystem "$DEL_SHA"

grep -q "billing.active-subs" "$CRONHUB_CRON_FILE" && { echo "FAIL: cron entry survived"; exit 1; }
[[ -f "$CRONHUB_TEXTFILE_DIR/AvisSystem/billing.active-subs.prom" ]] && { echo "FAIL: .prom survived"; exit 1; }
[[ -f "$CRONHUB_TEXTFILE_DIR/_sync.prom" ]] || { echo "FAIL: _sync.prom was pruned"; exit 1; }
[[ -f "$HAP_PROM" ]] || { echo "FAIL: the other branch's metrics were pruned"; exit 1; }
echo "PASS: deleting a job removed its schedule and its series, other branch untouched"

# --- what Prometheus would scrape ----------------------------------------
echo; echo "===== /metrics ====="
"$ROOT/venv/bin/cronhub-exporter" --once | grep -v '^#'

SERIES=$("$ROOT/venv/bin/cronhub-exporter" --once | grep -c '^cronhub_job_')
TAGGED=$("$ROOT/venv/bin/cronhub-exporter" --once | grep '^cronhub_job_' | grep -c 'branch="')
[[ "$SERIES" -gt 0 && "$SERIES" -eq "$TAGGED" ]] \
  || { echo "FAIL: $((SERIES - TAGGED)) of $SERIES series have no branch label"; exit 1; }
echo "PASS: all $SERIES job series carry a branch label"

# --- rollback -------------------------------------------------------------
echo; echo "===== ROLLBACK ====="
"$ROOT/cronhub-sync" AvisSystem "$AVIS_SHA"
grep -q "billing.active-subs" "$CRONHUB_CRON_FILE" || { echo "FAIL: rollback did not restore the job"; exit 1; }
echo "PASS: rollback by sha restores the previous schedule"

echo; echo "ALL INTEGRATION CHECKS PASSED"
