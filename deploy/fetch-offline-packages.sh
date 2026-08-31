#!/usr/bin/env bash
#
# fetch-offline-packages.sh - fill vendor/ so a server with no internet can
# be installed from this repo alone.
#
# Run this ONCE on a machine that has internet AND is the same distro and
# release as the target server. Packages are built against a specific libc
# and python, so an Ubuntu 24.04 (noble) server cannot be installed from
# debs downloaded on 22.04 or on Debian:
#
#     ./deploy/fetch-offline-packages.sh                # engine + job tools
#     ./deploy/fetch-offline-packages.sh --python-libs  # + pandas/sqlalchemy/...
#
# Then tar vendor/ across to the server (or commit it) and run install.sh
# there - it finds the packages and installs with no network.
#
# The Oracle Instant Client zips are handled separately and already live in
# vendor/db-arsenal/ - see its README.

set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WITH_PYTHON_LIBS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --python-libs) WITH_PYTHON_LIBS=1; shift ;;
    -h|--help) sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \?//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
done

log() { printf '[fetch] %s\n' "$*"; }

# --- what the engine needs to exist at all --------------------------------
ENGINE_PACKAGES_DEB=(
  python3
  python3-venv        # install.sh builds a venv; Ubuntu splits this out
  python3-pip
  git
  cron                # the cron daemon itself
  util-linux          # flock(1), which every generated cron line uses
  ca-certificates
  sudo                # the deploy pipeline runs `sudo cronhub-sync`
  tar
  unzip
)

# --- what the JOBS need (the old Dockerfile carried all of these) ---------
JOB_PACKAGES_DEB=(
  postgresql-client   # psql
  redis-tools         # redis-cli
  jq
  curl
  wget
  iputils-ping
  openssh-client
  libaio1t64          # Oracle sqlplus links against this on noble
  fontconfig
  fonts-dejavu-core
  fonts-liberation
)

PYTHON_LIB_BUILD_DEB=(build-essential libpq-dev python3-dev)

# --- RHEL variants, kept so this still works if a box is ever moved -------
ENGINE_PACKAGES_RPM=(python3 python3-pip git-core cronie util-linux-core ca-certificates sudo tar unzip)
JOB_PACKAGES_RPM=(postgresql redis jq curl wget iputils openssh-clients libaio fontconfig dejavu-sans-fonts liberation-fonts)
PYTHON_LIB_BUILD_RPM=(gcc python3-devel libpq-devel)

# ==========================================================================
# Debian / Ubuntu
# ==========================================================================
fetch_deb() {
  . /etc/os-release
  local dest="$SRC_DIR/vendor/packages/${ID}-${VERSION_CODENAME}-$(dpkg --print-architecture)"
  log "target: $ID $VERSION_ID ($VERSION_CODENAME), $(dpkg --print-architecture)"
  log "downloading .deb packages into ${dest#"$SRC_DIR"/}"

  # apt-ftparchive (from apt-utils) builds the Packages index that turns a
  # pile of .debs into something apt can resolve against. Without it the
  # only option is `dpkg -i *.deb`, which forces every downloaded package
  # onto the box whether it needs it or not.
  if ! command -v apt-ftparchive >/dev/null; then
    log "installing apt-utils (provides apt-ftparchive)"
    apt-get update -qq
    apt-get install -y -qq apt-utils
  fi

  mkdir -p "$dest"
  apt-get update -qq

  local wanted=("${ENGINE_PACKAGES_DEB[@]}" "${JOB_PACKAGES_DEB[@]}")
  if [[ "$WITH_PYTHON_LIBS" -eq 1 ]]; then
    wanted+=("${PYTHON_LIB_BUILD_DEB[@]}")
  fi

  # The dependency closure is computed rather than taken from
  # `apt-get install --download-only`, because that skips anything already
  # installed on THIS machine - so whatever was needed to run this script
  # (python3, apt-utils) would silently be missing from the bundle, and the
  # server would fail with "Unable to locate package python3".
  log "resolving the dependency closure"
  local closure
  mapfile -t closure < <(
    apt-cache depends --recurse --no-recommends --no-suggests \
      --no-conflicts --no-breaks --no-replaces --no-enhances "${wanted[@]}" \
    | grep '^[a-zA-Z0-9]' | grep -v '^<' | sort -u
  )
  log "${#closure[@]} package(s) in the closure"

  # Downloaded one at a time: the list contains virtual packages that have no
  # .deb of their own, and one of those would abort the whole batch.
  local pkg failed=0
  ( cd "$dest" && for pkg in "${closure[@]}"; do
      apt-get download "$pkg" >/dev/null 2>&1 || failed=$((failed + 1))
    done
    [[ "$failed" -eq 0 ]] || echo "[fetch] $failed virtual/unavailable name(s) skipped" )

  log "building the Packages index"
  ( cd "$dest" && apt-ftparchive packages . > Packages && gzip -9kf Packages )

  DEST="$dest"
}

