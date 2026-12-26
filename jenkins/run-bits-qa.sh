#!/bin/bash
# Run from a dedicated Jenkins Freestyle workspace. No sudo/FUSE required.
set -e -o pipefail

: "${WORKSPACE:?}"
: "${PACKAGE:?}"
: "${ARCHITECTURE:?}"
: "${PACKAGE_HASH:?}"
: "${SYSTEM_EXTERNALS_HASH:?}"
[[ "$PACKAGE" =~ ^CMSSW_[A-Za-z0-9_]+$ ]]
[[ "$ARCHITECTURE" =~ ^[A-Za-z0-9_]+$ ]]
[[ "$PACKAGE_HASH" =~ ^[a-f0-9]{40}$ ]]
[[ "$SYSTEM_EXTERNALS_HASH" =~ ^[a-f0-9]{40}$ ]]
export STORE_BUCKET="${STORE_BUCKET:-bitsrep}"
export JOBS="${JOBS:-16}"
export QA_TESTS="${QA_TESTS-unit}"
export CMS_BOT_REF="${CMS_BOT_REF:-03bb4ba33d881a0263ca4a4fc9b71419bb908f9f}"
export TEST_FLAVOR="${TEST_FLAVOR:-}"
[[ "$STORE_BUCKET" =~ ^[a-z0-9][a-z0-9.-]*$ ]]
[[ "$JOBS" =~ ^[1-9][0-9]*$ ]]
[[ "$QA_TESTS" =~ ^[a-zA-Z0-9_,]*$ ]]

if [[ "${1:-}" != --inside ]]; then
  cd "$WORKSPACE"
  # The job uses a fresh workspace for every run. Fetch the complete bot tree:
  # runTests.py imports other modules and invokes sibling scripts.
  git init cms-bot
  git -C cms-bot remote add origin https://github.com/cms-sw/cms-bot.git
  git -C cms-bot fetch --depth 1 origin "$CMS_BOT_REF"
  git -C cms-bot checkout --detach FETCH_HEAD
  export DOCKER_IMG=cmssw USE_SINGULARITY=true CMSCI_RUN_ON_HOST=false
  export EXTRA_MOUNTS="${EXTRA_MOUNTS:+$EXTRA_MOUNTS,}$(realpath "$WORKSPACE"):/bits"
  # Preserve the stock launcher (grid mounts, proxy, GPU and container settings).
  exec "$WORKSPACE/cms-bot/docker_launcher.sh" \
    /bin/bash /bits/bits-ci-cms-scripts/jenkins/run-bits-qa.sh --inside
fi

export WORKSPACE=/bits WORKDIR=/bits
cd "$WORKSPACE"
export SCRAM_ARCH="$ARCHITECTURE" CMS_SW_INSTALL_DIR=/bits
export CMS_BOT_DIR=/bits/cms-bot
export IB_TEST_TYPE="${IB_TEST_TYPE:-$TEST_FLAVOR}"

# Python's S3 metadata requests use botocore; make uses curl for downloads.
# Do not activate the installer venv in the CMSSW runtime.
installer_python=python3
if [[ -n "${AWS_ACCESS_KEY_ID:-}" && -n "${AWS_SECRET_ACCESS_KEY:-}" ]] && ! python3 -c 'import botocore.session'; then
  python3 -m venv /bits/.qa-venv
  /bits/.qa-venv/bin/python -m pip install --disable-pip-version-check botocore
  installer_python=/bits/.qa-venv/bin/python
fi
# system-externals is deliberately excluded from the generated runtime closure.
# Install it first, into the same /bits root, before relocating CMSSW.
"$installer_python" /bits/bits-ci-cms-scripts/meta2mk.py \
  --package system-externals --architecture "$ARCHITECTURE" --hash "$SYSTEM_EXTERNALS_HASH" \
  --store "b3://$STORE_BUCKET" --outdir /bits
make -C /bits -j1 SHELL=/bin/bash install

"$installer_python" /bits/bits-ci-cms-scripts/meta2mk.py \
  --package "$PACKAGE" --architecture "$ARCHITECTURE" --hash "$PACKAGE_HASH" \
  --store "b3://$STORE_BUCKET" --outdir /bits
# The generated recipes use Bash arrays for signed requests.
make -C /bits -j "$JOBS" SHELL=/bin/bash install

# QA does not need S3 credentials after provisioning.
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_SHARED_CREDENTIALS_FILE

