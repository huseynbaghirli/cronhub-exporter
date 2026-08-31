#!/usr/bin/env bash
#
# install.sh - bootstrap (or upgrade) cronhub on a Linux VM.
#
# Idempotent: safe to re-run, which is also how the engine pipeline ships a
# new version of the runner.
#
#   sudo ./deploy/install.sh --config-repo git@gitlab.example.com:ops/cronhub-jobs.git
#
# Afterwards the box has:
#   /opt/cronhub/venv          the runner + exporter
#   /etc/cronhub/config        the jobs config repo checkout
#   /etc/cronhub/cronhub.env   secrets for jobs (root-only, never in git)
#   /etc/cron.d/cronhub        generated - do not edit
#   /var/lib/cronhub/textfile  one .prom per job
#   /var/log/cronhub           one log per job
#   cronhub-exporter.service   serving :9105/metrics

set -euo pipefail

CONFIG_REPO=""
GIT_REF="${CRONHUB_GIT_REF:-main}"
RUN_USER="${CRONHUB_RUN_USER:-cronhub}"
DEPLOY_USER="${CRONHUB_DEPLOY_USER:-}"
PREFIX="${CRONHUB_PREFIX:-/opt/cronhub}"
FROM_SOURCE=0
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<EOF
usage: sudo $0 [options]

  --config-repo URL   git URL of the jobs config repo (cloned on first run)
  --ref REF           branch to deploy first (default: $GIT_REF). More
                      branches can be added later with:
                        sudo cronhub-sync <branch>
  --deploy-user USER  ssh user the pipeline logs in as; gets sudo rights for
                      cronhub-sync only
  --run-user USER     unix user the jobs run as (default: $RUN_USER)
  --from-source       ignore vendor/wheels and install the current source tree
                      (needs network; use after editing the engine)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config-repo) CONFIG_REPO="$2"; shift 2 ;;
    --ref)         GIT_REF="$2"; shift 2 ;;
    --deploy-user) DEPLOY_USER="$2"; shift 2 ;;
    --run-user)    RUN_USER="$2"; shift 2 ;;
    --from-source) FROM_SOURCE=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ "$(id -u)" -ne 0 ]]; then
  echo "install.sh must run as root" >&2
  exit 1
fi

log() { printf '[install] %s\n' "$*"; }

