# BITS-backed CMSSW QA (experimental)

Import `bits-qa-config.xml` as a new **Freestyle** job (e.g. `bits-qa`).
It requires the same credential IDs and Jenkins agent labels as the BITS build
job, plus Workspace Cleanup, Groovy Label Assignment, Credentials Binding,
and Timestamper plugins. Verify the node label before running; the supplied
configuration targets the standard EL9 CPU build nodes, not GPU nodes.

The job starts with a clean dedicated workspace. It checks out this repository
and the complete CMS bot tree, uses the stock `docker_launcher.sh` (including
its grid/proxy setup), and adds a bind mount of the entire workspace at
`/bits`. Both make-based package installation and QA execute inside that
container. The runner generates the system-externals Makefile and runs
make serially before regenerating the Makefile for CMSSW and running make
with JOBS (default 16). Both install into /bits. The exact hash in the installed release's `.build-hash` is checked,
and SCRAM creates a separate writable development area under `/bits`.
There is no SquashFS or OverlayFS requirement.

## First run

Set `PACKAGE=CMSSW_20_1_X`, `ARCHITECTURE=el9_amd64_gcc14`, the full
`PACKAGE_HASH`, `SYSTEM_EXTERNALS_HASH`, and the correct `STORE_BUCKET`. Start with `QA_TESTS=unit`.
The release name is derived from the installed package, not supplied by
Jenkins. The runtime dependency closure must supply the SCRAM bootstrap
files, as in the local BITS installation.

For private S3 access, the Jenkins credential bindings expose the AWS key
pair as environment variables. The installer uses botocore for metadata
requests and curl for package downloads. If botocore is unavailable, the
runner installs it in an isolated venv. The environment keys are unset before
QA. Do not enable shell tracing during installation.

## Trigger from bits-pkg-build

After a successful build, run `upstream-qa-parameters.sh` (fetch it from this
repository or copy its contents into an Execute shell step). It reads the
existing `build-status.json` and creates `qa-parameters.properties` with both
hashes. If the CMSSW status graph omits system-externals, supply its exact
hash as `SYSTEM_EXTERNALS_HASH` or save a separate `bits status system-externals
--json` report (using the same architecture/defaults/store options as the
build) as `system-externals-status.json` in the workspace.
Confirm that the hash in this status file matches the completed build and
that the target and dependency closure are published to the selected bucket.
Configure Parameterized Trigger on success to trigger `bits-qa` with
parameters from the properties file. If the build reused dependencies in a
different bucket, ensure they are available in the selected store.

## Results and limitations

The stock `run-ib-testbase.sh` and `runTests.py` perform setup and QA. A small
Python wrapper disables the upstream LogUpdater's production uploads; Jenkins
archives the local results instead. This prevents the experimental run from
overwriting the standard IB QA reports. Do not assume Jenkins success means
every unit test passed: the upstream runner records failures in its summaries
and may return zero. Inspect unitTests-summary.log and unitTestLogs.zip.
The wrapper checks that per-test logs were actually produced for unit tests.

CMS site configuration and container images may still use CVMFS; only the
CMSSW installation dependency on CVMFS publication is removed. DQM/DAS
production reporting and GPU node selection can be added after initial CPU
validation. Full execution must be verified on a CERN Jenkins agent.
