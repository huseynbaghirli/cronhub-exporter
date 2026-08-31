#!/usr/bin/env bash
#
# install-job-tools.sh - the client tools jobs actually shell out to.
#
# The old deployment was a container, and its Dockerfile quietly carried
# every one of these. On a VM nothing installs them for you, so without this
# every psql/sqlplus/redis-cli job fails on day one with "command not found".
#
#   sudo ./deploy/install-job-tools.sh              # psql, redis-cli, jq, ...
#   sudo ./deploy/install-job-tools.sh --oracle     # + Oracle Instant Client
#   sudo ./deploy/install-job-tools.sh --python-libs
#
# Anything that has to be on a job's PATH or in its environment is appended
# to /etc/cronhub/cronhub.env, because cron hands a job almost no
# environment and never reads a login shell's profile.

set -euo pipefail

WITH_ORACLE=0
WITH_PYTHON_LIBS=0
ORACLE_VERSION="${ORACLE_VERSION:-19.25}"
ORACLE_ZIP_VERSION="${ORACLE_ZIP_VERSION:-19.25.0.0.0dbru}"
ORACLE_HOME="/usr/lib/oracle/${ORACLE_VERSION}/client64"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARSENAL="${CRONHUB_DB_ARSENAL:-$SRC_DIR/vendor/db-arsenal}"
ENV_FILE=/etc/cronhub/cronhub.env
JOBS_VENV=/opt/cronhub/jobs-venv

while [[ $# -gt 0 ]]; do
  case "$1" in
    --oracle)      WITH_ORACLE=1; shift ;;
    --python-libs) WITH_PYTHON_LIBS=1; shift ;;
    -h|--help)
      sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \?//'
      exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
done

[[ "$(id -u)" -eq 0 ]] || { echo "must run as root" >&2; exit 1; }

log() { printf '[job-tools] %s\n' "$*"; }

# Appends KEY=value to the env file once, so re-running is a no-op.
set_env() {
  local key="$1" value="$2"
  mkdir -p "$(dirname "$ENV_FILE")"
  touch "$ENV_FILE"
  if grep -q "^${key}=" "$ENV_FILE"; then
    sed -i "s|^${key}=.*|${key}=${value}|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"
  fi
}

# Same offline drop zone install.sh uses: vendored RPMs are installed with
# no network call. See deploy/fetch-offline-packages.sh.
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
VENDOR_PKGS="$(vendor_dir || true)"

# Package names differ per family; these are the same tools either way.
if command -v dnf >/dev/null; then
  PKG_FAMILY=rpm
  # `/usr/bin/curl` rather than `curl`: a minimal RHEL install ships
  # curl-minimal, which already provides the binary but conflicts with the
  # full `curl` package. Asking for the file lets dnf see it is satisfied
  # instead of trying to swap the two.
  CLIENT_PACKAGES=(postgresql redis jq /usr/bin/curl wget ca-certificates
                   openssh-clients iputils fontconfig dejavu-sans-fonts liberation-fonts)
  ORACLE_PACKAGES=(unzip libaio)
  PYTHON_BUILD_PACKAGES=(gcc python3-devel libpq-devel)
elif command -v apt-get >/dev/null; then
  PKG_FAMILY=deb
  CLIENT_PACKAGES=(postgresql-client redis-tools jq curl wget ca-certificates
                   openssh-client iputils-ping fontconfig fonts-dejavu-core fonts-liberation)
  ORACLE_PACKAGES=(unzip)
  PYTHON_BUILD_PACKAGES=(python3-venv build-essential libpq-dev python3-dev)
else
  echo "unsupported distro: need dnf or apt-get" >&2
  exit 1
fi

# See the same comment in install.sh: the vendored directory is used as a
# repository, not as a pile of files, so dnf resolves against what the box
# already has instead of conflicting with it.
# See the same comment in install.sh: the vendored directory is used as a
# repository, not as a pile of files, so the package manager resolves against
# what the box already has instead of forcing every download onto it.
setup_offline_repo() {
  if [[ "$PKG_FAMILY" == deb ]]; then
    printf 'deb [trusted=yes] file://%s ./\n' "$1" \
      > /etc/apt/sources.list.d/cronhub-offline.list
    apt-get update -qq \
      -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/cronhub-offline.list \
      -o Dir::Etc::sourceparts=/dev/null \
      -o APT::Get::List-Cleanup=0
  else
    cat > /etc/yum.repos.d/cronhub-offline.repo <<EOF
[cronhub-offline]
name=cronhub vendored packages
baseurl=file://$1
enabled=0
gpgcheck=0
EOF
  fi
}

install_packages() {
  if [[ "$PKG_FAMILY" == rpm ]]; then
    if [[ -n "$VENDOR_PKGS" && -d "$VENDOR_PKGS/repodata" ]]; then
      setup_offline_repo "$VENDOR_PKGS"
      dnf install -y -q --disablerepo='*' --enablerepo=cronhub-offline "$@"
      return
    fi
    dnf install -y -q "$@"
  else
    export DEBIAN_FRONTEND=noninteractive
    if [[ -n "$VENDOR_PKGS" && -f "$VENDOR_PKGS/Packages" ]]; then
      setup_offline_repo "$VENDOR_PKGS"
    else
      apt-get update -qq
    fi
    apt-get install -y -qq --no-install-recommends "$@"
  fi
}

log "installing client tools"
install_packages "${CLIENT_PACKAGES[@]}"

log "installed: psql=$(psql --version 2>/dev/null | head -1), redis-cli=$(redis-cli --version 2>/dev/null)"

