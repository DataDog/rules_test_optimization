<!--
Unless explicitly stated otherwise all files in this repository are licensed under
the Apache 2.0 License.

This product includes software developed at Datadog
(https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.
-->

# Changelog

All notable changes to this project are documented in this file.

The format is based on Keep a Changelog and this project follows semantic
versioning.

## [Unreleased]

### Added

- `dd_topt_go_test` accepts `package_importpath`, the import path of the
  package under test for a test that sets neither `importpath` nor `embed`. It
  selects that package's payloads, and the macro sets
  `DD_TEST_OPTIMIZATION_GO_MODULE_ALIAS` so that Mini reports the test's
  label-derived packages under it.

### Changed

- Pins ddtest `pre-release-4120632`, whose Mini leaves room before Bazel's
  deadline for EFD retries, sends span events without test hierarchy IDs,
  gives suites and modules a `test.status`, names Bazel sessions after their
  target and shard, reports a label-derived test package under
  `DD_TEST_OPTIMIZATION_GO_MODULE_ALIAS`, and warns, as the doctor now does,
  on an output without test payloads (DataDog/ddtest#390, DataDog/ddtest#406).
  Its Mini also lowers testing's `-test.timeout` to a reserve before
  `TEST_TIMEOUT`, so a Go test that times out keeps its results even on an
  executor that kills it at the deadline
  (`DD_TEST_OPTIMIZATION_TIMEOUT_RESERVE_SECONDS`, `0` keeps rules_go's
  timeout), and reports promoted Testify methods, helper-declared subtests,
  generated test files and cgo packages under their source files, so their
  code owners match. `DD_TEST_OPTIMIZATION_KUBERNETES_POD_TAGS=true` tags
  events with the pod of a remote executor (DataDog/ddtest#433). Its
  post-process and doctor take outputs from the BEP's testlogs roots and tag
  `bazel.execution.strategy`, as the Python uploader and doctor do
  (DataDog/ddtest#434), and accept failed shards without test results under a
  required BEP (DataDog/ddtest#419).
- Go module groups get their own `settings.json`. It leaves out `di_enabled`
  and turns off test skipping and impacted tests, which Mini ignores or
  disables in Bazel, and keeps the attempt-to-fix retry count only for a
  module with an attempt-to-fix test, so a backend settings change that a
  module's tests do not read no longer invalidates their Bazel cache. The
  selector exposes the group's settings at the canonical
  `cache/http/settings.json` path, which it now derives from the manifest.
- The doctor warns, instead of failing, on a selected output without test
  payloads, which a test process that died or ran no test leaves: `missing
  test payloads under <output>; its test process wrote no Test Optimization
  results`. It still fails when no selected output has any JSON payload.
- The sync writes its per-module files without copying the whole service
  payload for each module and without a `mkdir` (PowerShell on Windows)
  process per file. The generated files are unchanged.

### Fixed

- The doctor and the uploader find the outputs of a test with its own
  configuration, such as a Go test that sets race, gotags or pure, under the
  `bazel-out/<configuration>-ST-<hash>/testlogs` root that the BEP reports for
  it. `bazel-testlogs` covers only the top-level configuration, so those
  outputs were missed, or an earlier run's copy under `bazel-testlogs` was
  uploaded instead. Each output comes from the root of the run that wrote it,
  even when that root is the only one; outputs that no run reports there are
  read only from `bazel-testlogs`, as are the outputs of a run whose root does
  not exist on the machine. The doctor finds those outputs without
  `bazel-testlogs` as well. Freshness that is disabled, even when the BEP is
  read to stage artifacts, or a BEP that optional freshness rejects or cannot
  find, leaves validation and upload on `bazel-testlogs`. Output keys keep a
  package named `testlogs`, such as `//pkg/testlogs:target`, in BEP and
  execution log freshness as in discovery.
- Every uploaded test event carries `bazel.execution.strategy`, the strategy
  that the BEP reports for the attempt that wrote it, such as `remote` or
  `linux-sandbox`, so results can be split by where they ran. Each attempt of a
  retried test keeps its own strategy; cached results have none.
- The language macros forward `exec_group_compatible_with` to the public test
  target as well as the hidden one. Since Bazel 9 the test action runs in the
  `test` exec group, which ignores `exec_compatible_with`, so the `.topt`
  target lost the caller's execution constraints.
- The Go companion escapes a label-derived import path as Go does, every byte
  that is a control character, a space, non-ASCII, `%` or `"`, so a test whose
  target name has such a character selects its module's payloads and gets its
  `DD_TEST_OPTIMIZATION_GO_MODULE_ALIAS`.
- The sync requests known tests in pages, as dd-trace-go does, and merges
  them into the same unpaginated `known_tests.json`. One request for a
  service with about 90,000 tests failed with HTTP `413`. A next page without
  a new cursor, or more than 1,000 pages, fails the sync instead of looping.
  Telemetry counts each page as a known-tests request.
- Under a required BEP, a shard that Bazel reports as failed or aborted may end
  without test results, as a test process that dies leaves it: the doctor
  warns `failed shard produced no test-result evidence`, counts the target as
  fresh, and the uploader accepts the shard. A passed shard without results
  still fails. A payload-less output's sidecar still goes through the metadata
  checks, and without a sidecar it matches its target only when metadata is
  optional.

## [2.1.0-rc.3]

This candidate pins ddtest `pre-release-0de984d`. One `bazel run` of the
uploader now validates and uploads: the uploader applies the checks of the
doctor that it names, and with ddtest it runs the whole invocation in one
process. On a 14,000-output corpus in a 4-CPU Linux container, a dry run
of the doctor and the uploader took 16.8 s in two runs with 2.1.0-rc.2 and
takes 4.6 s in one. In dd-source's CI, on about 14,800 test payloads, one
uploader run validated and uploaded them in 20 s; the doctor and the uploader
took 40 s together before.

### Added

- `dd_payload_uploader` accepts `doctor`, a `dd_test_optimization_doctor`
  whose checks it applies to the outputs it selects, in the same run. A failed
  check fails the run, but every fresh valid payload is still sent; the run
  exits with the doctor's failure unless the upload failed first.
  `--doctor-report-json`, or `DD_TEST_OPTIMIZATION_DOCTOR_REPORT_JSON`, writes
  the doctor's report, which records the expected targets (with `uploader` as
  their source), the BEP's targets and outputs and the staged artifacts as the
  standalone doctor's report does. `dd_test_optimization_targets` wires the
  doctor into its uploader.
- With the ddtest backend, the uploader runs the invocation with `ddtest
  instrument bazel post-process`, which reads each payload once and prepares
  test payloads by streaming. `post_process = False` restores the Python
  uploader with ddtest's upload. ddtest leaves an input that only the Python
  code reads, and Windows, to the Python uploader, which then applies the
  doctor's checks itself before sending anything. `post-process` honors
  `DD_TEST_OPTIMIZATION_BATCH_TEST_PAYLOADS` as the Python uploader does, and
  computes the BEP artifact roots itself, so the uploader no longer loads the
  doctor runtime for them. A ddtest older than the rules leaves the invocation
  to the Python uploader instead of failing.
- The doctor validates with `ddtest instrument bazel validate` and keeps its
  messages, report and exit status; it validates the outputs itself when
  ddtest leaves an input to it.

### Changed

- `run_test_optimization_ci.sh` and `.ps1`, the Go bootstrap's validation
  script, the Python bootstrap's commands and the examples run the uploader
  once instead of the doctor and then the uploader. The wrappers' doctor report
  is written by the uploader. Pass `--doctor-target` (`-DoctorTarget`) to also
  run a doctor on its own, for an uploader that does not name one; an uploader
  defined without `dd_test_optimization_targets` needs `doctor = ...` to keep
  the doctor's checks in the wrapper flow.
- The uploader no longer resolves every discovered payload path before it runs
  ddtest, since discovery already yields real paths, and the doctor computes
  output keys and payload counts without building intermediate paths. On
  14,000 test outputs, the uploader's Python work around ddtest drops from
  about 1 s to 0.3 s of CPU; reports are unchanged.

## [2.1.0-rc.2]

This candidate pins ddtest `pre-release-e82c6a0`, which the uploader, the
doctor, and Go instrumentation share. The uploader sends payloads with ddtest's
native uploader by default, and the doctor and the uploader use ddtest to list
outputs and parse the BEP. In dd-source's CI, on about 14,200 tests, the
uploader took 23 s instead of 1,359 s with the Python workers, and the doctor
17 s instead of 197 s.

### Changed

- The uploader sends the selected test and coverage payloads with ddtest's
  native uploader, `ddtest instrument bazel upload`, which prepares and sends
  them in parallel, and finds payloads with `ddtest instrument bazel discover`,
  which walks the testlogs in parallel. ddtest also reads each target's
  metadata sidecar and selects its context, so the uploader builds the plan from
  paths alone. Artifact staging and telemetry stay in Python. Set
  `uploader_backend = "python"`, or
  `DD_TEST_OPTIMIZATION_UPLOADER_BACKEND=python`, to keep the Python workers.
- The core module downloads ddtest `pre-release-e82c6a0` once for both the
  uploader and Go instrumentation, which pinned `pre-release-faa3999` before.
- The uploader's `workers` defaults to `0`: one worker per CPU for ddtest, and
  8 for the Python workers as before.
- The doctor lists each test output and parses each target sidecar once per
  run, and the uploader finds payloads without resolving every file. On 14,000
  test outputs, the doctor takes about half as long and the uploader's
  discovery about 40 percent less; reports are unchanged.
- The doctor lists and decodes test outputs in parallel with the module's
  ddtest, `ddtest instrument bazel inspect`, and reads only the files that
  ddtest cannot decode. On 14,000 test outputs it takes about half as long
  again; reports and messages are unchanged.
- With batching, each of ddtest's test requests counts on every source that it
  carried, as with the Python workers, so a failed batch no longer reports its
  other sources as failed before delivery or their shards as missing.
- The doctor and the uploader evaluate BEP freshness with ddtest, `ddtest
  instrument bazel freshness`, which parses the BEP in parallel. For input that
  the Python parser reads in its own way, ddtest leaves the files to it, so
  warnings and failures are unchanged.
- The doctor finds every expected target's outputs with one ddtest discovery,
  and under strict BEP freshness inspects only the outputs of fresh targets. On
  14,000 targets with 47 fresh, in a 4-CPU Linux container, the doctor takes
  1.3 s instead of about 7 s, and the uploader 1.4 s instead of 3.5 s.

### Upgrade notes

- WORKSPACE consumers that declare the module without the Go, Python, or Java
  helpers call `datadog_test_optimization_ddtest_repositories()` from
  `//tools/core:ddtest_release.bzl` once; Bzlmod needs no change.
- ddtest matches CODEOWNERS as GitHub does: in a GitHub file, rules with `!`
  negation or `[ ]` character classes assign no owners.

### Fixed

- Consumers can load the mock Datadog server and release helpers from the core
  module without adding development language rules. The Java example agent
  and test-only Skylib dependencies are scoped to development.

## [2.1.0-rc.1]

This candidate pins ddtest `pre-release-faa3999` for Go instrumentation.
Use the candidate's archive and checksum to try it before the stable release.

### Upgrade notes

- The Go wrapper preserves the test's environment. If a test depended on the
  previous injected `DD_SERVICE`, set it explicitly in the target's `env`.
  The uploader still assigns the Test Optimization service from target metadata.
- If you use `use_python_uploader = False` on Unix, install `jq` on the machine
  that runs the uploader. The legacy Bash uploader now fails when it cannot
  enrich a payload.

### Added

- The Python uploader can opt in to batching with `batch_test_payloads = True`
  or `DD_TEST_OPTIMIZATION_BATCH_TEST_PAYLOADS=1`. It groups compatible test
  payloads and keeps each process's runtime ID on its events.
- The Python uploader reports per-phase timings and bounded upload progress.
  Doctor and the uploader can read expected targets from a file, avoiding
  command-line size limits for large test selections.

- The Python uploader can opt in to persistent HTTP connections with
  `http_keep_alive = True` or `DD_TEST_OPTIMIZATION_HTTP_KEEP_ALIVE=1`.
  Each worker retains at most one connection, with the existing TLS, proxy
  and retry policy. The default remains disabled, independently of batching.

### Changed

- Go tests can explicitly skip duplicate nogo analysis with `nogo = False` while
  disabled Test Optimization retains the ordinary analysis policy. An optional
  adapter records original SDK/nogo settings for consumers whose rules_go already
  restores them on non-Go edges; upstream consumers keep the existing path.

- Batching stores shared enrichment once in the request metadata and preserves
  tags that vary by event or target. The uploader validates each emitted request.
- The Python uploader indexes test output paths before matching them to
  expected targets.
- Payload schema validation avoids repeated unsupported-keyword scans when a
  schema node contains none. Validation rules and diagnostics are unchanged.

### Fixed

- Go tests use parent-only CI Visibility so self-executed helpers preserve
  native Go failure output while Mini's managed process retries still run.
  The pinned ddtest `pre-release-faa3999` also counts `TestMain` preparation
  and repeated child startup when deciding whether another EFD sample fits.
  A long retry sequence can still reach the Bazel action timeout.
- The uploader assigns the CI hierarchy and target telemetry to the selected
  Test Optimization service and preserves application span services.
- PowerShell preserves empty and single-item JSON arrays when preparing
  outbound telemetry.
- The CI wrapper keeps rejected payloads and their reports for diagnosis and
  replay after the temporary staging directory is removed.
- New Go packages can use their selected service's full metadata bundle when
  their importpath is inside the configured Go module. Invalid explicit
  overrides and unproven module misses remain errors.
- Doctor and the Python uploader detect missing announced BEP results,
  inconsistent run/shard/attempt summaries and incomplete streams. `auto`
  with BEP now applies the same strict checks as `required`, independently of
  `fail_on_error`; usable fresh files are still processed before failure.
- A PASSED empty shard can be accounted for by Mini's explicit completed
  zero-tests session, in ordinary and opt-in batched uploads.

- Instrumented Go tests preserve configured argument expansion and runtime
  arguments, including locations in `data` selected by Go's `pure` or `race`
  configuration. Data binaries keep their linker definitions. Internal helpers
  accept test-only embedded libraries, and materialized test binaries retain
  the directory depth needed by relative shared-library paths.
- Windows instrumented tests use a native launcher so command-shell expansion
  cannot change quotes, percent signs, exclamation marks, or shell operators in
  arguments. The launcher preserves target metadata and the child exit code.
- Local-static Go descriptors can identify metadata repositories private to a
  Bzlmod extension with `repository_label`, resolved in the extension's mapping.
- Module-selection errors show a count and bounded sample of available groups
  instead of printing the complete catalog. Selection policy is unchanged.

## [2.0.0] - 2026-11-05

### Changed

- Go tests are instrumented by `ddtest instrument` instead of Orchestrion. This
  is a breaking change for Go consumers. `dd_topt_go_test` builds every enabled
  test with the Go SDK that `ddtest instrument` instruments, adds Mini's
  `testopt` library and a registration file to the hidden raw `go_test` (Mini
  is ddtest's Test Optimization runtime), and selects the instrumented
  toolchains through the public test's transition. Builds without instrumented
  tests fetch neither the instrumented SDKs nor Mini, and the instrumentation
  needs no host Go. ddtest v1.15.0 is pinned in
  `modules/go/topt_go_ddtest_repository.bzl`.
- Bzlmod root modules configure the SDK to instrument with
  `topt_go_ddtest.sdk(...)` (`go_mod`, `go_version`, `base_sdk_roots`,
  `exec_platforms`, `experiments`, `panic_hook`); the Go companion registers
  the toolchains. The instrumented toolchains honor
  `@io_bazel_rules_go//go/toolchain:sdk_version`; more `sdk` tags with
  `sdk_version` add SDK variants, such as a FIPS SDK, for Go targets that a
  transition below an instrumented test moves to another SDK, and any other
  value fails with what to configure. WORKSPACE consumers call
  `topt_go_ddtest_workspace_repositories(...)` after `go_rules_dependencies()`.
- The Go companion uses upstream `rules_go` from the Bazel Central Registry,
  `0.59.0` or newer, under the repository name `io_bazel_rules_go`. CI covers
  `rules_go` `0.59.0`, `0.60.0`, `0.61.1`, `0.62.0`, `0.63.0`, `0.64.2`, and
  `0.65.0`.
- `datadog_go_test_optimization_workspace_repositories` declares only the Go
  companion and fails when `rules_go` is not declared yet. Declare upstream
  `rules_go` as `io_bazel_rules_go` before calling it.
- Go target metadata reports `bazel.go.instrumentation.backend`,
  `bazel.go.instrumentation.version`, `bazel.go.instrumentation.release`,
  `bazel.go.instrumentation.contract`, `bazel.go.sdk.name`, and
  `bazel.go.sdk.version` instead of `bazel.go.orchestrion.enabled` and
  `bazel.go.orchestrion.mode`.
- The test-binary linker flags (`-s -w` where `rules_go` does not already
  strip) apply to every enabled Go test by default. `no-remote-exec` stays on
  the `TestRunner` action only.
- `dd_topt_go_stdlib_warmup` always builds the instrumented standard library,
  with or without `--config=test-optimization`.
- `dd_topt_go_bootstrap` writes a managed `topt_go_ddtest.sdk(...)` block
  (`go_version` from `--runtime-version`, otherwise `go_mod`) and adds
  `bazel_dep(name = "rules_go", version = "0.60.0")` when it is missing. It
  writes no `rules_go` override and runs no Go commands. Its WORKSPACE snippet
  declares upstream `rules_go` first and calls
  `topt_go_ddtest_workspace_repositories`. Published onboarding pins contain
  only the six `RTO_*` values.

### Fixed

- Go test registration respects legacy `// +build` constraints, including
  ignored generators and multiple constraint lines. A `//go:build` line takes
  precedence when both forms are present.

### Removed

- Orchestrion support: the `orchestrion_mode` and `orchestrion_pin_files`
  attributes of `dd_topt_go_test`, which now fail with a migration message;
  the `orchestrion` extension and `dd_topt_go_orchestrion_tool_repo`; pin
  files; `orchestrion.tool.go` and `orchestrion.yml`; and `dd-trace-go` version
  pinning in `go.mod`.
- The vendored `rules_go` forks (`third_party/rgo`,
  `third_party/rules_go_orchestrion`), their registry, consumer patch profiles,
  tooling, and CI jobs, and the fork blocks of release bundles. The WORKSPACE
  helper no longer accepts `rules_go_fetch`, `rules_go_upstream`, or
  `rules_go_variant`.
- Bootstrap flags `--write-orchestrion-files`, `--orchestrion-version`,
  `--dd-trace-go-version`, `--rules-go-remote`, `--rules-go-commit`,
  `--rules-go-upstream`, `--rules-go-variant`, `--rules-go-fetch`,
  `--check-go-repositories`, `--print-go-repository-updates`,
  `--go-repositories-file`, `--go-repositories-refresh-command`,
  `--go-binary`, and `--go-mod-sync`, and the `--variant`,
  `--rules-go-upstream`, `--dd-trace-go-version`, and `--orchestrion-version`
  flags of `print_go_onboarding_pins`.
- The Orchestrion and `rules_go` fork documents and the
  `rules-go-orchestrion-upstream-migration` agent skill.

### Migrating Go consumers

- Remove `orchestrion_mode` and `orchestrion_pin_files` from `dd_topt_go_test`
  calls and wrappers.
- Remove the `rules_go` override that points at the fork
  (`third_party/rgo/...`) and the `orchestrion` extension with its
  `rules_go_orchestrion_tool` repository, and depend on upstream `rules_go`
  `0.59.0` or newer. In WORKSPACE, declare upstream `rules_go` as
  `io_bazel_rules_go`, drop the fork arguments of
  `datadog_go_test_optimization_workspace_repositories`, and remove the
  `dd_topt_go_orchestrion_tool_repo` call.
- Delete `orchestrion.tool.go` and `orchestrion.yml`, and the Orchestrion and
  `dd-trace-go` requirements in `go.mod` that only served as pins.
- Add `topt_go_ddtest.sdk(go_mod = "//:go.mod")` to the root `MODULE.bazel`,
  or call `topt_go_ddtest_workspace_repositories(go_version = ...)` in
  WORKSPACE.
- Or rerun `dd_topt_go_bootstrap` without the flags listed above: it replaces
  the `# BEGIN Datadog Go Orchestrion bootstrap` block with the new managed
  block, and stops if an unmanaged `rules_go` override still points at the
  fork. If the old block's fork commit no longer loads, run the bootstrap from
  another workspace with `--workspace <path>`, or delete the block by hand. Old
  `# BEGIN Datadog Go Pin Files` blocks in BUILD files are harmless and can be
  deleted.
- Regenerate a validation script that 1.x wrote by rerunning the bootstrap with
  `--write-validation-script`. The old script queries a target of the `rules_go`
  fork and exits before it runs anything.
- If `go.mod` requires `github.com/DataDog/ddtest/ddto`, replace `go_deps`'
  copy with the generated Mini: `use_repo(topt_go_ddtest, "topt_go_ddtest_mini")`
  and `override_repo(go_deps, com_github_datadog_ddtest_ddto = "topt_go_ddtest_mini")`.
- Anything that read `bazel.go.orchestrion.*` from target metadata now reads
  `bazel.go.instrumentation.*` and `bazel.go.sdk.*`.

## [1.4.0] - 2026-10-29

### Added

- Release bundles with SHA256 checksums, archive-based installation snippets
  for core/companions/Go forks, and notes generated from this changelog. Tag
  workflows prepare a draft only after all release validations pass; manual
  branch runs produce a downloadable preview without publishing.

### Changed

- Recommend release archives for installation. Go Bzlmod bootstrap now infers
  and preserves checksum-pinned archive overrides and mirrors without requiring
  a Git override for the Orchestrion-enabled fork.
- Use Bazel `8.8.2` for repository and example validation.

### Fixed

- Exclude development-only Bazel configuration from the generated
  `workspace_runtime` and `bzlmod_runtime` Go patch profiles.

## [1.3.0] - 2026-10-21

### Added

- Added `test_optimization_manifest_sync` and
  `test_optimization_manifest_sync_extension` for consumer-managed,
  invocation-scoped Go/Python monorepo onboarding. The new aggregate
  repository exports target-to-context data, narrow per-context/per-module
  labels, bundled contexts, and a generated exact-target file without requiring
  a checked-in service registry.
- Added dynamic exact-target input support to the doctor and convenience
  target macro, plus integration coverage for disabled behavior, deterministic
  manifests, no-host-Go execution, multi-context enrichment, and metadata
  cache isolation.
- Reusable Go WORKSPACE helpers for config-gated metadata sync and fixed-name
  Orchestrion repository declaration, matching the public Go Bzlmod onboarding
  contract.
- Added a non-default `rules_go` v0.62.0 support line with the maintained
  Orchestrion integration and public consumer patch profile.
- Added a non-default `rules_go` v0.63.0 support line with the maintained
  Orchestrion integration and public consumer patch profile.
- Added `DD_TEST_OPTIMIZATION_LOG_LEVEL` with `ERROR`, `WARN`, `INFO`, and
  `DEBUG` levels for sync, doctor, and uploader diagnostics. The default is
  `INFO`; per-output cached-payload skip messages are available at `DEBUG`.

### Changed

- The uploader now defaults to the shared Python implementation on Linux,
  macOS, and Windows. When upgrading from `1.2.0`, install Python `3.10` or
  newer on the machine running `dd_upload_payloads`. Set
  `DD_TEST_OPTIMIZATION_PYTHON` or `PYTHON` if the interpreter is not available
  as `python3` or `python` on `PATH`. For a temporary rollback, set
  `use_python_uploader = False` on the workspace's `dd_payload_uploader`
  target to use the former Bash/curl or PowerShell uploader.
- Orchestrion repository bootstrap now reuses Go's configured or default build
  and module caches for ordinary Go work when they are writable, with a
  repository-local fallback for read-only environments. The Datadog cache is
  reserved for final patched bootstrap artifacts, and the config-disabled path
  leaves the persistent cache untouched. Cache discovery stays on the installed
  Go toolchain so read-only module caches cannot block fallback selection, and
  unsupported cache queries fall back instead of aborting bootstrap.
- Go payload selection now matches the exact module identifiers emitted by the
  test runtime, including escaped fallback target names and external `_test`
  packages. One package shard carries both internal and external test metadata
  when they run in the same test binary.
- Updated the maintained `rules_go` Orchestrion integration to Orchestrion
  `v1.12.0` and `dd-trace-go/v2` `v2.9.1`, preserving upstream test-variant
  resolution while retaining the Bazel-specific resolver compatibility layer.
  Orchestrion `v1.12.0` requires Go `1.25.0` or newer.
- The public Go Bzlmod extension now defaults `enabled_by_env` to `True`, so
  omitting `--config=test-optimization` disables metadata sync and Orchestrion
  together while the named config enables both.
- Config-gated Go and Python macros now consume disabled sync exports as real
  runtime no-ops while preserving the consumer's ordinary public test target.
  Go emits the public raw `go_test`; Python keeps the selected runner and applies
  the CI Visibility runtime kill switch.
- Python payload selection now derives the normal module identifier from runtime
  and Bazel package metadata, keeping explicit `module_identifier` values for
  repository-specific exceptions. When module groups are available, explicit
  identifiers and module-label overrides must match one; inferred or derived
  misses and metadata with no module groups retain the canonical full-bundle
  fallback.
- The Go WORKSPACE bootstrap template now generates one central config-gated
  `dd_go_test` wrapper. The former optimized wrapper name is a compatibility
  alias to that same function, not a second rollout path.
- Go consumers upgrading from `1.2.0` should rerun `dd_topt_go_bootstrap` with
  `--write-bazelrc` before or with the Rule upgrade. The managed `.bazelrc`
  update is idempotent and adds both metadata and Orchestrion activation to the
  `test-optimization` config. Consumers that deliberately retain manual
  always-enabled metadata may set `enabled_by_env = False`, but must also keep
  the Orchestrion build setting enabled.

### Fixed
- Release validation now rejects tags that do not match the core module
  version, while retaining the existing core/companion alignment checks.
- Generated Go payload and metadata helpers are manual and config-compatible,
  so wildcard `build`, `test`, and `cquery` commands work with Test Optimization
  disabled. Unconfigured `query` can still list the targets without analysis.
- Static Go descriptors now select payloads by the test package's effective
  `importpath`, using the synchronized repository's module catalog. This
  restores per-package cache invalidation without loading generated exports or
  eagerly resolving unselected service repositories.
- Go test analysis now fails with migration guidance when Test Optimization
  metadata is enabled but the global Orchestrion build setting is disabled,
  preventing a partial upgrade from silently dropping instrumentation.
- Config-disabled Go analysis now resolves stable empty Orchestrion repository
  targets before host-Go discovery or source fetching, so ordinary targets do
  not require Go to be installed merely because the integration is declared.
- Generated-profile verification now checks deterministic output bytes for
  `GoStdlib`, `GoSyntheticTestmainHelpers`, synthetic `GoCompilePkg`, and
  `GoLink` actions across every maintained `rules_go` version. The builder
  normalizes ephemeral execroot and Go work paths, CGO random seeds, source
  trim paths, and copied helper build IDs while preserving relative CGO input
  resolution. Ordinary Go actions cannot consume the instrumented stdlib
  cache.

## [1.2.0] - 2026-06-03

### Added
- Go companion support for `orchestrion_mode = "test_optimization"` on
  `dd_topt_go_test`, including bootstrap/docs wiring and integration coverage
  for the standard Go `testing` path.
- Go target metadata for the selected Orchestrion mode and test-binary linker
  optimization state.

### Changed
- Optimized Go Test Optimization builds by narrowing Orchestrion work to the
  test path, trimming synthetic test link inputs, and keeping ordinary package
  compiles on the plain rules_go path in `test_optimization` mode.
- Isolated Go Orchestrion dependency preparation so generated onboarding
  wiring is easier to validate and maintain.
- Updated the Python example `ddtrace` pin to `4.10.1`.

### Fixed
- Corrected mode-aware Go Test Optimization metadata so doctor/uploader
  validation can inspect the selected mode and linker optimization state.

## [1.1.0] - 2026-05-25

### Added
- Java companion now ships a WORKSPACE repository helper for non-bzlmod
  consumers.
- Java onboarding documentation skill to guide new Java consumers.

### Changed
- Refreshed documentation around the supported `test -> doctor -> dry-run
  enrichment -> upload` flow, large WORKSPACE Go onboarding, and current
  Orchestrion tracer pins.
- Hardened git repository URL handling by stripping URL userinfo before
  forwarding metadata.
- Improved sync schema parser fallback behavior to try Ruby after any PyYAML
  failure.
- Standardized Go example formatting and test diagnostics across single-service
  and multi-service examples.
- Added a workspace-wide Go tracer selection flow that supports:
  - shared `dd_trace_go_version` pins,
  - per-module `dd_trace_go_versions` pins for real SHA-based resolution,
  - bootstrap normalization of tags, pseudo-versions, branches, and commit
    SHAs into exact persisted versions,
  - mismatch checks that stop Bazel builds when the configured tracer versions
    and local Go module pins drift apart.
- Added CI hardening for Python dependency installation, Buildifier checks,
  gofmt checks, and fixture JSON validation.
- Added release automation workflow (`.github/workflows/release.yml`) to codify
  release runbook validation.
- Updated the default Go tracer pin for Bazel/Orchestrion onboarding from the
  previous pseudo-version to `v2.9.0-rc.2`.
- `UPLOADER_VERSION` now tracks `RULES_VERSION` so both move together in
  future releases.

### Fixed
- Core: preserve the raw executable basename in the Unix wrapper symlink so
  argv[0]-sensitive test binaries observe the expected name.
- Java: corrected the `testonly` selector so Java test targets are recognized
  consistently.

## [1.0.0] - 2026-02-19

### Added
- Initial public release of Datadog Test Optimization Bazel rules with:
  - repository/module sync rule for settings + known-tests + test-management
    payload retrieval,
  - workspace uploader target (`dd_payload_uploader`) for post-test payload upload,
  - generated runfile contracts (`test_optimization_files`,
    `test_optimization_context`, `module_<sanitized>`).
- Go companion module with `dd_topt_go_test` macro and importpath-aware payload
  selection.
- Python companion module with `dd_topt_py_test` analysis-time payload
  selection.
- Java companion module with `dd_topt_java_test` analysis-time payload
  selection.
- NodeJS companion module with `dd_topt_nodejs_test` analysis-time payload
  selection.
- .NET companion module with `dd_topt_dotnet_test` analysis-time payload
  selection.
- Ruby companion module with `dd_topt_ruby_test` analysis-time payload
  selection.
- Example workspaces for single-service and multi-service usage patterns.

### Changed
- Established CI validation matrix covering core rules, companion module,
  examples, and integration harnesses.
