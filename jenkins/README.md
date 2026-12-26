# BITS-backed CMSSW QA (experimental)

Import `bits-qa-config.xml` as a new **Freestyle** job (e.g. `bits-qa`).
It requires the same credential IDs and Jenkins agent labels as the BITS build
job, plus Workspace Cleanup, Groovy Label Assignment, Credentials Binding,
and Timestamper plugins. Verify the node label before running; the supplied
configuration targets the standard EL9 CPU build nodes, not GPU nodes.

The job starts with a clean dedicated workspace. It checks out only this
repository. The local qa-container.sh selects the native CMSSW image (override
with QA_IMAGE on the job), binds the workspace at /bits and mounts CVMFS
read-only. A workspace-private home, tmp and container cache are used; it does
not renew Kerberos/VOMS credentials or mount the host SSH directory.
The runner generates the system-externals Makefile and runs make serially,
then regenerates the Makefile for CMSSW and runs make with JOBS (default 16).
Both install into /bits. SCRAM creates a separate writable development area
after verifying the exact package hash. No SquashFS or OverlayFS is needed.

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

The QA runner and selected helpers in jenkins/qa/ are adapted from cms-sw/cms-bot
at 03bb4ba33d881a0263ca4a4fc9b71419bb908f9f. No cms-bot checkout or production LogUpdater
is used. LocalLogs records the results in qa-artifacts/; the Freestyle
ArtifactArchiver passes them to the Jenkins instance's configured artifact
manager (including S3 if configured). The QA job does not upload directly.
Archive qa-artifacts/** plus CMSSW_*/tmp/*/src/*/*/test/*/testing.log and the
existing legacy log patterns to retain partial logs on timeout or failures.
The default unit tests preserve upstream SCRAM preparation and the unittests
command; test command failures and missing unit logs cause a failed build.
The other existing QA categories are retained, but not yet validated on a
CERN agent. Run only one unit test flavor per job.

The initial scope is CPU QA. GPU jobs need matching node labels; grid-backed
tests, DAS/IB EOS overrides, sanitizer-specific system overrides and RelVal
workflows need separate explicit setup. CMS site conditions still may use CVMFS.
The local runner avoids production log publishing but is not a network sandbox.