# --- Oracle Instant Client + SQL*Plus -------------------------------------
if [[ "$WITH_ORACLE" -eq 1 ]]; then
  log "installing Oracle Instant Client ${ORACLE_VERSION}"
  install_packages "${ORACLE_PACKAGES[@]}"
  if [[ "$PKG_FAMILY" == deb ]]; then
    # Debian's time64 rebuild ships libaio1t64, older releases libaio1;
    # on RHEL it is just `libaio`, already in ORACLE_PACKAGES.
    install_packages libaio1t64 || install_packages libaio1
  fi

  mkdir -p "$ORACLE_HOME/lib" "$ORACLE_HOME/bin"

  fetch() {
    local url="$1" dest="$2" i=1
    while [[ $i -le 12 ]]; do
      curl --connect-timeout 10 --max-time 90 -fsSL -o "$dest" "$url" && return 0
      log "attempt $i failed for $url, retrying in 4s..."
      i=$((i + 1)); sleep 4
    done
    log "giving up on $url"
    return 1
  }

  # vendor/db-arsenal is the offline drop zone: a file present there is used
  # as-is with no network call, which is how this works on a box that cannot
  # reach download.oracle.com.
  get() {
    local name="$1" url="$2"
    if [[ -f "$ARSENAL/$name" ]]; then
      log "using vendored $ARSENAL/$name"
      cp "$ARSENAL/$name" "/tmp/$name"
    else
      log "$name not vendored, downloading..."
      fetch "$url" "/tmp/$name"
    fi
  }

  base_url="https://download.oracle.com/otn_software/linux/instantclient/${ORACLE_VERSION//./}000"
  for part in basic sdk sqlplus; do
    get "instantclient-${part}-linux.x64-${ORACLE_ZIP_VERSION}.zip" \
        "${base_url}/instantclient-${part}-linux.x64-${ORACLE_ZIP_VERSION}.zip"
  done

  unzip -j -o "/tmp/instantclient-basic-linux.x64-${ORACLE_ZIP_VERSION}.zip"   -d "$ORACLE_HOME/lib" >/dev/null
  unzip -j -o "/tmp/instantclient-sdk-linux.x64-${ORACLE_ZIP_VERSION}.zip"     -d "$ORACLE_HOME/lib" >/dev/null
  # sqlplus goes to BOTH: the executable belongs on PATH, and libsqlplus*.so
  # is only found through LD_LIBRARY_PATH.
  unzip -j -o "/tmp/instantclient-sqlplus-linux.x64-${ORACLE_ZIP_VERSION}.zip" -d "$ORACLE_HOME/bin" >/dev/null
  unzip -j -o "/tmp/instantclient-sqlplus-linux.x64-${ORACLE_ZIP_VERSION}.zip" -d "$ORACLE_HOME/lib" >/dev/null
  rm -f /tmp/instantclient-*.zip

  ln -sf "$ORACLE_HOME/lib/libclntsh.so.19.1" "$ORACLE_HOME/lib/libclntsh.so"
  # sqlplus was built against the pre-time64 ABI and asks for libaio.so.1,
  # a soname libaio1t64 no longer ships.
  libaio="$(find /usr/lib -name 'libaio.so.*' -print -quit)"
  if [[ -n "$libaio" ]]; then
    ln -sf "$libaio" /usr/lib/x86_64-linux-gnu/libaio.so.1
  else
    log "WARNING: no libaio.so.* found; sqlplus may fail to start"
  fi
  echo "$ORACLE_HOME/lib" > /etc/ld.so.conf.d/oracle-instantclient.conf
  ldconfig

  set_env ORACLE_HOME "$ORACLE_HOME"
  set_env LD_LIBRARY_PATH "$ORACLE_HOME/lib"
  set_env PATH "$ORACLE_HOME/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
  log "sqlplus: $("$ORACLE_HOME/bin/sqlplus" -v 2>/dev/null | head -2 | tail -1 || echo 'installed')"
fi

# --- python libraries for jobs that shell out to python3 ------------------
if [[ "$WITH_PYTHON_LIBS" -eq 1 ]]; then
  log "installing job python libraries into $JOBS_VENV"
  # Kept separate from the engine's venv on purpose: the exporter and runner
  # stay dependency-free, so a job library upgrade can never break them.
  install_packages "${PYTHON_BUILD_PACKAGES[@]}"
  python3 -m venv "$JOBS_VENV"

  WHEELS="$SRC_DIR/vendor/wheels"
  if compgen -G "$WHEELS/*.whl" >/dev/null; then
    log "installing from vendored wheels in ${WHEELS#"$SRC_DIR"/} (no network needed)"
    "$JOBS_VENV/bin/pip" install --quiet --no-index --find-links "$WHEELS" \
      pandas sqlalchemy psycopg2-binary requests pillow
  else
    "$JOBS_VENV/bin/pip" install --quiet --upgrade pip
    "$JOBS_VENV/bin/pip" install --quiet pandas sqlalchemy psycopg2-binary requests pillow
  fi
  log "jobs can now call $JOBS_VENV/bin/python"
  set_env CRONHUB_JOBS_PYTHON "$JOBS_VENV/bin/python"
fi

chown root:"${CRONHUB_RUN_USER:-cronhub}" "$ENV_FILE" 2>/dev/null || true
chmod 0640 "$ENV_FILE" 2>/dev/null || true

log "done. Job environment lives in $ENV_FILE:"
sed 's/^/    /' "$ENV_FILE"
