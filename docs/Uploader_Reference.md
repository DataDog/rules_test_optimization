<!--
Unless explicitly stated otherwise all files in this repository are licensed under
the Apache 2.0 License.

This product includes software developed at Datadog
(https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.
-->

# Uploader reference

This page is the full runtime/upload reference for `dd_payload_uploader`.
For a quick path, use the upload section in `README.md`. Examples below use a
package-local `//tools/test_optimization` label because that is the safer
monorepo default. Root labels such as `//:dd_upload_payloads` remain valid for
small repositories.

## How it works

1. Tests write payloads to
   `$TEST_UNDECLARED_OUTPUTS_DIR/payloads/tests/*.json` and
   `$TEST_UNDECLARED_OUTPUTS_DIR/payloads/coverage/*.json`; test runtimes may
   also write `$TEST_UNDECLARED_OUTPUTS_DIR/payloads/telemetry/*.json`. For Go,
   the runtime is Mini, ddtest's Test Optimization runtime, which
   `dd_topt_go_test` links into the test
2. Bazel automatically collects these to
   `bazel-testlogs/<package>/<target>/test.outputs/`
3. After tests complete, run the uploader via `bazel run`. It applies the
   checks of the doctor that it names; run the doctor on its own only to
   validate without uploading
4. Optionally run the uploader in dry-run enrichment mode to validate the exact
   outbound body without uploading or deleting files
5. The uploader discovers local or BEP-staged `test.outputs/` directories and
   waits for quiescence
7. Its coordinator prepares shared CODEOWNERS, context, schema, freshness, and
   telemetry state once, then starts a bounded pool of eight workers by default
8. Each worker owns one source file through enrichment, optional validation,
   preventive splitting, upload retries, and cleanup; it can handle test,
   coverage, or telemetry data without coordinating with other workers
9. The coordinator prints final statistics after every worker has stopped

## Basic usage

The `test-optimization` config should contain the recommended Bazel test flags:
`--remote_download_minimal`, `--remote_download_regex=.*test[.]outputs.*`, and
`--zip_undeclared_test_outputs`.

For Go consumers using the reusable bootstrap, keep metadata enablement in the
same config:

```bazelrc
common:test-optimization --repo_env=DD_TEST_OPTIMIZATION_ENABLED=1
```

Instrumented Go tests select the Go SDK that `ddtest instrument` instruments
through their own transition. Removing `--config=test-optimization` disables
metadata resolution; no other build setting or second user-facing bool is
required.

Config-gated Python consumers use the same
`DD_TEST_OPTIMIZATION_ENABLED=1` entry. Java, NodeJS, .NET, and Ruby retain
their existing enablement contract in this release.

```bash
# Vendor the full tools/test_optimization/ helper directory, or set
# DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_COLLECTOR to create_support_bundle.py.
# Run tests with BEP and validate payloads. Add --upload to send them.
tools/test_optimization/run_test_optimization_ci.sh \
  --upload-target //tools/test_optimization:dd_upload_payloads \
  --report-dir .topt/reports \
  --support-bundle .topt/reports/dd-test-optimization-support.zip \
  //...

# Optional: --report-dir writes doctor-report.json and uploader-dry-run-report.json.
# With --upload it also writes uploader-upload-report.json. --support-bundle
# adds dd-test-optimization-support.zip for escalation.

# Add --upload to send every available fresh valid payload after validation attempts.
DD_API_KEY="$DD_API_KEY" DD_SITE="$DD_SITE" \
  tools/test_optimization/run_test_optimization_ci.sh \
    --upload-target //tools/test_optimization:dd_upload_payloads \
    --report-dir .topt/reports \
    --support-bundle .topt/reports/dd-test-optimization-support.zip \
    --upload \
    //...
```

```powershell
# Vendor the full tools/test_optimization/ helper directory, or set
# DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_COLLECTOR to create_support_bundle.py.
# Run tests with BEP and validate payloads. Add -Upload to send them.
.\tools\test_optimization\run_test_optimization_ci.ps1 `
  -UploadTarget //tools/test_optimization:dd_upload_payloads `
  -ReportDir .topt\reports `
  -SupportBundle .topt\reports\dd-test-optimization-support.zip `
  //...

# Optional: -ReportDir writes doctor-report.json and uploader-dry-run-report.json.
# With -Upload it also writes uploader-upload-report.json. -SupportBundle
# adds dd-test-optimization-support.zip for escalation.

# Add -Upload to send every available fresh valid payload after validation attempts.
$env:DD_API_KEY = "<your-api-key>"
$env:DD_SITE = "datadoghq.com"
.\tools\test_optimization\run_test_optimization_ci.ps1 `
  -UploadTarget //tools/test_optimization:dd_upload_payloads `
  -ReportDir .topt\reports `
  -SupportBundle .topt\reports\dd-test-optimization-support.zip `
  -Upload `
  //...
```

The wrapper runs the uploader once; the uploader applies the checks of the
doctor that it names and writes `doctor-report.json` for it. Pass
`--doctor-target` (`-DoctorTarget`) only for an uploader that does not name a
doctor: the wrapper then runs that doctor on its own first.

Always preserve all statuses. Test failures win, followed by doctor and uploader
failures. When upload is enabled, enrichment validation happens during the real
upload and does not block processing other fresh valid payloads.

Enrichment validation:

- The CI wrappers run the uploader exactly once. Without upload they pass
  `--dry-run --validate-enrichment`; with upload they pass
  `--validate-enrichment` without `--dry-run`, validating each enriched source
  payload once immediately before splitting and upload. Manual invocations
  should pass the matching `--bep-json=<path>` together with
  `--freshness-source=bep --freshness-mode=required --artifact-source=bep`.
- Dry-run mode does not upload data, does not require `DD_API_KEY` in
  agentless mode, and does not delete payload files.
- Raw files under `bazel-testlogs` are not expected to contain every final tag.
  Validation inspects the enriched outbound body after merging `context.json`
  and `bazel_target_metadata.json`. During a normal upload, a validation failure
  prevents that source payload from being sent but does not suppress other
  fresh payloads.
- Empty JSON placeholders such as `{}` under `payloads/tests/` are skipped.
  They have no uploadable `events[]` and are not valid Test Optimization test
  payloads.
- Default required enriched tags are `git.repository_url`, `git.commit.sha`,
  `bazel.target`, and `bazel.package`. Use repeatable
  `--expected-enriched-tag=<tag>` flags to validate additional runtime-specific
  tags such as `bazel.go.payload_selection` during Go rollouts.

Credential handling:

- Pass `DD_API_KEY`, `DD_SITE`, and `DD_TEST_OPTIMIZATION_AGENT_URL` at uploader
  runtime via environment variables only.
- Do not pass `DD_TEST_OPTIMIZATION_AGENT_URL`,
  `DD_TEST_OPTIMIZATION_AGENTLESS_URL`, or `DD_GIT_*` to Go tests with
  `--test_env`.
- Do not hardcode secrets in `BUILD.bazel`, scripts committed to git, or CI
  logs.
- The generated uploader scripts read env vars directly (no shell `eval`
  expansion of credential values).

## Add the doctor and uploader targets

```bzl
# tools/test_optimization/BUILD.bazel
load("@datadog-rules-test-optimization//tools/core:test_optimization_targets.bzl", "dd_test_optimization_targets")

dd_test_optimization_targets(
    name = "test_optimization",
    sync_repo_name = "test_optimization_data",
    expected_targets = [
        "//app:instrumented_test",
    ],
    uploader_kwargs = {
        "quiescent_sec": 10,
        "max_wait_sec": 300,
    },
)
```

For a runner that selects explicit per-service repositories at execution time,
create the same pair with `runtime_selection = True` and no static context or
expected-target inputs:

```bzl
dd_test_optimization_targets(
    name = "test_optimization",
    runtime_selection = True,
)
```

Pass the same repeatable arguments to doctor and uploader:

```bash
--expected-target=//pkg:test.topt \
--context-entry=test_optimization_data_service=/absolute/path/to/context.json
```

Each context path must name an existing `context.json` with a sibling
`telemetry_facts.json`. The apparent repository key and both documents' service
and runtime identity must agree. Missing, duplicate, mismatched, or incomplete
runtime selections fail before payload discovery, cleanup, enrichment, or
network access.

### Native ddtest upload (default)

The uploader selects payloads as before: it waits for outputs, applies
freshness, stages remote artifacts, and loads contexts and CODEOWNERS. It then
hands the selected test and coverage payloads to `ddtest instrument bazel
upload`, ddtest's native uploader, in one plan. ddtest reads each target's
metadata sidecar, selects its context, and enriches, validates,
batches and sends them in parallel, and deletes or retains each source as the
Python workers do. Telemetry payloads still go through the Python workers.

The executable is the one that the Go companion runs to instrument Go tests:
the core module downloads the pinned ddtest release once, for the host, and the
uploader runs it as an internal tool. Bzlmod needs no setup. In WORKSPACE, the
Go, Python, and Java helpers declare its repository; a workspace that declares
the module without them calls `datadog_test_optimization_ddtest_repositories()`
from `@datadog-rules-test-optimization//tools/core:ddtest_release.bzl` once.

The doctor uses the same executable to list each test output's payloads and
sidecars and to decode them, one output per CPU, with `ddtest instrument bazel
inspect`. It keeps its checks, messages, and report, and reads a file itself
when ddtest cannot decode it, so a broken payload fails with the same error.
If ddtest is missing or fails, the doctor warns and validates the outputs
without it. With expected targets, the doctor also finds every target's outputs
with one `ddtest instrument bazel discover` call, and under strict BEP freshness
inspects only the outputs of fresh targets.

Both the doctor and the uploader evaluate BEP freshness with `ddtest instrument
bazel freshness`, which parses the BEP files in parallel and computes the same
fresh and cached outputs, executions and completeness errors as the Python
parser. When a file holds input that the Python parser reads in its own way,
such as an invalid JSON line, ddtest leaves the files to it, so warnings and
failures stay the same. If ddtest fails, the doctor warns with `ddtest could not
evaluate the BEP` and parses the files in Python.

With the ddtest backend, the uploader also finds the payloads with `ddtest
instrument bazel discover`, which walks and lists the testlogs in parallel and
applies the same rules as the Python discovery. One difference applies on
Windows: a junction below a test output is refused even when it points inside
the output. If ddtest fails, the uploader reports the
`ddtest_discovery_unavailable` warning and discovers the payloads in Python.

The `workers` attribute defaults to `0`, which leaves the count to the backend:
ddtest prepares sources on every CPU and keeps at least 32 requests in flight,
and the Python workers use 8. A positive `workers`,
`DD_TEST_OPTIMIZATION_WORKERS`, or `--workers` sets the count for both. ddtest
reuses its connections unless `DD_TEST_OPTIMIZATION_HTTP_KEEP_ALIVE` is false.
`gzip_payloads`, `keep_payloads`, `batch_test_payloads`, `filter_prefix`,
`--dry-run`, and `--validate-enrichment` apply as with the Python workers.

### One run: the doctor's checks and post-process

An uploader that names a doctor, with `doctor = ":dd_test_optimization_doctor"`
(`dd_test_optimization_targets` wires it), applies the doctor's checks to the
outputs that it selects, in the same `bazel run`: every output of an expected
target, otherwise every selected output that holds a payload or a sidecar,
including outputs with nothing to upload. A failed check fails the run, but
every fresh valid payload is still sent; the run exits with the doctor's
failure unless the upload failed first. `--doctor-report-json=<path>`, or
`DD_TEST_OPTIMIZATION_DOCTOR_REPORT_JSON`, writes the doctor's report. Like
the standalone doctor's report, it records the expected targets, which come
from the uploader (`config.expected_targets_source` is `uploader`), the BEP's
targets and outputs, and the staged artifacts.

With the ddtest backend, `post_process = True` (the default) runs the whole
invocation in one process, `ddtest instrument bazel post-process`: freshness,
artifact staging, discovery, the doctor's checks, the upload and the report.
It reads each payload once. The Python uploader keeps the configuration, the
workspace lock, the expected targets, the contexts, CODEOWNERS and the API key
check. Before sending anything, ddtest leaves an input that only the Python code
reads, such as a sidecar with duplicate keys, to the Python uploader, which
then applies the doctor's checks itself, with the doctor's own functions and
messages, before any payload is sent. Windows always uses the Python uploader.
Set `post_process = False` to run the Python uploader with ddtest's upload
only.

Set `uploader_backend = "python"` on the uploader, or
`DD_TEST_OPTIMIZATION_UPLOADER_BACKEND=python` at runtime, to send every
payload with the Python workers. When the uploader cannot find the executable
in its runfiles, or the payloads share no root directory, as Windows paths on
different drives do, the uploader uses the Python workers and reports the
`ddtest_backend_unavailable` warning. A ddtest run that ends without its report
fails its sources with `ddtest_upload_failed` and keeps them for the next run.
The JSON report keeps its format. With batching, each of ddtest's test
requests counts on every source that it carried and appears once in
`batching.request_sources`, with a `ddtest:` prefix, as the Python workers'
batches do. ddtest matches CODEOWNERS as GitHub and GitLab do: in
a GitHub file, it ignores rules with `!` negation or `[ ]` character classes,
which GitHub does not apply, while the Python workers apply character classes.

### Parallel Python workers

Use `uploader_kwargs` only when choosing a non-default number of independent
payload-file workers:

```bzl
dd_test_optimization_targets(
    name = "test_optimization",
    sync_repo_name = "test_optimization_data",
    uploader_kwargs = {
        "workers": 8,
    },
)
```

This mode requires a host Python 3.10 or newer on Linux, macOS, and Windows at
`bazel run` time. The launcher resolves `DD_TEST_OPTIMIZATION_PYTHON`, then
`PYTHON`, then `python3`, then `python`. Each worker owns one payload file and
performs its enrichment, validation, preflight split at the conservative
`4_718_592`-byte (4.5 MiB) threshold, and upload/retries independently. Every
worker can process test, coverage, or telemetry payloads; chunks and other
derived requests belonging to one source remain sequential. Test and telemetry
JSON reject non-standard numbers (`NaN` and positive/negative `Infinity`) before
HTTP; coverage bodies remain opaque JSON/msgpack multipart parts. The
rule-level `workers` value defaults to `0`, which gives the Python workers
8; `DD_TEST_OPTIMIZATION_WORKERS` overrides it at runtime and
`--workers=<positive-integer>` has highest precedence. Leave
`use_python_uploader` unset for the Python implementation. Set it to `False`
only for temporary rollback to the legacy Bash or PowerShell implementation.

#### Opt-in persistent HTTP connections

Set `http_keep_alive = True` on the uploader, or set
`DD_TEST_OPTIMIZATION_HTTP_KEEP_ALIVE=1` at runtime, to reuse a connection
within each Python uploader worker. The default is disabled. The environment
overrides the rule attribute; `0`, `false`, or `no` disables it. Accepted values
are `1`/`0`, `true`/`false`, and `yes`/`no`, ignoring case and outer whitespace.
Legacy uploaders reject an enabled setting.

Each worker owns at most one connection. Changing the origin, proxy, or tunnel
discards that connection. Only fully consumed responses can leave a connection
available for reuse; a server close, oversized response, or transport error
discards it. TLS verification, proxy bypass rules and request headers follow
the existing transport policy. Connections close when the worker pool finishes,
including errors and interruption.

A stale connection can fail after the server received a request. Recovery uses
the existing retry budget and replays the same prepared body; it does not add
an independent reconnect retry or promise exactly-once delivery. Batching is a
separate opt-in and can be tested independently.

For a comparison, retain the same input payloads with `--keep-payloads`, keep
the worker count and batching setting fixed, and alternate runs with this
environment variable set to `0` and `1`. Compare wall time, HTTP phase timings,
CPU time, request counts and encoded bytes in the JSON reports. A local result
does not establish the improvement on a consumer's intake or proxy route.

#### Opt-in test batching

Set `batch_test_payloads = True` on the uploader, or pass
`"batch_test_payloads": True` through `uploader_kwargs`, to combine compatible
small test sources. The runtime override
`DD_TEST_OPTIMIZATION_BATCH_TEST_PAYLOADS=1` enables the same behavior; `0`
disables it even when the rule attribute is enabled. Accepted boolean values
are `1`/`0`, `true`/`false`, and `yes`/`no`, ignoring case and outer whitespace.
The default is disabled. Legacy uploaders reject an enabled setting.

Preparation streams compatible groups of at most 64 original sources into the
existing worker pool. Each group keeps both its request body and its retained
event, envelope and compatibility-key buffers within the uncompressed byte guard.
The bounded queue holds at most two prepared jobs per worker. Incompatible,
warning-bearing and large sources remain independently schedulable, so they
keep the configured upload parallelism. No source is parsed or enriched twice.
Expanding a runtime ID across events is checked before mutation; sources that
would exceed the request budget keep their original envelope and the per-file
path. Context changes or any other envelope difference flush the batch.
Coverage and telemetry stay separate.

The shared envelope retains common metadata and the first source's global
`runtime-id`, as required by the canonical schema. Each event carries its
effective `content.meta["runtime-id"]`: fixed event-type metadata wins over the
event's own metadata, then test-level defaults, then global defaults. Test-level
defaults do not apply to span events. Runtime defaults are removed from the
type and test-level scopes after they have been copied to events. The uploader
does not generate a replacement process identity.
Real intake acceptance and rejection behavior still need validation before rollout.

In the opt-in batch path, string tags beginning with `bazel.`, `git.`, `ci.`,
`os.`, or `runtime.` move from event metadata to `metadata["*"]` only when every
supported event has the same value. A key mentioned in another metadata scope
stays in each event, preserving the precedence above. Different target tags,
`test.*` fields, hierarchy IDs, services and per-event `runtime-id` values keep
their existing locations. Unknown versions or event shapes are left unchanged.
The emitted body is schema-validated after compaction and remains subject to
the existing uncompressed byte limit. The JSON report records its CPU and wall
time under `performance.worker_phases.metadata_compaction`.

Compaction reduces repeated data before final validation and gzip. It does not
change the gzip level or introduce another setting; disabling batching also
disables compaction. Ordinary per-file uploads, coverage and telemetry retain
their current representations.

HTTP success acknowledges all whole sources in that request. A rejected batch
with status 400, 413, or 422 gets one per-source pass to isolate the rejection.
Authentication, transport, rate-limit, and server failures use the existing
retry policy without a per-source fan-out. Rejected or interrupted sources
remain recoverable, and `keep_payloads` preserves original bytes. Dry-run makes
no HTTP request and leaves all sources unchanged.

File and chunk counters still describe original sources. Request counters
count each shared request and retry once. Source preparation timings and raw
bytes are counted once per source; shared request timings and encoded body
bytes are counted once per request, including a rejected batch before fallback.
The additive `batching` report
section records logical requests and their source IDs, including a rejected
batch that later succeeds through individual uploads. Source schema warnings
retain their warning and per-file upload behavior; they never silently drop a
source from a mixed batch.
If the outbound schema is missing or unsupported, the uploader uses ordinary
per-file uploads and reports one `batching_schema_unavailable` warning.

If your repository is small, the same helper can live in the root package. In
large monorepos, prefer `//tools/test_optimization` or another lightweight
package to avoid loading unrelated root package wiring when running doctor or
uploader.

Multi-service aggregator variant (include each service context in both targets):

```bzl
dd_test_optimization_doctor(
    name = "dd_test_optimization_doctor",
    data = [
        "@test_optimization_data//:test_optimization_context_service_a",
        "@test_optimization_data//:test_optimization_context_service_b",
    ],
)

dd_payload_uploader(
    name = "dd_upload_payloads",
    data = [
        "@test_optimization_data//:test_optimization_context_service_a",
        "@test_optimization_data//:test_optimization_context_service_b",
    ],
    doctor = ":dd_test_optimization_doctor",
)
```

Mixed-runtime variant (include one context target per runtime or runtime/service repo):

```bzl
dd_test_optimization_doctor(
    name = "dd_test_optimization_doctor",
    data = [
        "@test_optimization_data_go//:test_optimization_context",
        "@test_optimization_data_python//:test_optimization_context",
        "@test_optimization_data_java//:test_optimization_context",
    ],
)

dd_payload_uploader(
    name = "dd_upload_payloads",
    data = [
        "@test_optimization_data_go//:test_optimization_context",
        "@test_optimization_data_python//:test_optimization_context",
        "@test_optimization_data_java//:test_optimization_context",
    ],
    doctor = ":dd_test_optimization_doctor",
)
```

Each `:test_optimization_context` target bundles both `context.json` and
`telemetry_facts.json`. The uploader selects the matching context for payload
enrichment and consumes the bundled telemetry facts for rule-telemetry
augmentation. Do not pass only the physical `context.json` file when using the
normal target-based wiring.

## Upload modes

- **Agentless mode (default):** Requires `DD_API_KEY` and `DD_SITE`; uploads
  directly to Datadog intake
- **EVP proxy mode:** Requires `DD_TEST_OPTIMIZATION_AGENT_URL`; uploads via local agent or
  EVP proxy

## Passing credentials

The examples below show only credential placement. In CI, combine the same
credential style with the BEP freshness flags from the basic usage flow.

```bash
# Option 1: Agentless mode - Inline (recommended for CI)
DD_API_KEY="$DD_API_KEY" DD_SITE="$DD_SITE" bazel run --config=test-optimization //:dd_upload_payloads

# Option 2: EVP proxy mode
DD_TEST_OPTIMIZATION_AGENT_URL="http://localhost:8126" bazel run --config=test-optimization //:dd_upload_payloads

# Option 3: Export before run
export DD_API_KEY="your-api-key"
export DD_SITE="datadoghq.com"
bazel run --config=test-optimization //:dd_upload_payloads
```

```powershell
# Option 1: Agentless mode
$env:DD_API_KEY = "<your-api-key>"
$env:DD_SITE = "datadoghq.com"
bazel run --config=test-optimization //:dd_upload_payloads

# Option 2: EVP proxy mode
$env:DD_TEST_OPTIMIZATION_AGENT_URL = "http://localhost:8126"
bazel run --config=test-optimization //:dd_upload_payloads

# Option 3: Set variables before run
$env:DD_API_KEY = "your-api-key"
$env:DD_SITE = "datadoghq.com"
bazel run --config=test-optimization //:dd_upload_payloads
```

## Exit codes

- `0` - All payloads uploaded successfully (or no payloads found)
- `1` - One or more uploads failed (partial success; successfully uploaded files
  are still deleted)
- `2` - Configuration error (invalid `TESTLOGS_DIR`, missing credentials, etc.)

## Optional environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `DD_TEST_OPTIMIZATION_KEEP_PAYLOADS` | `0` | Set to `1` to retain payloads after successful upload (for debugging/re-upload) |
| `DD_TEST_OPTIMIZATION_FILTER_PREFIX` | `0` | `0` uploads all payload files; set to `1` to only upload `span_events_*.json` or `coverage_*.json` |
| `DD_TEST_OPTIMIZATION_LOG_LEVEL` | `INFO` | Choose `ERROR`, `WARN`, `INFO`, or `DEBUG`. Individual cached-output paths require `DEBUG`; `INFO` reports their count. JSON reports and exit codes are unaffected. See [log levels](Configuration_Reference.md#log-levels). |
| `DD_TEST_OPTIMIZATION_DEBUG` | `0` | Legacy verbose switch, used when `DD_TEST_OPTIMIZATION_LOG_LEVEL` is unset. Terminal test-upload failures always report the HTTP status, a bounded response body, and payload sizes. |
| `DD_TEST_OPTIMIZATION_GZIP` | `0` | Set to `1` to gzip test payloads before upload (adds `Content-Encoding: gzip`) |
| `DD_TEST_OPTIMIZATION_WORKERS` | rule `workers` (`0`: one per CPU for ddtest, 8 for the Python workers) | Override the maximum independent payload-file workers; `--workers` has higher precedence |
| `DD_TEST_OPTIMIZATION_UPLOADER_BACKEND` | rule `uploader_backend` (`ddtest`) | `ddtest` sends test and coverage payloads with ddtest's native uploader; `python` sends every payload with the Python workers |
| `DD_TEST_OPTIMIZATION_MAX_WAIT_SEC` | `300` | Override max wait time for slow filesystems (NFS, network drives); set to `0` to skip waiting when no payloads are present |
| `DD_TEST_OPTIMIZATION_QUIESCENT_SEC` | `10` | Override quiescence wait time |
| `DD_TEST_OPTIMIZATION_MAX_DEPTH` | `0` (unlimited) | Limit `find` depth for large `bazel-testlogs` trees |
| `DD_TEST_OPTIMIZATION_CODEOWNERS_FILE` | auto | Explicit path to a CODEOWNERS file for enrichment fallback/discovery edge cases |
| `DD_TEST_OPTIMIZATION_CONTEXT_JSON` | unset | Legacy explicit override for one readable `context.json` path. It still wins when set, but mixed-runtime workspaces should prefer bundling all context targets in uploader `data`. |
| `DD_TEST_OPTIMIZATION_BEP_JSON` | unset | Optional explicit path to one BEP JSON file from the matching `bazel test --build_event_json_file=...` invocation. Prefer repeatable `--bep-json` flags when a wrapper runs multiple Bazel test invocations. The uploader does not auto-discover default BEP paths because stale BEP files can authorize stale local outputs. |
| `DD_TEST_OPTIMIZATION_FRESHNESS_SOURCE` | `auto` | Cache-safety source: `auto`, `bep`, or `execution_log`. `auto` prefers BEP and uses execution-log filtering only as a legacy fallback when configured. |
| `DD_TEST_OPTIMIZATION_FRESHNESS_MODE` | `auto` | Cache-safety mode: `auto`, `required`, `optional`, or `disabled`. In CI, `auto` fails closed when no freshness source is available. With a selected BEP, it applies strict completeness checks even outside CI. |
| `DD_TEST_OPTIMIZATION_DOCTOR_REPORT_JSON` | unset | Optional path for the doctor machine-readable diagnostic report. Equivalent to passing `--report-json=<path>` after the doctor target's `--` separator, or `--doctor-report-json=<path>` to an uploader that applies its doctor's checks. |
| `DD_TEST_OPTIMIZATION_UPLOADER_REPORT_JSON` | unset | Optional path for the uploader machine-readable diagnostic report. Equivalent to passing `--report-json=<path>` after the uploader target's `--` separator. |
| `DD_TEST_OPTIMIZATION_REPORT_DIR` | unset | Optional wrapper report directory. CI wrappers write `doctor-report.json` plus `uploader-dry-run-report.json` without upload or `uploader-upload-report.json` with upload. |
| `DD_TEST_OPTIMIZATION_EXECUTION_LOG_MODE` | `auto` | Legacy alias for freshness mode when `DD_TEST_OPTIMIZATION_FRESHNESS_MODE` is unset. |
| `DD_TEST_OPTIMIZATION_EXECUTION_LOG_JSON` | unset | Optional explicit legacy execution-log fallback path. Prefer BEP for new CI integrations. The uploader does not auto-discover `.topt/bazel-execution-log.json` because stale execution-log files can authorize stale local outputs. |
| `DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE` | `local` | Artifact source for `test.outputs` materialization: `local`, `bep`, or `auto`. `local` preserves existing discovery. `bep` requires an explicit BEP JSON file and stages BEP-referenced artifacts. |
| `DD_TEST_OPTIMIZATION_REMOTE_ARTIFACTS` | `disabled` | Remote artifact mode: `disabled`, `download`, or `required`. `download` stages local/file and native HTTP/HTTPS BEP carriers, and uses a configured downloader for custom remote providers when needed; `required` fails if any selected BEP artifact cannot be materialized. |
| `DD_TEST_OPTIMIZATION_ARTIFACT_STAGING_DIR` | `.topt/bep-artifacts` | Base directory for per-run staged BEP artifacts. CI wrappers should pass a per-run temporary directory with `--artifact-staging-dir`. The uploader cleans only staging run roots that it owns. |
| `DD_TEST_OPTIMIZATION_BEP_ARTIFACT_DOWNLOADER` | unset | Optional executable path used for non-HTTP remote/CAS BEP artifact references, or HTTP/HTTPS endpoints that need custom auth. The executable must write an `outputs.zip` archive to the requested `--output` path. |
| `DD_TEST_OPTIMIZATION_BEP_ARTIFACT_DOWNLOADER_TIMEOUT_SEC` | `300` | Positive decimal timeout, in seconds, for each downloader invocation. Scientific notation is rejected. |
| `TESTLOGS_DIR` | auto | Explicit path to `bazel-testlogs` (for non-standard setups) |

### `DD_TEST_OPTIMIZATION_FILTER_PREFIX` behavior

`DD_TEST_OPTIMIZATION_FILTER_PREFIX=1` is mainly for mixed-output environments
where non-Test-Optimization payload JSON files can exist next to Datadog payloads
inside `test.outputs/`. Enabling it narrows uploads to canonical filename
prefixes:
- Test events: `span_events_*.json`
- Coverage: `coverage_*.json`

Leave it at `0` for normal repositories where uploader-managed payload
directories contain only Datadog files.

### Diagnostic report directory

For CI, prefer one report directory per job:

```bash
tools/test_optimization/run_test_optimization_ci.sh \
  --upload-target //tools/test_optimization:dd_upload_payloads \
  --report-dir .topt/reports \
  --support-bundle .topt/reports/dd-test-optimization-support.zip \
  //...
```

```powershell
.\tools\test_optimization\run_test_optimization_ci.ps1 `
  -UploadTarget //tools/test_optimization:dd_upload_payloads `
  -ReportDir .topt\reports `
  -SupportBundle .topt\reports\dd-test-optimization-support.zip `
  //...
```

The wrapper writes `.topt/reports/doctor-report.json`, which the uploader writes
for its doctor, plus exactly one uploader report: `.topt/reports/uploader-dry-run-report.json` without upload, or
`.topt/reports/uploader-upload-report.json` with upload.

For first-pass support, the doctor can create a doctor-only bundle without the
wrapper:

```bash
bazel run --config=test-optimization //:dd_test_optimization_doctor -- \
  --support-bundle .topt/reports/dd-test-optimization-support.zip
```

For CI support artifacts that need uploader dry-run or upload details, prefer
the wrapper support bundle: `.topt/reports/dd-test-optimization-support.zip`.
The bundle contains redacted and bounded doctor/uploader reports, selected BEP
summaries, effective wrapper flags, runtime metadata, and `summary.md`. If a
repository cannot use either bundle mode, keep the manual
`create_support_bundle.py` flow as the fallback when the helper script is
available:

```bash
python3 tools/test_optimization/create_support_bundle.py \
  --report-dir .topt/reports \
  --report-json .topt/reports/doctor-report.json \
  --report-json .topt/reports/uploader-dry-run-report.json \
  --output .topt/reports/dd-test-optimization-support.zip \
  --workspace-root "$PWD" \
  --output-base "$(bazel info output_base)"
```

If only a Markdown summary is possible, use `render_report_summary.py`:

```bash
python3 tools/test_optimization/render_report_summary.py \
  .topt/reports/doctor-report.json \
  .topt/reports/uploader-dry-run-report.json \
  --output .topt/reports/upload-diagnostics.md
```

Support bundle contents:

| Bundle file | Purpose |
| --- | --- |
| `diagnostics.json` | Machine-readable index and primary reason code |
| `summary.md` | Human-readable support summary |
| `reports/*.json` | Redacted and bounded doctor-only or doctor/uploader reports |
| `bep/*.summary.json` | Redacted BEP test-result summaries; raw BEP is not included |
| `command/flags.json` | Effective doctor or wrapper targets and Test Optimization flags |
| `environment/runtime.json` | OS, Python, and Bazel version metadata |
| `redaction-manifest.json` | Description of redaction rules applied |

For the customer escalation ladder and the order to inspect `summary.md`,
`diagnostics.json`, `reports/*.json`, and `command/flags.json`, see
[`docs/Troubleshooting.md`](Troubleshooting.md#collect-diagnostic-reports).

### Doctor diagnostic report

Pass `--doctor-report-json=<path>` to the Bash wrapper,
`-DoctorReportJson <path>` to the PowerShell wrapper, `--report-json=<path>` to
a manual doctor invocation, or set `DD_TEST_OPTIMIZATION_DOCTOR_REPORT_JSON`
when CI needs a machine-readable debug artifact. The doctor writes the report
on success and on controlled doctor failures. The report includes a `result`
block with `status`, `reason_code`, `reason`, and `next_steps`, plus resolved
config, expected targets, BEP files and seen targets,
fresh/cached/remote-only/platform-skipped BEP outputs, selected and blocked BEP
artifact carriers, staged `outputs.zip` or `test.outputs` artifacts,
local/staged payload directories, payload counts, Bazel metadata,
payload-selection counts, and failure messages. When expected targets are
configured, fresh, cached, and platform-skipped BEP labels jointly satisfy
target coverage. Only fresh outputs are validated; an invocation with only
cached or skipped expected targets succeeds with zero validated output
directories.

Example:

```bash
doctor_report="$(mktemp "${TMPDIR:-/tmp}/dd-topt-doctor.XXXXXX.json")"
bazel run --config=test-optimization //tools/test_optimization:dd_test_optimization_doctor -- \
  --bep-json="$bep_json" \
  --freshness-source=bep \
  --freshness-mode=required \
  --artifact-source=bep \
  --artifact-staging-dir="$artifact_staging_dir" \
  --report-json="$doctor_report"
```

### Uploader diagnostic report

Pass `--report-json=<path>` to a manual uploader invocation or set
`DD_TEST_OPTIMIZATION_UPLOADER_REPORT_JSON` when CI needs a machine-readable
artifact from the upload phase. After report initialization, the uploader writes
the report on success, no-op, and controlled uploader failures. Early
argument/configuration validation failures that happen before report
initialization may exit without writing a report. The report includes effective
config, BEP files, selected freshness source, BEP freshness counts, artifact
staging counts, discovered payload directories, per-payload-type discovered,
processed, failed, and skipped counts, aggregate upload failures, upload
attempt status, final status, and exit code. The `result.reason_code` explains
common no-upload cases such as `bep_output_remote_only_without_downloader`,
`no_payload_json_found`, `payload_enrichment_failed`, and
`upload_skipped_dry_run`. `config.uploader_backend` records the configured
backend, and `concurrency.native_workers` the workers that ddtest's native
uploader ran, or `0` when the Python workers sent every payload. The log's
`summary:` line shows that count as `native_workers=` when ddtest ran; its
`workers=` and `peak=` describe the Python workers.

The CI wrapper writes exactly one uploader report when `--report-dir` is used:
`uploader-dry-run-report.json` without upload, or `uploader-upload-report.json`
with upload. `DD_TEST_OPTIMIZATION_UPLOADER_REPORT_JSON` and
`--uploader-report-json` override that selected report path.

Example:

```bash
uploader_report="$(mktemp "${TMPDIR:-/tmp}/dd-topt-uploader.XXXXXX.json")"
bazel run --config=test-optimization //tools/test_optimization:dd_upload_payloads -- \
  --bep-json="$bep_json" \
  --freshness-source=bep \
  --freshness-mode=required \
  --artifact-source=bep \
  --artifact-staging-dir="$artifact_staging_dir" \
  --dry-run \
  --validate-enrichment \
  --report-json="$uploader_report"
```

### BEP cache filtering behavior

`--remote_download_minimal --remote_download_regex=.*test[.]outputs.*` makes
payload files available to the doctor and uploader without downloading
unrelated build outputs. Bazel can still download `test.outputs` from a local,
disk, remote, or sandbox cache. Those cached payloads describe the original test
execution, not necessarily the current commit.

To keep test caching enabled without uploading cached payloads, generate Bazel's
BEP JSON file during the same test invocation. Keep stable Bazel download
behavior in `.bazelrc`, and let the wrapper pass per-run BEP and
artifact-staging paths to doctor/uploader:

```text
test:test-optimization --remote_download_minimal
test:test-optimization --remote_download_regex=.*test[.]outputs.*
test:test-optimization --zip_undeclared_test_outputs
```

```bash
tools/test_optimization/run_test_optimization_ci.sh \
  --upload-target //tools/test_optimization:dd_upload_payloads \
  //...
```

Use repeatable `--bep-json=<path>` flags after the doctor/uploader target's `--`
separator. `DD_TEST_OPTIMIZATION_BEP_JSON` remains available for one-shot
manual flows, but wrappers should prefer CLI flags so multiple test invocations
can pass multiple BEP files without sharing a path. Use a unique BEP file per
Bazel test invocation; stale BEP files can authorize the wrong local outputs.

Cache-safety modes:

- `auto` (default): use explicitly configured BEP when present, otherwise use
  an explicitly configured legacy execution log. In CI, fail closed if no
  explicit freshness source is available. Outside CI, preserve historical upload
  behavior and emit a warning.
- `required`: always require the selected freshness source.
- `optional`: use a configured freshness source, but otherwise preserve
  historical upload behavior without the CI fail-closed default.
- `disabled`: skip freshness filtering even if BEP or execution-log paths are configured.
  The equivalent CLI flag is `--allow-cached-payload-uploads`.

When BEP filtering is active, the uploader:

- Parses `TestResult` events from the BEP JSON file.
- Accounts for explicit platform-incompatible targets from
  `targetCompleted` events aborted with reason `SKIPPED`; these targets do not
  require a payload.
- Treats `cachedLocally: true` or `executionInfo.cachedRemotely: true` as ineligible.
- Keeps only fresh outputs that map to local or staged
  `bazel-testlogs/.../test.outputs`.
- Fails in `required` mode when BEP references fresh remote-only outputs that are
  not materialized locally or staged; rerun with
  `--remote_download_minimal --remote_download_regex=.*test[.]outputs.* --zip_undeclared_test_outputs`
  and `DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE=bep`, or enable BEP artifact
  resolution with a downloader when local materialization is not viable.
- Compares each eligible target label and normalized `test.outputs` path to the
  local payload directory before upload.

On Unix, active BEP filtering requires `jq` to parse the Bazel JSON file. If the
requested BEP file is missing or malformed, or if `auto`/CI or `required` mode
cannot find a freshness source, the uploader exits with code `2` instead of
falling back to uploading everything.

### BEP artifact resolution

BEP freshness and BEP artifact resolution are separate controls. Freshness
answers whether a `TestResult` output is current for the Bazel invocation.
Artifact resolution answers whether the corresponding `test.outputs` files can
be read by the doctor and uploader.

The default `--artifact-source=local --remote-artifacts=disabled` keeps
local-only discovery: the uploader scans `bazel-testlogs/**/test.outputs` and
does not read or extract `outputs.zip`. The recommended CI config uses BwoB,
selective local materialization, and zipped undeclared outputs:

```text
test:test-optimization --remote_download_minimal
test:test-optimization --remote_download_regex=.*test[.]outputs.*
test:test-optimization --zip_undeclared_test_outputs
```

When tests use Bazel's `--zip_undeclared_test_outputs`, the local
`test.outputs` directory contains `outputs.zip` instead of loose
`payloads/tests/*.json` files. Pass the matching BEP file and enable BEP
artifact staging so the doctor/uploader extracts the local zip before payload
discovery:

```bash
bep_json="$(mktemp "${TMPDIR:-/tmp}/dd-topt-bep.XXXXXX.json")"
artifact_staging_dir="$(mktemp -d "${TMPDIR:-/tmp}/dd-topt-artifacts.XXXXXX")"
bazel test \
  --config=test-optimization \
  --build_event_json_file="$bep_json" \
  //...

bazel run --config=test-optimization //tools/test_optimization:dd_test_optimization_doctor -- \
  --bep-json="$bep_json" \
  --freshness-source=bep \
  --freshness-mode=required \
  --artifact-source=bep \
  --artifact-staging-dir="$artifact_staging_dir"

bazel run --config=test-optimization //tools/test_optimization:dd_upload_payloads -- \
  --bep-json="$bep_json" \
  --freshness-source=bep \
  --freshness-mode=required \
  --artifact-source=bep \
  --artifact-staging-dir="$artifact_staging_dir" \
  --dry-run \
  --validate-enrichment
```

`--artifact-source=bep` is enough for locally available `outputs.zip` carriers.
Use `--remote-artifacts` only when BEP points at remote-only carriers that are
not present on local disk. Native HTTP/HTTPS `outputs.zip` carriers do not need
a downloader; custom remote providers still do.

When CI cannot materialize `test.outputs` or `outputs.zip` with selective
remote downloads, pass the matching BEP file and enable remote artifact
staging. Plain HTTP/HTTPS `outputs.zip` BEP carriers are handled natively:

```bash
bazel run --config=test-optimization //tools/test_optimization:dd_upload_payloads -- \
  --bep-json="$bep_json" \
  --freshness-source=bep \
  --freshness-mode=required \
  --artifact-source=bep \
  --remote-artifacts=download \
  --artifact-staging-dir="$artifact_staging_dir" \
  --dry-run \
  --validate-enrichment
```

Customer-facing mode summary:

| Mode | When to use | Required flags |
|------|-------------|----------------|
| Local discovery | Local development or CI where loose `test.outputs/payloads/...` files are already present | No artifact flags; for cache safety still use `--bep-json --freshness-source=bep --freshness-mode=required` |
| Recommended CI | Remote cache/RBE default when outputs can be downloaded from Bazel | `.bazelrc` test config has `--remote_download_minimal --remote_download_regex=.*test[.]outputs.* --zip_undeclared_test_outputs`; wrapper passes `--build_event_json_file=<temp>` to each `bazel test`, then passes repeatable `--bep-json=<temp> --freshness-source=bep --freshness-mode=required --artifact-source=bep --artifact-staging-dir=<temp-dir>` to doctor/uploader |
| CI without zipped outputs | Test command leaves loose payload files under local `test.outputs` | Same BEP freshness env; `DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE=bep` remains valid but is not required for zip extraction |
| HTTP/HTTPS BEP artifact staging | BEP references remote-only `http://` or `https://` `outputs.zip` carriers and no custom auth is needed | Add `--artifact-source=bep --remote-artifacts=download|required`; no downloader flag |
| Custom remote/CAS artifact staging | BEP references `bytestream://`, CAS, internal artifact APIs, or HTTP endpoints requiring custom auth | Add `--artifact-source=bep --remote-artifacts=download|required --bep-artifact-downloader=/path/to/downloader` |
| Auto staging | Migration path when local outputs may exist but BEP-stageable outputs should win for matching output keys | `--artifact-source=auto --remote-artifacts=download|required` |

The resolver supports local filesystem references, `file://` URIs, local
`outputs.zip` archives, native HTTP/HTTPS `outputs.zip` downloads, and
external-downloader-backed custom remote providers. Native HTTP/HTTPS staging
does not add auth headers or read credentials; it retries transient network
failures, truncated responses, HTTP 408, HTTP 429, and HTTP 5xx responses three
times with exponential backoff. Query strings, fragments, usernames, and
passwords are redacted from uploader warnings and reports.

Custom remote/CAS artifact download requires a downloader executable configured
by the consumer environment.
`DD_TEST_OPTIMIZATION_BEP_ARTIFACT_DOWNLOADER` must point to one executable
file; if the provider needs an interpreter, fixed arguments, custom auth
headers, mTLS, signed header refresh, or a CAS client, wrap them in a script and
configure the wrapper path. The downloader must write an `outputs.zip` archive
to the requested `--output` path before `--bep-artifact-downloader-timeout-sec`
expires. The public rule only defines the downloader contract; it does not ship
credentials or a Datadog-internal CAS client.

The default uploader and artifact staging require Python 3.10 or newer. The
small Bash and PowerShell launchers resolve `DD_TEST_OPTIMIZATION_PYTHON`, then
`PYTHON`, then `python3`, then `python`. Only the explicit
`use_python_uploader = False` rollback path can upload local files without
Python. That legacy Bash path still requires `jq` for BEP freshness parsing,
schema validation, enrichment, and oversized-payload splitting.

### Retain unresolved outputs

The default Python uploader preserves unresolved source data before deleting
its owned BEP staging directories. This includes failed uploads, unprocessed
sources after interruption, their Bazel sidecars, and the non-secret context
needed to inspect them. Completed downloads also survive a later preparation
failure. Sources in owned fresh staging remain recoverable when freshness
rejects them; this does not authorize uploading them or select cached local
outputs. The catalog records missing expected targets alongside shard deficits.
An acknowledged source still follows `keep_payloads`;
with that setting enabled, retained files are marked `debug_original` because
they can also contain accepted events.

During uploads, the CI wrappers use `<report-dir>/retained` when `--report-dir` (`-ReportDir` in
PowerShell) points outside the wrapper's temporary root. Each invocation gets
its own directory and publishes `catalog.json` after verifying the copies. A
support-bundle-only report directory created inside the temporary root does not
select a durable destination. An explicit `--retained-outputs-dir`
(`-RetainedOutputsDir`) overrides the default.

For a standalone uploader, configure the destination explicitly; `--report-json`
alone does not select one:

```bash
bazel run //tools/test_optimization:dd_upload_payloads -- \
  --bep-json=.topt/test.bep.json --freshness-source=bep --freshness-mode=required \
  --retained-outputs-dir=.topt/retained
```

The uploader also accepts `DD_TEST_OPTIMIZATION_RETAINED_OUTPUTS_DIR`. An explicit
CLI value wins; a relative destination is resolved against the workspace.
Destinations inside staging, source-output directories, or the wrapper's
temporary root are rejected.

Without a durable destination, unresolved files remain in their original
location and owned staging roots are preserved. The wrapper keeps its entire
temporary root when needed data remains there or finalization cannot be
verified, including a missing or corrupt handoff after an abnormal exit. It
prints the path even without `--report-dir` or `--keep-tmp`. Copy, disk, or
catalog failures retain the original roots and return a nonzero uploader result;
the wrappers preserve the earlier test/doctor failure when one already exists.
Successful runs with no retained data clean up normally.

The additive `retention` report section gives the source count, catalog path,
original roots, and whether a durable destination was configured. Existing
source/request counters and exit policies keep their meanings. A catalog does
not turn failed tests, rejected uploads, or incomplete shard evidence into a
successful result. Dry-run sends nothing, leaves source bytes unchanged, and
keeps its existing disposable-copy cleanup behavior.

Retained data is for private inspection and operator-directed recovery. It has
no automatic replay command. Files can be pending subsets after a partial
upload; debug originals can include events already accepted. For an ephemeral
runner, configure private CI artifacts to include the entire retained directory,
including its catalog and contexts, with the repository's access and expiry
policy. A temporary path alone does not survive a later job. The standalone
legacy Bash/PowerShell uploaders do not provide this Python retention contract.

### Legacy execution-log fallback

Existing integrations that already generate `--execution_log_json_file` can keep
using `DD_TEST_OPTIMIZATION_EXECUTION_LOG_JSON` or `--execution-log-json` during
the BEP migration. BEP wins when both BEP and execution-log inputs are present.
New CI integrations should use BEP. The execution-log fallback is explicit-only:
passing `--execution_log_json_file=.topt/bazel-execution-log.json` to `bazel test`
is not enough by itself; also pass `--execution-log-json=.topt/bazel-execution-log.json`
or set `DD_TEST_OPTIMIZATION_EXECUTION_LOG_JSON` for the uploader run.

### Shards, runs, and retries

The doctor and default Python uploader associate fresh outputs with the BEP
invocation, target, configuration, test run, shard, and attempt. A cached shard
does not require a new payload and cannot satisfy a different fresh shard. Each
fresh shard needs a typed test-result event, or a PASSED result bound to Mini's
explicit completed zero-tests session (`test.session.empty_reason=zero_tests`
and a successful exit). Coverage, telemetry and generic hierarchy end events
do not satisfy that requirement.

All available fresh attempts are processed, including failed attempts in Bazel's
`test_attempts/attempt_N.outputs` directories. A later populated retry may satisfy
an earlier failed attempt of that same shard. An earlier populated attempt cannot
hide a later missing result. An empty output directory is not positive evidence
that a shard selected zero tests.

Strict BEP validation also checks announced events, summary run/shard/attempt
counts, BuildFinished and the final `last_message`. A completed build with
failed tests remains valid input. When Bazel retrieves a retry from cache, it
may emit one cached result while retaining historical attempt counts in the
summary. Those counts are bounds for cached history; announced events,
run/shard coverage and fresh-result evidence still need to be complete.

Retry ancestry requires a physical previous-attempt directory or a matching BEP
output mapping. A literal target with retry-like names is not attributed to its
parent, and a contradictory `bazel.target` sidecar is rejected before upload.

| Effective freshness mode | Missing test results for a selected or identified shard |
| --- | --- |
| `required` or `auto` with a selected BEP | Fail after processing other authorized usable payloads, regardless of `fail_on_error`. |
| `optional` | Fail when `fail_on_error = True`; otherwise report a warning. |
| `disabled` | No BEP completeness guarantee; other validation policies still apply. |

`--remote-artifacts=required` remains an independent policy: an unavailable
selected BEP carrier fails even with optional freshness and `fail_on_error=False`.
The Python uploader processes other usable fresh files before reporting that failure.

Under strict BEP validation, leaving `fail_on_error` false cannot suppress a
known missing-shard or incomplete-stream failure. Supply an exact expected-target catalog for the
strongest available check. Without one, only fresh sidecars or recognized test
payloads with a unique BEP association identify instrumented targets. A target
with no such evidence cannot be inferred to require Test Optimization payloads.

Use one BEP file per invocation. Repeating a file is idempotent, as is an identical
copy with the same build UUID. Different invocations remain distinct even when
their target names overlap. If they reuse an output path, or carriers disagree
about an output's source, the affected output is blocked rather than guessed;
other unambiguous outputs still proceed. Preserve separate artifact snapshots
when combining invocations whose targets overlap.

With a selected BEP, `auto` and `required` use the same strict checks in doctor
and the default Python uploader. Without a BEP, the doctor keeps its local
diagnostics; the uploader requires a supported source in CI and otherwise
keeps best-effort local discovery. An execution log filters outputs but cannot
prove BEP topology. Choose `required` for integrations that must always supply
a freshness source.
The standalone legacy Bash and PowerShell uploaders retain target-level
accounting gated by `fail_on_error`; they do not implement the Python uploader's
strict per-shard check. Run the doctor first and preserve its exit status when
using either rollback runtime.

### `DD_TEST_OPTIMIZATION_MAX_WAIT_SEC` behavior (including `0`)

`DD_TEST_OPTIMIZATION_MAX_WAIT_SEC` controls how long the uploader waits for
payload discovery/quiescence before proceeding.
- `> 0`: wait up to the configured budget for payload files to appear and settle.
- `0`: skip waiting loops immediately. When BEP freshness is configured, the
  uploader evaluates that BEP before applying no-payload failure policy, so an
  all-cached invocation is a no-op while missing fresh payloads still fail.
  Without BEP freshness, the configured no-payload/`fail_on_error` policy
  applies normally.

## Endpoints and headers

- Agentless (when `DD_TEST_OPTIMIZATION_AGENT_URL` unset):
  - Tests: `https://citestcycle-intake.<DD_SITE>/api/v2/citestcycle`
  - Coverage: `https://citestcov-intake.<DD_SITE>/api/v2/citestcov`
  - Requires `DD_API_KEY`
  - `DD_SITE` is validated as a hostname (ASCII-whitespace is trimmed first),
    with compatibility normalization for `app.`/`api.` prefixes and URL-shaped
    inputs; credentials/ports are rejected
  - Test/dev override: set `DD_TEST_OPTIMIZATION_AGENTLESS_URL` to use a custom
    base URL (agentless only)
- EVP proxy (when `DD_TEST_OPTIMIZATION_AGENT_URL` set):
  - Base: `${DD_TEST_OPTIMIZATION_AGENT_URL}/evp_proxy/v2/...`
  - Adds `X-Datadog-EVP-Subdomain` per endpoint
- Test payloads are JSON (msgpack is not available in Starlark). Coverage is
  multipart with `event` and `coveragex` parts.

## Reliability

### Python uploader

- Python mode uses a 10-second connection timeout and a 60-second socket-I/O
  timeout.
- Each logical request makes at most four total attempts: the initial attempt
  plus up to three retries, normally separated by 2 seconds.
- Connection failures, timeouts, HTTP `408`, HTTP `429`, and HTTP `5xx` are
  retryable. `Retry-After` is honored when the backend supplies it, with a
  60-second safety cap per retry so a response cannot stall a worker
  indefinitely.
- Other HTTP `4xx` responses are terminal after the first attempt. For test
  payloads, `413` indicates that the preventive split contract was violated.
  Coverage and telemetry are not split, so their `413` failures use the
  `upload_http_413` reason instead. No `413` is retried or triggers adaptive
  splitting.
- JSON, gzip, telemetry, and multipart bodies are prepared once per logical
  request and replayed byte-for-byte for every retry.
- Split test chunks are uploaded in event order and fail independently. After
  partial success, the source is atomically replaced with only the failed
  chunks so accepted events are not replayed; if every chunk fails or the
  replacement cannot be written, the original source is retained.
- A telemetry source and its synthetic rule-facts request are also attempted
  independently. After partial success, only the rejected prepared request is
  retained for the next invocation, without regenerating augmentation or
  replaying the accepted request. If retention fails, the original source is
  kept and the final result reports a warning.
- The temporary legacy Bash/curl and PowerShell implementations remain
  available only as an explicit opt-out rollback during the rollout window.
  The normalized policy above is the default uploader contract on Linux,
  macOS, and Windows.

### Final run summary

Every controlled completion prints six compact lines prefixed with
`[dd-uploader]`: `summary`, `files`, `types`, `split`, `requests`, and `cleanup`.
Together they report the mode and result, configured and peak workers, elapsed
time, file outcomes, per-type outcomes, created and uploaded chunks, request
attempts and retries, and deleted or retained files. The optional JSON report
contains the same aggregate result plus structured diagnostics for automation.

Dry-run mode reports planned requests but always reports zero attempted
requests and leaves every source file in place. Debug mode adds redacted
per-file and per-request diagnostics; it does not change the summary or the
result.

### Legacy Bash and PowerShell uploaders

- HTTP requests use a 60-second timeout.
- Failed requests are retried up to 3 times with a 2-second delay between
  attempts.
- Both transient errors (connection issues) and HTTP errors (4xx/5xx) trigger
  retries.
- After enrichment, test payloads larger than 4,500,000 bytes are split by
  their top-level `events` array before compression and transport. Each part
  preserves the original top-level envelope and remains at or below the split
  target when possible. This leaves headroom below the 5,000,000-byte intake
  limit.
- A single event between the split target and the intake limit is sent intact.
  A single event above the intake limit cannot be split and fails without an
  upload attempt.
- On Unix, splitting requires `jq`. Without it, payloads at or below the intake
  limit retain the existing unsplit upload path; larger payloads fail locally.
  PowerShell performs the same split with its built-in JSON support.
- Split parts are uploaded in event order and retry independently. A failed
  part does not prevent the uploader from attempting the remaining parts. After
  partial success, the retry payload is replaced with only the failed parts so
  accepted events are not replayed. If every part fails, retry persistence
  fails, or payload retention is explicitly enabled, the original source is
  retained.
- Terminal test-upload failures always log the HTTP status, up to 2,000
  characters of the response body, and the uncompressed, compressed, and
  transmitted byte counts. Response logging does not require debug mode.
- Behavior is consistent across Linux/macOS (bash/curl) and Windows
  (PowerShell-only runtime path; no Git Bash requirement).

## Metadata enrichment (`context.json`)

- The uploader resolves `context.json` in this order:
  1. `DD_TEST_OPTIMIZATION_CONTEXT_JSON` when it points to a readable file
  2. if exactly one bundled context exists, use that context for every payload
  3. if multiple bundled contexts exist, read sibling `bazel_target_metadata.json`, take `bazel.test_optimization.repo_name`, and use the matching bundled context for that payload
  4. if no context matches, retain and reject sources that declare a reporting
     service; older sources without that declaration keep the existing behavior
     of skipping the context merge
- When a `context.json` file is available, the uploader enriches each test
  payload by merging its keys into each event's `content.meta` or
  `content.metrics`, and it also normalizes top-level `metadata.*` runtime
  tags. Numbers become metrics; strings and booleans become meta values; other
  JSON values use their compact JSON representation. For legacy compatibility,
  JSON `null` therefore becomes the meta string `"null"` rather than being
  omitted.
- Bazel sidecar metadata from `bazel_target_metadata.json` is merged separately.
  For older sources without a reporting-service declaration, an unmatched
  repository keeps those Bazel tags and skips only the `context.json` merge.
- The legacy Bash uploader requires `jq`, including for small payloads. It exits
  with a configuration error when `jq` is absent, before sending any payloads.
- `context.json` contains non-secret CI/Git/OS/runtime tags for post-test
  enrichment. Do not add it to Go test inputs merely to select a reporting service.
- `DD_TEST_OPTIMIZATION_CONTEXT_JSON` is a runtime uploader override only. Do
  not pass it via `--repo_env`, do not treat it as sync-time configuration, and
  do not use it as the normal mixed-runtime wiring path.
- Bazel metadata is included as stable tags:
  `bazel.rule_name`, `bazel.rule_version`, `bazel.os`, and `bazel.arch`.
- When enrichment is active, those Bazel keys are merged into each test event
  alongside the existing CI, Git, OS, and runtime tags. This includes Go
  payloads that encode CI Visibility data as `span` events; those events still
  need the same Git and Bazel tags before upload.
- CODEOWNERS enrichment remains limited to non-span CI Visibility lifecycle and
  test events. Go span-form events still receive Git, context, and Bazel tags,
  but not `test.codeowners`.
- CODEOWNERS lookup order:
  - `<ci.workspace_path>/CODEOWNERS`
  - `<ci.workspace_path>/.github/CODEOWNERS`
  - `<ci.workspace_path>/.gitlab/CODEOWNERS`
  - `<ci.workspace_path>/docs/CODEOWNERS`
  - `<ci.workspace_path>/.docs/CODEOWNERS`
  - `<workspace>/...` equivalents
  - `./CODEOWNERS`
  - `<script_dir>/CODEOWNERS`
- Matching uses GitHub-style glob semantics with "last matching rule wins".
- CODEOWNERS enrichment is best-effort: parse/lookup failures and misses do not
  fail uploads; debug mode logs counters and skip reasons.

### Reporting service and application environment

When a target sidecar declares `bazel.test_optimization.service_name`, its
repository, runtime and service must match the selected sync context. Python,
Bash and PowerShell apply that context's service to `test`, `test_suite_end`,
`test_module_end`, and `test_session_end` events. They also recognize legacy CI
test spans by `content.type = "test"` with an absent or `span` event type.
Application spans and unknown event kinds retain their original services.

The same identity selects the target's Test Optimization telemetry service and
the matching sync facts. Runtime IDs, sequence IDs, application spans and
coverage correlations are preserved. A mismatch fails that source and retains
it; other valid sources still process. Older sidecars without the service field
retain their existing behavior.

The Go and Java macros no longer set `DD_SERVICE`. Declare any environment the application
test needs through `env` or `env_inherit`; this does not select a different sync
repository. No change to ddtest's instrumentation or payload format is required.

### Manifest-driven aggregate contexts

`test_optimization_manifest_sync` places every selected Go/Python runtime
context in one aggregate repository. Its
`:test_optimization_context` target carries a provider mapping deterministic
context keys to the matching `context.json`. Doctor and uploader convert those
entries into virtual repository keys of the form
`<aggregate_repo>_<context_key>`, which match the
`bazel.test_optimization.repo_name` written by selected targets.

The managed doctor should also consume
`@test_optimization_data//:expected_targets` through
`expected_targets_file`. The file contains the exact canonical labels from the
invocation manifest. Static `expected_targets` and the generated file may be
used together only when they describe the same set; disagreement is a hard
error.

A cached Bazel test and a platform-incompatible target skipped by Bazel do not
produce a fresh payload for the current invocation. With exact expected targets
configured on both doctor and uploader, fresh, cached, and platform-skipped BEP
results jointly satisfy invocation coverage. Only fresh outputs are validated
or uploaded; an invocation with only cached or skipped targets is a successful
no-op. A missing expected result is reported without blocking other fresh
payloads. Every fresh expected output that exists must independently contain a
handled payload, so one valid sibling output cannot hide an empty one.

### Advanced: reuse an already-fetched context file

If your workflow already resolved Test Optimization data during the test
command, you can avoid re-resolving the uploader context through external repo
labels by passing the existing `context.json` path directly at uploader runtime:

```bash
DD_API_KEY="$DD_API_KEY" \
DD_SITE="$DD_SITE" \
DD_TEST_OPTIMIZATION_CONTEXT_JSON="/abs/path/to/context.json" \
bazel run --config=test-optimization //:dd_upload_payloads -- \
  --bep-json="$bep_json" \
  --freshness-source=bep \
  --freshness-mode=required
```

This override is global for that uploader invocation. In mixed-runtime
workspaces, prefer bundling all relevant context targets and let the uploader
match them per payload instead of forcing one override path onto the entire run.

## Payload schema validation (best effort)

- Test payload schema validation runs only when all dependencies are available:
  bundled schema JSON, validator script, and `python3`.
- If validation dependencies are missing, validation is skipped and uploads
  continue.
- If validation runs and fails, the uploader logs a warning and continues.

## Test-time environment variables

`dd_topt_go_test` sets the following environment variables for instrumented
tests. Custom wrappers for other languages should set the same contract:

- `DD_TEST_OPTIMIZATION_MANIFEST_FILE`: runfile path to `manifest.txt` in the
  synced repo (`topt_data["manifest_path"]` aware of custom `out_dir`)
- `DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES`: always `"true"` so libraries write
  payloads to `TEST_UNDECLARED_OUTPUTS_DIR`

## Critical requirements

1. Use `bazel run` (not `bazel test`) for uploader execution
2. Use a single uploader target per workspace (no concurrent uploaders)
3. Tests must run locally or use the recommended remote-cache/RBE test config:
   `--remote_download_minimal --remote_download_regex=.*test[.]outputs.* --zip_undeclared_test_outputs`.
   Doctor/uploader should use `DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE=bep` so
   local `outputs.zip` carriers are staged through BEP.
4. Run uploader on the same machine/workspace where tests executed
5. When using downloaded test outputs from any cache, generate a fresh matching
   BEP file with `--build_event_json_file=<path>` for each Bazel test
   invocation and pass those paths to doctor/uploader with repeatable
   `--bep-json=<path>` plus
   `--freshness-source=bep --freshness-mode=required` so cached payloads are
   skipped.

For Go onboarding, the bootstrap validation script follows the same rule. It
runs upload only when the operator passes `--upload`:

```bash
./tools/test_optimization/validate_go_pilot.sh --no-upload
DD_API_KEY="$DD_API_KEY" DD_SITE="$DD_SITE" \
  ./tools/test_optimization/validate_go_pilot.sh --upload
```

The script does not print secrets and does not pass uploader credentials to the
test sandbox. Credentials are read by the uploader process at `bazel run` time.
