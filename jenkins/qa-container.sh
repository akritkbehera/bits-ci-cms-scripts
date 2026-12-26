#!/bin/bash
# Minimal local QA container launcher, deliberately without production auth setup.
set -e -o pipefail
host="$(realpath "${WORKSPACE:?}")"
runtime=singularity
prefix=SINGULARITYENV_
if command -v apptainer >/dev/null; then runtime=apptainer; prefix=APPTAINERENV_; fi
os="${ARCHITECTURE%%_*}"
arch="$(cut -d_ -f2 <<< "$ARCHITECTURE")"
[[ "$arch" != amd64 ]] || arch=x86_64
[[ "$arch" == "$(uname -m)" ]] || { echo "QA needs a native $arch node" >&2; exit 1; }
image="cmssw/$os:$arch"
if [[ -n "${QA_IMAGE:-}" ]]; then image="$QA_IMAGE"
elif [[ -e "/cvmfs/singularity.opensciencegrid.org/$image" ]]; then image="/cvmfs/singularity.opensciencegrid.org/$image"
elif [[ -e "/cvmfs/unpacked.cern.ch/registry.hub.docker.com/$image" ]]; then image="/cvmfs/unpacked.cern.ch/registry.hub.docker.com/$image"
else image="docker://$image"; fi
mkdir -p "$host"/{.qa-home,.qa-tmp,.qa-cache}
export APPTAINER_CACHEDIR="$host/.qa-cache" SINGULARITY_CACHEDIR="$host/.qa-cache"
unset APPTAINER_BIND APPTAINER_BINDPATH SINGULARITY_BIND SINGULARITY_BINDPATH
# Clean environment, passing only installer/QA parameters (not credentials for publishing).
for name in PACKAGE ARCHITECTURE PACKAGE_HASH SYSTEM_EXTERNALS_HASH STORE_BUCKET JOBS QA_TESTS TEST_FLAVOR IB_TEST_TYPE SKIP_UNITTESTS CMSDIST_HASH JENKINS_AGENT_CORES CMS_SITE_OVERRIDE AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN; do
  if [[ -v "$name" ]]; then export "$prefix$name=${!name}"; fi
done
mounts=(--bind "$host:/bits" --bind "$host/.qa-tmp:/tmp")
[[ ! -d /cvmfs ]] || mounts+=(--bind /cvmfs:/cvmfs:ro)
[[ ! -d /etc/pki/ca-trust ]] || mounts+=(--bind /etc/pki/ca-trust:/etc/pki/ca-trust:ro)
gpu=()
case ",$QA_TESTS," in *,gpu_unit,*) gpu+=(--nv);; *,rocm_unit,*) gpu+=(--rocm);; esac
exec "$runtime" exec --cleanenv --contain --home "$host/.qa-home:/qa-home" --pwd /bits \
  --env WORKSPACE=/bits --env WORKDIR=/bits \
  "${mounts[@]}" "${gpu[@]}" "$image" \
  /bin/bash /bits/bits-ci-cms-scripts/jenkins/run-bits-qa.sh --inside