# ==========================================================================
# RHEL / Rocky / Alma
# ==========================================================================
fetch_rpm() {
  local release arch dest
  release="$(rpm -E %rhel 2>/dev/null || echo unknown)"
  arch="$(uname -m)"
  dest="$SRC_DIR/vendor/packages/rhel${release}-${arch}"
  log "target: RHEL family $release, $arch"

  if ! dnf download --help >/dev/null 2>&1; then
    log "installing dnf-plugins-core (provides 'dnf download')"
    dnf install -y -q dnf-plugins-core
  fi
  command -v createrepo_c >/dev/null || dnf install -y -q createrepo_c

  mkdir -p "$dest"
  dnf download --resolve --alldeps --destdir "$dest" \
    "${ENGINE_PACKAGES_RPM[@]}" "${JOB_PACKAGES_RPM[@]}"

  if [[ "$WITH_PYTHON_LIBS" -eq 1 ]]; then
    dnf download --resolve --alldeps --destdir "$dest" "${PYTHON_LIB_BUILD_RPM[@]}"
  fi

  log "building repository metadata"
  createrepo_c --quiet "$dest"
  DEST="$dest"
}

if command -v apt-get >/dev/null; then
  fetch_deb
elif command -v dnf >/dev/null; then
  fetch_rpm
else
  echo "unsupported distro: need apt-get or dnf" >&2
  exit 1
fi

# ==========================================================================
# python wheels
# ==========================================================================
WHEELS="$SRC_DIR/vendor/wheels"
mkdir -p "$WHEELS"
log "building the cronhub wheel into vendor/wheels"

# A wheel, not the source tree: `pip install <dir>` wants a build backend it
# would have to fetch from PyPI, while `pip install <wheel>` is just an
# unpack. That is the difference between working and not working offline.
rm -f "$WHEELS"/cronhub-*.whl
python3 -m venv /tmp/cronhub-build-venv
/tmp/cronhub-build-venv/bin/pip install --quiet --upgrade pip build
/tmp/cronhub-build-venv/bin/python -m build --wheel --outdir "$WHEELS" "$SRC_DIR"
rm -rf /tmp/cronhub-build-venv "$SRC_DIR/build" "$SRC_DIR"/*.egg-info

if [[ "$WITH_PYTHON_LIBS" -eq 1 ]]; then
  log "downloading job python libraries into vendor/wheels"
  python3 -m pip download --dest "$WHEELS" \
    pandas sqlalchemy psycopg2-binary requests pillow
fi

# --- report ---------------------------------------------------------------
PKG_COUNT=$(find "$DEST" -name '*.deb' -o -name '*.rpm' | wc -l)
cat <<EOF

[fetch] done.

  packages : $PKG_COUNT file(s), $(du -sh "$DEST" | cut -f1) in
             ${DEST#"$SRC_DIR"/}/
  wheels   : $(find "$WHEELS" -name '*.whl' | wc -l) file(s), $(du -sh "$WHEELS" | cut -f1) in
             vendor/wheels/

Copy this repo to the server and run, as root:

  ./deploy/install.sh --config-repo <url> --deploy-user deploy
  ./deploy/install-job-tools.sh --oracle

Both find vendor/ and install from it with no network access.
EOF