root="/bits/$ARCHITECTURE/cms/$PACKAGE"
test -f /bits/cmsset_default.sh
test -d "$root"
# Verify the installed target by hash, not by timestamp or directory ordering.
releases=()
for candidate in "$root"/CMSSW_*; do
  if [[ -d "$candidate" && -f "$candidate/.build-hash" ]] && [[ "$(cat "$candidate/.build-hash")" == "$PACKAGE_HASH" ]]; then
    releases+=("$candidate")
  fi
done
if [[ ${#releases[@]} != 1 ]]; then
  echo "Expected exactly one installed CMSSW release with hash $PACKAGE_HASH in $root" >&2
  exit 1
fi
export RELEASE_FORMAT="${releases[0]##*/}"
[[ "$RELEASE_FORMAT" =~ ^CMSSW_[A-Za-z0-9_-]+$ ]]
export EXPECTED_RELEASE_BASE="${releases[0]}"
mkdir -p /bits/etc/scramrc
printf 'CMSSW=$SCRAM_ARCH/cms/%s/%s\n' "$PACKAGE" "$RELEASE_FORMAT" > /bits/etc/scramrc/cmssw-bits.map
printf 'PACKAGE=%s\nARCHITECTURE=%s\nPACKAGE_HASH=%s\nSYSTEM_EXTERNALS_HASH=%s\nRELEASE_FORMAT=%s\n' \
  "$PACKAGE" "$ARCHITECTURE" "$PACKAGE_HASH" "$SYSTEM_EXTERNALS_HASH" "$RELEASE_FORMAT" > /bits/qa-metadata.properties

# Existing QA setup will create a separate development area. Never use the
# installed release as CMSSW_BASE: runTests.py removes the area's src tree.
unset CMSSW_BASE CMSSW_RELEASE_BASE
if [[ -e "/bits/$RELEASE_FORMAT" ]]; then
  echo "QA development area already exists; use a clean workspace" >&2
  exit 1
fi
mkdir -p /bits/CMSDIST
if [[ -n "${CMSDIST_HASH:-}" ]]; then
  for file in fwlite_application_set.file fwlite_build_set.file; do
    curl -fsSL "https://raw.githubusercontent.com/cms-sw/cmsdist/$CMSDIST_HASH/$file" -o "/bits/CMSDIST/$file"
  done
fi
TIMEOUT_ALL=4h
PRE_TEST_TIMEOUT=3600
case "$RELEASE_FORMAT" in
  *ASAN*) TIMEOUT_ALL=12h; PRE_TEST_TIMEOUT=9000 ;;
  *UBSAN*|*CXXMODULE*) TIMEOUT_ALL=6h; PRE_TEST_TIMEOUT=5400 ;;
esac
case "$ARCHITECTURE" in
  *_ppc64le_*|*_aarch64_*) PRE_TEST_TIMEOUT=5400 ;;
esac
# The generator expands WORKSPACE at generation time, so generate inside /bits.
bash /bits/cms-bot/run-ib-testbase.sh > /bits/run.sh
{
  printf '\n'
  cat <<'QA'
# Verify that SCRAM did not accidentally select a CVMFS release.
test "$(realpath "$CMSSW_RELEASE_BASE")" = "$(realpath "$EXPECTED_RELEASE_BASE")"
test "$(realpath "$CMSSW_BASE")" = "/bits/$RELEASE_FORMAT"
export CMS_PATH=/bits
cp -r /bits/CMSDIST "$CMSSW_BASE/"
QA
  printf 'export SCRAM_TEST_RUNNER_PREFIX=%q\n' "timeout $PRE_TEST_TIMEOUT"
  printf 'timeout %s python3 /bits/bits-ci-cms-scripts/jenkins/run-local-qa.py' "$TIMEOUT_ALL"
  if [[ -n "$QA_TESTS" ]]; then printf ' --only %q' "$QA_TESTS"; fi
  printf '\n'
} >> /bits/run.sh
bash -e /bits/run.sh
# The upstream runner may return success even when no actual tests ran.
if [[ ",$QA_TESTS," == *,unit,* || ",$QA_TESTS," == *,gpu_unit,* || ",$QA_TESTS," == *,rocm_unit,* || -z "$QA_TESTS" ]]; then
  test -s "/bits/$RELEASE_FORMAT/unitTests1.log"
  find "/bits/$RELEASE_FORMAT/tmp/$ARCHITECTURE/src" -name testing.log -type f -print -quit | grep -q . || {
    echo 'No per-test testing.log files found; QA did not demonstrate actual unit-test execution.' >&2
    exit 1
  }
fi