# --- packages -------------------------------------------------------------
# vendor/packages/<distro>/ is the offline drop zone, same idea as
# vendor/db-arsenal: if the RPMs are already there they are used as-is with
# no network call, which is the only way this works on an air-gapped box.
# Populate it with deploy/fetch-offline-packages.sh on a connected machine of
# the same distro and major version.
vendor_dir() {
  local d
  for d in "$SRC_DIR"/vendor/packages/*/; do
    [[ -d "$d" ]] || continue
    if compgen -G "${d}*.deb" >/dev/null || compgen -G "${d}*.rpm" >/dev/null; then
      echo "${d%/}"
      return 0
    fi
  done
  return 1
}

# Points dnf at the vendored directory as a proper repository.
#
# Installing the RPM files directly (`dnf install *.rpm`) forces the whole
# downloaded closure onto the box, including base packages it already has in
# a different variant - which fails with "coreutils conflicts with
# coreutils-single" and "curl conflicts with curl-minimal" on a minimal
# install. As a repository, dnf resolves against what is actually installed
# and pulls only what is missing.
setup_offline_repo_apt() {
  # [trusted=yes] because these are our own files off local disk, not a
  # signed mirror. `./` is the flat-repository form: the Packages index sits
  # next to the .debs rather than under dists/.
  printf 'deb [trusted=yes] file://%s ./\n' "$1" \
    > /etc/apt/sources.list.d/cronhub-offline.list
  # -o Dir::Etc::sourcelist limits the update to just this file, so apt does
  # not time out trying to reach mirrors the box cannot see.
  apt-get update -qq \
    -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/cronhub-offline.list \
    -o Dir::Etc::sourceparts=/dev/null \
    -o APT::Get::List-Cleanup=0
}

setup_offline_repo_dnf() {
  cat > /etc/yum.repos.d/cronhub-offline.repo <<EOF
[cronhub-offline]
name=cronhub vendored packages
baseurl=file://$1
enabled=0
gpgcheck=0
EOF
}

log "installing system packages"
VENDOR_PKGS="$(vendor_dir || true)"
ENGINE_PACKAGES_DEB=(python3 python3-venv python3-pip git cron util-linux ca-certificates sudo)
ENGINE_PACKAGES_RPM=(python3 python3-pip git-core cronie util-linux-core ca-certificates sudo)

if command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  if [[ -n "$VENDOR_PKGS" && -f "$VENDOR_PKGS/Packages" ]]; then
    log "using vendored packages from ${VENDOR_PKGS#"$SRC_DIR"/} (no network needed)"
    setup_offline_repo_apt "$VENDOR_PKGS"
    apt-get install -y -qq --no-install-recommends "${ENGINE_PACKAGES_DEB[@]}"
  elif [[ -n "$VENDOR_PKGS" ]]; then
    log "vendored .debs found but no Packages index - re-run"
    log "deploy/fetch-offline-packages.sh to generate it"
    exit 1
  else
    log "no vendored packages found, installing from the configured mirrors"
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends "${ENGINE_PACKAGES_DEB[@]}"
  fi
  systemctl enable --now cron
elif command -v dnf >/dev/null; then
  if [[ -n "$VENDOR_PKGS" && -d "$VENDOR_PKGS/repodata" ]]; then
    log "using vendored packages from ${VENDOR_PKGS#"$SRC_DIR"/} (no network needed)"
    setup_offline_repo_dnf "$VENDOR_PKGS"
    # --disablerepo='*' so dnf never reaches for a mirror it cannot see
    dnf install -y -q --disablerepo='*' --enablerepo=cronhub-offline "${ENGINE_PACKAGES_RPM[@]}"
  else
    log "no vendored packages found, installing from the configured repos"
    dnf install -y -q "${ENGINE_PACKAGES_RPM[@]}"
  fi
  systemctl enable --now crond
else
  echo "unsupported distro: need apt-get or dnf" >&2
  exit 1
fi

# RHEL 9's default python3 is 3.9, which is enough (the engine is written to
# run on it), but a newer interpreter is preferred when the box has one.
pick_python() {
  local cand ver
  for cand in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
    command -v "$cand" >/dev/null || continue
    ver="$("$cand" -c 'import sys; print("%d%02d" % sys.version_info[:2])' 2>/dev/null)" || continue
    if [[ -n "$ver" && "$ver" -ge 309 ]]; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

PYTHON="$(pick_python)" || {
  echo "no python 3.9+ interpreter found" >&2
  exit 1
}
log "using $("$PYTHON" -V) at $(command -v "$PYTHON")"

# --- users and directories ------------------------------------------------
if ! id -u "$RUN_USER" >/dev/null 2>&1; then
  log "creating system user $RUN_USER"
  useradd --system --create-home --home-dir "/var/lib/$RUN_USER" \
          --shell /usr/sbin/nologin "$RUN_USER"
fi

install -d -m 0755 -o root      -g root      /etc/cronhub
install -d -m 0755 -o root      -g root      "$PREFIX"
install -d -m 0755 -o "$RUN_USER" -g "$RUN_USER" /var/lib/cronhub
install -d -m 0755 -o "$RUN_USER" -g "$RUN_USER" /var/lib/cronhub/textfile
install -d -m 0755 -o "$RUN_USER" -g "$RUN_USER" /var/lib/cronhub/locks
install -d -m 0755 -o "$RUN_USER" -g "$RUN_USER" /var/log/cronhub

# Secrets for jobs. Root-writable, readable by the job user, never in git.
if [[ ! -f /etc/cronhub/cronhub.env ]]; then
  log "creating /etc/cronhub/cronhub.env"
  cat > /etc/cronhub/cronhub.env <<'EOF'
# Environment for every job. Root-owned, readable by the cronhub user.
# This file is NOT in git - it is where credentials belong.
#
# PGHOST=
# PGPORT=5432
# PGUSER=
# PGPASSWORD=
# ORACLE_HOME=/usr/lib/oracle/19.25/client64
# LD_LIBRARY_PATH=/usr/lib/oracle/19.25/client64/lib
EOF
fi
chown root:"$RUN_USER" /etc/cronhub/cronhub.env
chmod 0640 /etc/cronhub/cronhub.env

# --- the runner itself ----------------------------------------------------
log "installing the cronhub package into $PREFIX/venv"
if [[ ! -d "$PREFIX/venv" ]]; then
  "$PYTHON" -m venv "$PREFIX/venv"
fi

# A prebuilt wheel installs with no build step and no network. Installing
# from the source tree instead makes pip fetch a build backend from PyPI,
# which is exactly what an air-gapped box cannot do.
WHEEL=""
if [[ "$FROM_SOURCE" -eq 0 ]]; then
  WHEEL="$(ls -1 "$SRC_DIR"/vendor/wheels/cronhub-*.whl 2>/dev/null | sort -V | tail -1 || true)"
fi

if [[ -n "$WHEEL" ]]; then
  # The vendored wheel is a snapshot. If the source tree has moved on since
  # it was built, installing it would silently ship the old engine - so say
  # so loudly rather than leaving someone to debug a fix that "did not take".
  if [[ -n "$(find "$SRC_DIR/cronhub" -name '*.py' -newer "$WHEEL" -print -quit 2>/dev/null)" ]]; then
    log "WARNING: $(basename "$WHEEL") is older than the source in cronhub/."
    log "         Rebuild it (python3 -m build --wheel --outdir vendor/wheels .)"
    log "         or re-run with --from-source to install the current code."
  fi
  log "installing vendored wheel $(basename "$WHEEL")"
  "$PREFIX/venv/bin/pip" install --quiet --no-index --force-reinstall "$WHEEL"
else
  log "installing from source (needs network for the build backend)"
  "$PREFIX/venv/bin/pip" install --quiet --upgrade pip
  "$PREFIX/venv/bin/pip" install --quiet --upgrade "$SRC_DIR"
fi

install -m 0755 "$SRC_DIR/deploy/cronhub-sync" /usr/local/bin/cronhub-sync
for cmd in cronhub-run cronhub-render cronhub-validate cronhub-exporter cronhub-fixup cronhub-migrate; do
  ln -sf "$PREFIX/venv/bin/$cmd" "/usr/local/bin/$cmd"
done

# --- config repo ----------------------------------------------------------
# A bare mirror, not a working copy. Every branch deployed on this box is
# extracted out of it into its own directory, so there is never a checkout to
# switch and no branch can be pulled out from under a running job.
install -d -m 0755 -o root -g root /etc/cronhub/branches

if [[ -n "$CONFIG_REPO" ]]; then
  if [[ ! -d /etc/cronhub/repo.git ]]; then
    log "mirroring the jobs repo into /etc/cronhub/repo.git"
    git clone --quiet --mirror "$CONFIG_REPO" /etc/cronhub/repo.git
  else
    log "jobs repo mirror already present, updating its remote"
    git --git-dir=/etc/cronhub/repo.git remote set-url origin "$CONFIG_REPO"
  fi
elif [[ ! -d /etc/cronhub/repo.git ]]; then
  log "no --config-repo given; mirror it before the first sync with:"
  log "  git clone --mirror <url> /etc/cronhub/repo.git"
fi

# --- systemd, logrotate, sudoers -----------------------------------------
log "installing the exporter service"
install -d -m 0755 /etc/systemd/system /etc/logrotate.d
sed -e "s|@PREFIX@|$PREFIX|g" -e "s|@RUN_USER@|$RUN_USER|g" \
  "$SRC_DIR/deploy/systemd/cronhub-exporter.service" \
  > /etc/systemd/system/cronhub-exporter.service

install -m 0644 "$SRC_DIR/deploy/logrotate/cronhub" /etc/logrotate.d/cronhub

if [[ -n "$DEPLOY_USER" ]]; then
  log "granting $DEPLOY_USER sudo rights for cronhub-sync"
  install -d -m 0750 /etc/sudoers.d
  # Deliberately narrow: the pipeline's ssh key can reconcile the machine
  # and nothing else.
  printf '%s ALL=(root) NOPASSWD: /usr/local/bin/cronhub-sync, /usr/local/bin/cronhub-sync *\n' \
    "$DEPLOY_USER" > /etc/sudoers.d/cronhub-deploy
  chmod 0440 /etc/sudoers.d/cronhub-deploy
  visudo -cf /etc/sudoers.d/cronhub-deploy >/dev/null
fi

systemctl daemon-reload
systemctl enable --now cronhub-exporter

# --- first reconcile ------------------------------------------------------
if [[ -d /etc/cronhub/repo.git ]]; then
  log "deploying branch '$GIT_REF'"
  /usr/local/bin/cronhub-sync "$GIT_REF"
fi

log "done"
log "metrics:  curl -s localhost:9105/metrics | head"
log "jobs:     curl -s localhost:9105/jobs"
