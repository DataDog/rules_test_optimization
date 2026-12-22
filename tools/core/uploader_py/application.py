# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Own the locked uploader lifecycle around independent file workers.

Preflight, postflight, and reporting live here so workers only process files.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import os
from pathlib import Path
import sys
import time
from typing import Callable, Iterable, TextIO

from topt_runtime.runfiles import RunfileResolutionError, RunfilesResolver
from topt_runtime.bep_execution import exclusively_cached_labels

from .config import ConfigError, UploaderConfig, validate_upload_credentials
from .coordinator import CoordinatorSettings, run_discovered_tasks
from .discovery import (
    DiscoveryError,
    DiscoveryResult,
    NativeDiscoveryUnavailable,
    ScanRoot,
    bind_output_roots,
    count_tasks_by_payload_type,
    discover_file_tasks,
    discover_file_tasks_with_ddtest,
    with_execution_strategies,
    resolve_local_testlogs_root,
    tests_executed,
    wait_for_quiescence,
)
from .doctor_checks import DoctorOutcome, context_records, load_doctor_config, run_doctor_checks
from .endpoints import EndpointSet
from .expected_targets import (
    ExpectedTargetsError,
    ExpectedTargetsPlan,
    load_expected_targets,
    select_expected_outputs,
)
from .freshness import (
    FreshnessError,
    FreshnessPlan,
    FreshnessPreparation,
    StagingOwnership,
    _resolve_doctor_runtime,
    filter_discovery_for_freshness,
    prepare_freshness,
    validate_fresh_outputs_accounted,
)
from .locking import WorkspaceLock, WorkspaceLockError
from .logging_utils import redact_url
from .metrics import PhaseRecorder, execution_environment
from .models import FileStatus, PayloadType
from .post_process import _log_stream, run_post_process
from .reporting import AggregateReport, LegacyReportContext, emit_report
from .retention import RetentionError, retain_pending_outputs, write_retention_status
from .resources import LoadedResources, ResourceError, ResourceInputs, load_resources
from .temporary import TemporaryDirectoryError
from .transport import HttpTransportError
from .worker_pool import WorkerPoolError


_CONTROLLED_ERRORS = (
    ConfigError,
    DiscoveryError,
    ExpectedTargetsError,
    ResourceError,
    FreshnessError,
    TemporaryDirectoryError,
    HttpTransportError,
    WorkerPoolError,
    WorkspaceLockError,
)


@dataclass(frozen=True)
class _ReportReason:
    """Explicit reason fields carried from lifecycle decisions into reporting."""

    code: str = ""
    message: str = ""
    next_steps: tuple[str, ...] = ()


def run_uploader(
    config: UploaderConfig,
    *,
    resolver: RunfilesResolver,
    endpoints: EndpointSet,
    logger: logging.Logger,
    stream: TextIO | None = None,
    transport_factory: Callable[[], object] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Execute one locked uploader invocation and release after reporting."""
    workspace_lock = WorkspaceLock(config.lock_workspace)
    try:
        return _run_uploader_with_lock(
            config,
            resolver=resolver,
            endpoints=endpoints,
            logger=logger,
            stream=stream,
            transport_factory=transport_factory,
            clock=clock,
            workspace_lock=workspace_lock,
        )
    finally:
        workspace_lock.release()


def _run_uploader_with_lock(
    config: UploaderConfig,
    *,
    resolver: RunfilesResolver,
    endpoints: EndpointSet,
    logger: logging.Logger,
    stream: TextIO | None,
    transport_factory: Callable[[], object] | None,
    clock: Callable[[], float],
    workspace_lock: WorkspaceLock,
) -> int:
    """Hold the workspace lock through preflight, cleanup, and reporting."""
    started = clock()
    phases = PhaseRecorder(clock)
    process_started = os.times()
    environment = execution_environment()
    expected_targets_plan = ExpectedTargetsPlan()
    freshness_plan = FreshnessPlan()
    freshness_preparation: FreshnessPreparation | None = None
    raw_discovery = _empty_discovery()
    freshness_skipped_count = 0
    report: AggregateReport | None = None
    report_reason: _ReportReason | None = None
    doctor_outcome: DoctorOutcome | None = None
    workers_completed = False
    retention_discovery: DiscoveryResult | None = None
    resources: LoadedResources | None = None
    staging_owner = StagingOwnership()

    _log_invocation(config, endpoints, resolver, logger)

    try:
        # The public wrapper keeps the lock through final report emission.
        with phases.phase("workspace_lock"):
            workspace_lock.acquire()
        ddtest = _post_process_executable(config, resolver)
        if ddtest is not None:
            exit_code = run_post_process(config, resolver=resolver, endpoints=endpoints, logger=logger,
                                         ddtest=ddtest, load_resources=_load_resources, stream=stream)
            if exit_code is not None:
                return exit_code
        expected_targets_plan = load_expected_targets(
            static_targets=config.rule.expected_targets,
            expected_targets_file_paths=(
                config.rule.expected_targets_file_path,
                config.rule.expected_targets_file_short_path,
            ),
            resolver=resolver,
            runtime_targets=config.runtime_expected_targets,
            runtime_targets_file=config.runtime_expected_targets_file,
            runtime_selection=config.rule.runtime_selection,
        )
        with phases.phase("resource_loading"):
            resources = _load_resources(config, resolver, logger)
        local_root = resolve_local_testlogs_root(
            explicit=config.testlogs_dir,
            workspace=config.workspace,
            cwd=Path.cwd(),
        )
        with phases.phase("freshness"):
            freshness_preparation = prepare_freshness(
                config,
                resolver=resolver,
                local_testlogs_root=local_root,
                expected_targets=expected_targets_plan.targets,
                logger=logger,
                staging_owner=staging_owner,
                ddtest=_ddtest_executable(config, resolver),
            )
        freshness_plan = freshness_preparation.plan
        logger.debug(
            "freshness prepared: selected_source=%s scan_roots=%s "
            "staged_roots=%s eligible=%d cached=%d remote_only=%d skipped_targets=%d",
            freshness_plan.selected_source,
            tuple(str(root.path) for root in freshness_preparation.scan_roots),
            tuple(str(path) for path in freshness_preparation.staged_roots),
            len(freshness_plan.eligible_outputs),
            len(freshness_plan.cached_outputs),
            len(freshness_plan.remote_only_outputs),
            len(freshness_plan.skipped_targets),
        )
        no_expected_payloads = _no_expected_payloads(
            expected_targets_plan,
            freshness_plan,
        )
        if (
            not freshness_preparation.scan_roots
            and config.fail_on_error
            and not no_expected_payloads
        ):
            if freshness_plan.ambiguous_labels.intersection(expected_targets_plan.targets):
                raise FreshnessError("BEP freshness is ambiguous: target reported as both platform-skipped and executed")
            raise DiscoveryError(
                "FAIL_ON_ERROR is set and no local or staged testlogs root was found"
            )
        with phases.phase("discovery_matching"):
            raw_discovery = _discover_payloads(
                config,
                freshness_preparation,
                no_expected_payloads=no_expected_payloads,
                logger=logger,
                ddtest=_ddtest_executable(config, resolver),
            )

            expected_discovery = select_expected_outputs(
                raw_discovery,
                expected_targets_plan,
                allow_missing=freshness_plan.selected_source == "bep",
                bep_outputs=freshness_plan.eligible_outputs,
            )
            freshness_selection = filter_discovery_for_freshness(
                expected_discovery,
                freshness_plan,
                freshness_mode=config.freshness_mode,
                expected_targets=expected_targets_plan.targets,
            )
        eligible_discovery = with_execution_strategies(
            freshness_selection.discovery,
            freshness_preparation.execution_strategies,
        )
        owned_roots = tuple(root.resolve() for root in freshness_preparation.staged_roots)
        eligible_by_id = {task.task_id: task for task in eligible_discovery.tasks}
        retained_tasks = tuple(eligible_by_id.get(task.task_id, task) for task in raw_discovery.tasks if task.task_id in eligible_by_id
            or any(task.source_path.resolve().is_relative_to(root) for root in owned_roots))
        retention_discovery = replace(raw_discovery, tasks=retained_tasks,
            discovered_by_type=count_tasks_by_payload_type(retained_tasks))
        freshness_skipped_outputs = freshness_selection.skipped_outputs
        freshness_skipped_count = len(freshness_skipped_outputs)
        for output_key in freshness_skipped_outputs:
            logger.debug("freshness skipped output_key=%s", output_key)
        _log_legacy_freshness_markers(
            config,
            freshness_plan,
            freshness_skipped_outputs,
            logger,
        )
        doctor_config = load_doctor_config(config, resolver, logger)
        if doctor_config is not None:
            # Sending deletes payloads: the doctor checks the outputs first.
            doctor_outcome = run_doctor_checks(
                doctor_runtime=_resolve_doctor_runtime(config, resolver),
                doctor_config=doctor_config,
                workspace=config.workspace,
                outputs=freshness_selection.checked_outputs,
                tasks=eligible_discovery.tasks,
                expected_targets=expected_targets_plan.targets,
                contexts=context_records(resources.context_plan) if resources is not None else (),
                ddtest=_ddtest_executable(config, resolver),
                report_json=config.doctor_report_json,
                settings={"freshness_source": config.freshness_source, "freshness_mode": config.freshness_mode,
                          "artifact_source": config.artifact_source, "remote_artifacts": config.remote_artifacts},
                preparation=freshness_preparation,
                stdout=stream,
                stderr=_log_stream(logger),
            )
        if eligible_discovery.tasks:
            validate_upload_credentials(config)
        else:
            logger.debug("credential validation skipped: no upload tasks")
        report = run_discovered_tasks(
            eligible_discovery,
            settings=CoordinatorSettings.from_config(config, _ddtest_executable(config, resolver)),
            endpoints=endpoints,
            resources=resources,
            logger=logger,
            transport_factory=transport_factory,
            clock=clock,
            measurements=phases,
        )
        workers_completed = True
        report = replace(
            report,
            discovered_by_type=raw_discovery.discovered_by_type,
        )
        if report.exit_code == 130:
            report_reason = _ReportReason(
                code="interrupted",
                message="Uploader interrupted after active workers finished.",
                next_steps=(
                    "Re-run the uploader to process retained and cancelled files.",
                ),
            )
        else:
            try:
                freshness_warning = validate_fresh_outputs_accounted(
                    freshness_plan,
                    eligible_discovery,
                    report.results,
                    expected_targets=expected_targets_plan.targets,
                    fail_on_error=config.fail_on_error,
                    identified_targets=freshness_selection.identified_targets,
                    ambiguous_outputs=freshness_selection.ambiguous_outputs,
                )
                if freshness_warning:
                    logger.warning("%s", freshness_warning)
                    report = replace(report, initialization_warning_codes=report.initialization_warning_codes + ("bep_missing_test_evidence",))
            except FreshnessError as exc:
                logger.error("%s", exc)
                report = replace(report, exit_code=exc.exit_code)
                if "remote-only" in str(exc).lower():
                    report_reason = _preflight_failure_reason(
                        config,
                        freshness_plan,
                        exc,
                    )
                else:
                    report_reason = _ReportReason(
                        code="fresh_output_without_payloads",
                        message=str(exc),
                        next_steps=(
                            "Inspect the fresh test.outputs payload directories.",
                        ),
                    )

        if not raw_discovery.tasks:
            if no_expected_payloads:
                report_reason = _ReportReason(
                    code="ok",
                    message=(
                        "All expected targets were cached or skipped as "
                        "platform-incompatible; nothing was uploaded."
                    ),
                )
            elif (
                tests_executed(freshness_preparation.scan_roots)
                and config.fail_on_error
            ):
                report = replace(report, exit_code=1)
                report_reason = _ReportReason(
                    code="tests_ran_without_payloads",
                    message="Tests ran but no payload files were found.",
                    next_steps=(
                        "Check that DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES=true is set.",
                    ),
                )
    except _CONTROLLED_ERRORS as exc:
        if freshness_preparation is None:
            freshness_preparation = staging_owner.snapshot()
            if freshness_preparation is not None:
                freshness_plan = freshness_preparation.plan
        exit_code = exc.exit_code if isinstance(exc, FreshnessError) else 2
        logger.error("%s", exc)
        report = _empty_report(
            config,
            exit_code=exit_code,
            elapsed_seconds=max(0.0, clock() - started),
            discovery=raw_discovery,
        )
        report_reason = _preflight_failure_reason(
            config,
            freshness_plan,
            exc,
        )
    except KeyboardInterrupt:
        report = _empty_report(config, exit_code=130, elapsed_seconds=max(0.0, clock() - started), discovery=raw_discovery)
        report_reason = _ReportReason(code="interrupted", message="Uploader interrupted during preparation.")
        raise
    finally:
        with phases.phase("staging_cleanup"):
            if freshness_preparation is None:
                freshness_preparation = staging_owner.snapshot()
            report, report_reason = _cleanup_staging(
                freshness_preparation,
                report,
                report_reason,
                config=config,
                discovery=raw_discovery,
                started=started,
                clock=clock,
                logger=logger,
                retention_discovery=retention_discovery,
                resources=resources,
                expected_targets=expected_targets_plan.targets,
            )

    assert report is not None
    if doctor_outcome is not None and doctor_outcome.exit_code and report.exit_code == 0:
        # The doctor's failure comes first; the payloads were still sent.
        report = replace(report, exit_code=doctor_outcome.exit_code)
        if report_reason is None or report_reason.code in ("", "ok"):
            report_reason = _ReportReason(doctor_outcome.reason_code, doctor_outcome.message, doctor_outcome.next_steps)
    # The coordinator measures only worker preparation and delivery. Final
    # invocation statistics must also include locking, BEP staging, discovery
    # quiescence, resource loading, and staging cleanup.
    process_finished = os.times()
    report = replace(
        report,
        elapsed_seconds=max(0.0, clock() - started),
        invocation_phase_times=phases.snapshot(),
        execution_environment=tuple(sorted(environment.items())),
        process_cpu_seconds=(
            max(0.0, process_finished.user - process_started.user),
            max(0.0, process_finished.system - process_started.system),
        ),
    )
    report_context = _legacy_context(
        config,
        freshness_plan=freshness_plan,
        raw_discovery=raw_discovery,
        staged_roots=(
            freshness_preparation.staged_roots
            if freshness_preparation is not None
            else ()
        ),
        freshness_skipped_count=freshness_skipped_count,
        report_reason=report_reason,
    )
    logger.debug(
        "emitting final report: exit_code=%d results=%d warnings=%s",
        report.exit_code,
        len(report.results),
        report.initialization_warning_codes,
    )
    if workers_completed:
        _log_legacy_result_markers(config, report, logger)
    emit_report(
        report,
        stream=stream if stream is not None else sys.stdout,
        report_json=config.report_json,
        legacy_report_context=report_context,
        log_level=config.log_level,
    )
    return report.exit_code


def _log_legacy_freshness_markers(
    config: UploaderConfig,
    freshness_plan: FreshnessPlan,
    skipped_outputs: tuple[str, ...],
    logger: logging.Logger,
) -> None:
    """Keep stable freshness markers after selecting Python by default."""
    if freshness_plan.selected_source == "bep":
        logger.info(
            "freshness filtering enabled: source=bep files=%d "
            "eligible_outputs=%d remote_only_outputs=%d",
            len(config.bep_json_files),
            len(freshness_plan.eligible_outputs),
            len(freshness_plan.remote_only_outputs),
        )
    elif freshness_plan.selected_source == "execution_log":
        logger.info("freshness filtering enabled: source=execution_log")
    elif config.freshness_mode == "disabled":
        logger.info("freshness filtering disabled")

    skipped_or_cached_outputs = sorted(
        set(skipped_outputs).union(
            output_key for _label, output_key in freshness_plan.cached_outputs
        )
    )
    if skipped_or_cached_outputs:
        logger.info("freshness summary: skipped_cached_or_non_current_outputs=%d", len(skipped_or_cached_outputs))
    for output_key in skipped_or_cached_outputs:
        logger.debug(
            "skipping cached or non-current test output: %s (freshness selection)",
            output_key,
        )


def _log_legacy_result_markers(
    config: UploaderConfig,
    report: AggregateReport,
    logger: logging.Logger,
) -> None:
    """Keep stable per-test result markers alongside the aggregate report."""
    successful_tests = tuple(
        result
        for result in report.results
        if result.payload_type is PayloadType.TEST
        and result.status is FileStatus.SUCCEEDED
    )
    if config.validate_enrichment:
        validation_prefix = "dry-run " if config.dry_run else ""
        for result in successful_tests:
            logger.debug(
                "%svalidated enriched test payload: %s",
                validation_prefix,
                result.source_path,
            )
    if config.dry_run:
        logger.info("dry-run validated %d test payloads", len(successful_tests))
    else:
        logger.info("uploaded %d test payloads", len(successful_tests))


def _cleanup_staging(
    freshness_preparation: FreshnessPreparation | None,
    report: AggregateReport | None,
    report_reason: _ReportReason | None,
    *,
    config: UploaderConfig,
    discovery: DiscoveryResult,
    started: float,
    clock: Callable[[], float],
    logger: logging.Logger,
    retention_discovery: DiscoveryResult | None = None,
    resources: LoadedResources | None = None,
    expected_targets: tuple[str, ...] = (),
) -> tuple[AggregateReport | None, _ReportReason | None]:
    """Retain unresolved data before releasing this invocation's staging roots."""
    cleanup_safe = freshness_preparation is not None
    preserve_staging = False
    retained_details: dict[str, object] = {}

    def record_failure(code: str, message: str) -> None:
        nonlocal report, report_reason, cleanup_safe
        cleanup_safe = False
        logger.error("%s", message)
        if report is None:
            report = _empty_report(config, exit_code=2,
                elapsed_seconds=max(0.0, clock() - started), discovery=discovery)
        report = replace(report, exit_code=report.exit_code or 2,
            initialization_warning_codes=tuple(dict.fromkeys(report.initialization_warning_codes + (code,))))
        if report_reason is None or report_reason.code in {"", "ok"}:
            report_reason = _ReportReason(code=code, message=message,
                next_steps=("Preserve the announced original outputs before cleaning temporary files.",))

    if not config.dry_run:
        try:
            owned_roots = freshness_preparation.staged_roots if freshness_preparation is not None else ()
            if retention_discovery is None:
                # Authorization may have failed before workers. Only inspect
                # staging roots we own, never unrelated local/cached outputs.
                retention_discovery = discover_file_tasks(tuple(ScanRoot(root, staged=True) for root in owned_roots))
            disposable = (config.artifact_staging_dir,)
            if config.wrapper_temp_root is not None:
                disposable += (config.wrapper_temp_root,)
            outcome = retain_pending_outputs(retention_discovery, report, freshness_preparation, resources,
                destination=config.retained_outputs_dir, disposable_roots=disposable,
                expected_targets=expected_targets, keep_payloads=config.keep_payloads,
                reason_code=report_reason.code if report_reason else "unknown")
            # An interrupted extraction may not yet have a published
            # test.outputs directory. Keep that owned scratch tree too; its
            # bytes cannot be authorized or cataloged as a completed source.
            if any(any(root.rglob(".test.outputs.tmp-*")) for root in owned_roots):
                preserve_staging = True
                cleanup_safe = False
                logger.warning("preserving incomplete BEP materialization in owned staging")
            if outcome.source_count:
                retained_details = {"sources": outcome.source_count, "catalog": str(outcome.catalog) if outcome.catalog else "",
                    "durable_destination_configured": config.retained_outputs_dir is not None,
                    "original_roots": [str(path) for path in outcome.original_roots]}
                if outcome.catalog is not None:
                    logger.warning("retained Test Optimization outputs: %s", outcome.catalog)
                else:
                    logger.warning("unresolved Test Optimization outputs: roots=%d first=%s; configure a durable retention/artifact destination for ephemeral CI",
                        len(outcome.original_roots), outcome.original_roots[0])
                    preserve_staging = preserve_staging or any(source.is_relative_to(root.resolve()) for source in outcome.original_roots for root in owned_roots)
                    if config.wrapper_temp_root is not None and any(path.is_relative_to(config.wrapper_temp_root.resolve()) for path in outcome.original_roots):
                        cleanup_safe = False
        except (OSError, RetentionError, DiscoveryError) as exc:
            preserve_staging = True
            retained_details = {"status": "failed", "durable_destination_configured": config.retained_outputs_dir is not None}
            record_failure("output_retention_failed", f"failed to retain outputs; preserve original roots: {exc}")

    if freshness_preparation is not None and not preserve_staging:
        try:
            freshness_preparation.cleanup()
        except FreshnessError as exc:
            record_failure("staging_cleanup_failed", f"failed to clean BEP staging: {exc}")
        else:
            logger.debug("BEP staging cleanup completed")
    elif preserve_staging:
        cleanup_safe = False
        roots = freshness_preparation.staged_roots if freshness_preparation is not None else ()
        logger.warning("preserving this invocation's BEP staging roots: count=%d first=%s",
            len(roots), roots[0] if roots else "unknown")

    try:
        write_retention_status(config.retention_status_file, config.wrapper_temp_root, cleanup_safe=cleanup_safe)
    except (OSError, RetentionError) as exc:
        record_failure("retention_status_failed", f"failed to publish temporary-output status: {exc}")
    if report is not None and retained_details:
        report = replace(report, retention=tuple(retained_details.items()))
    return report, report_reason


def _log_invocation(
    config: UploaderConfig,
    endpoints: EndpointSet,
    resolver: RunfilesResolver,
    logger: logging.Logger,
) -> None:
    """Record the immutable inputs that explain the rest of the run."""
    logger.debug(
        "effective config: mode=%s workers=%d validate_enrichment=%s "
        "gzip=%s keep_payloads=%s filter_prefix=%s fail_on_error=%s "
        "workspace=%s testlogs=%s freshness_source=%s freshness_mode=%s "
        "artifact_source=%s remote_artifacts=%s proxy_configured=%s",
        "dry-run" if config.dry_run else "upload",
        config.workers,
        config.validate_enrichment,
        config.gzip_payloads,
        config.keep_payloads,
        config.filter_prefix,
        config.fail_on_error,
        config.workspace,
        config.testlogs_dir or "auto",
        config.freshness_source,
        config.freshness_mode,
        config.artifact_source,
        config.remote_artifacts,
        bool(config.proxy_environment),
    )
    logger.debug(
        "endpoint mode=%s tests=%s coverage=%s telemetry=%s",
        "agentless" if endpoints.agentless else "evp",
        redact_url(endpoints.test_url),
        redact_url(endpoints.coverage_url),
        redact_url(endpoints.telemetry_url),
    )
    logger.debug(
        "runfiles snapshot: cwd=%s roots=%s workspace_names=%s manifest=%s "
        "manifest_entries=%d",
        resolver.cwd,
        tuple(str(path) for path in resolver.roots),
        resolver.workspace_names,
        resolver.manifest_path or "none",
        len(resolver.manifest_entries),
    )


def _no_expected_payloads(
    expected: ExpectedTargetsPlan,
    freshness: FreshnessPlan,
) -> bool:
    """Return whether BEP accounts for every target without a fresh payload."""
    expected_labels = frozenset(expected.targets)
    cached_labels = frozenset(exclusively_cached_labels(freshness.executions)) if freshness.executions else frozenset(label for label, _key in freshness.cached_outputs)
    accounted_labels = cached_labels.intersection(expected_labels).union(freshness.skipped_targets)
    return bool(
        expected_labels
        and accounted_labels == expected_labels
        and not freshness.eligible_outputs
        and not freshness.remote_only_outputs
        and not freshness.missing_output_labels
        and not freshness.ambiguous_labels.intersection(expected_labels)
        and not any(not execution.cached and execution.identity[1] in expected_labels for execution in freshness.executions)
    )


def _discover_payloads(
    config: UploaderConfig,
    preparation: FreshnessPreparation,
    *,
    no_expected_payloads: bool,
    logger: logging.Logger,
    ddtest: Path | None = None,
) -> DiscoveryResult:
    """Discover a stable source-file snapshot after freshness has authorized it.

    With the ddtest backend, ddtest walks and lists the testlogs in parallel;
    if it fails, the uploader warns once and discovers in Python.
    """
    selected_output_keys = {
        output_key
        for _label, output_key in preparation.plan.selected_artifact_outputs
    }
    for output_key in sorted(selected_output_keys):
        logger.debug("freshness eligible output_key=%s", output_key)
    native: list[Path] = [ddtest] if ddtest is not None else []
    fallback_warnings: list[str] = []

    # Any root other than the local and staged ones is a BEP root, which
    # supplies only the outputs bound to it, even when it is the only root.
    bep_roots = any(not root.staged and root.path.resolve() != preparation.local_root
                    for root in preparation.scan_roots)

    def scan() -> DiscoveryResult:
        if preparation.output_roots and bep_roots:
            return bind_output_roots(
                [scan_roots((root,), ()) for root in preparation.scan_roots],
                preparation.output_roots,
                local_root=preparation.local_root,
                max_depth=config.max_depth,
                staged_output_keys=selected_output_keys,
            )
        return scan_roots(preparation.scan_roots, selected_output_keys)

    def scan_roots(roots: tuple[ScanRoot, ...], staged_output_keys: Iterable[str]) -> DiscoveryResult:
        if native:
            try:
                return discover_file_tasks_with_ddtest(
                    native[0],
                    roots,
                    max_depth=config.max_depth,
                    staged_output_keys=staged_output_keys,
                )
            except NativeDiscoveryUnavailable as exc:
                logger.warning("ddtest_discovery_unavailable: discovering payloads in Python (%s)", exc)
                native.clear()
                fallback_warnings.append("ddtest_discovery_unavailable")
        discovery = discover_file_tasks(
            roots,
            max_depth=config.max_depth,
            staged_output_keys=staged_output_keys,
        )
        if fallback_warnings:
            discovery = replace(discovery, warning_codes=tuple(dict.fromkeys(fallback_warnings + list(discovery.warning_codes))))
        return discovery

    if no_expected_payloads:
        logger.debug(
            "all expected targets were cached or platform-skipped; "
            "skipping discovery wait"
        )
        return _empty_discovery()
    if not preparation.scan_roots:
        logger.debug("no local or staged testlogs roots were found")
        return scan()

    quiescence = wait_for_quiescence(
        scan,
        quiescent_seconds=config.quiescent_sec,
        max_wait_seconds=config.max_wait_sec,
    )
    discovery = quiescence.discovery
    logger.debug(
        "discovery settled: reason=%s elapsed=%.2fs outputs=%d files=%d",
        quiescence.reason,
        quiescence.elapsed_seconds,
        len(discovery.outputs),
        len(discovery.tasks),
    )
    return discovery


def _load_resources(
    config: UploaderConfig,
    resolver: RunfilesResolver,
    logger: logging.Logger,
) -> LoadedResources:
    """Resolve and log the read-only context shared by all workers."""
    resources = load_resources(
        resolver,
        ResourceInputs(
            context_override=config.context_json,
            context_manifest_paths=(
                config.rule.context_manifest_path,
                config.rule.context_manifest_short_path,
            ),
            telemetry_facts_manifest_paths=(
                config.rule.telemetry_facts_manifest_path,
                config.rule.telemetry_facts_manifest_short_path,
            ),
            schema_paths=(
                config.rule.schema_json_path,
                config.rule.schema_json_short_path,
            ),
            runtime_context_entries=config.runtime_context_entries,
            runtime_selection=config.rule.runtime_selection,
            workspace=config.workspace,
            invocation_cwd=config.invocation_cwd,
        ),
    )
    logger.debug(
        "resources resolved: primary_context=%s contexts=%d "
        "telemetry_facts=%d schema=%s warnings=%s",
        resources.primary_context_path or "none",
        len(resources.context_plan.by_repo),
        len(resources.telemetry_facts_paths),
        "loaded" if resources.schema is not None else "absent",
        resources.warning_codes,
    )
    return resources


def _post_process_executable(config: UploaderConfig, resolver: RunfilesResolver) -> Path | None:
    """ddtest, when the rule's ddtest runs the invocation with post-process."""
    return _ddtest_executable(config, resolver) if config.rule.post_process else None


def _ddtest_executable(config: UploaderConfig, resolver: RunfilesResolver) -> Path | None:
    """The ddtest executable in the uploader's runfiles, for the ddtest backend."""
    candidates = tuple(path for path in (config.rule.ddtest_path, config.rule.ddtest_short_path) if path)
    if config.uploader_backend != "ddtest" or not candidates:
        return None
    try:
        return resolver.resolve_file(candidates)
    except RunfileResolutionError:
        return None


def _empty_discovery() -> DiscoveryResult:
    return DiscoveryResult(
        outputs=(),
        tasks=(),
        discovered_by_type=count_tasks_by_payload_type(()),
    )


def _empty_report(
    config: UploaderConfig,
    *,
    exit_code: int,
    elapsed_seconds: float,
    discovery: DiscoveryResult,
) -> AggregateReport:
    return AggregateReport.create(
        dry_run=config.dry_run,
        exit_code=exit_code,
        configured_workers=config.workers,
        worker_threads=0,
        peak_active_workers=0,
        elapsed_seconds=elapsed_seconds,
        discovered_by_type=discovery.counts(),
        results=(),
        initialization_warning_codes=discovery.warning_codes,
    )


def _legacy_context(
    config: UploaderConfig,
    *,
    freshness_plan: FreshnessPlan,
    raw_discovery: DiscoveryResult,
    staged_roots: tuple[Path, ...],
    freshness_skipped_count: int,
    report_reason: _ReportReason | None,
) -> LegacyReportContext:
    final_reason = report_reason or _ReportReason()
    return LegacyReportContext(
        validate_enrichment=config.validate_enrichment,
        uploader_backend=config.uploader_backend,
        artifact_source=config.artifact_source,
        remote_artifacts=config.remote_artifacts,
        freshness_source=config.freshness_source,
        freshness_mode=config.freshness_mode,
        allow_cached_payload_uploads=config.freshness_disabled_explicitly,
        bep_files=tuple(str(path) for path in config.bep_json_files),
        freshness_selected_source=freshness_plan.selected_source,
        freshness_strict_completeness=freshness_plan.require_test_results,
        freshness_completeness_errors=freshness_plan.completeness_errors,
        freshness_eligible_outputs=len(freshness_plan.eligible_outputs),
        freshness_cached_outputs=len(freshness_plan.cached_outputs),
        freshness_remote_only_outputs=len(freshness_plan.remote_only_outputs),
        freshness_skipped_outputs=freshness_skipped_count,
        freshness_missing_output_labels=len(freshness_plan.missing_output_labels),
        freshness_skipped_targets=len(freshness_plan.skipped_targets),
        staging_dir=str(config.artifact_staging_dir),
        staged_testlogs_dirs=len(staged_roots),
        selected_remote_artifacts=len(freshness_plan.selected_artifact_outputs),
        staged_remote_artifacts=len(freshness_plan.staged_outputs),
        remote_artifacts_ignored=len(freshness_plan.blocked_labels),
        test_outputs_dirs=len(raw_discovery.outputs),
        reason_code=final_reason.code,
        reason=final_reason.message,
        next_steps=final_reason.next_steps,
    )


def _preflight_failure_reason(
    config: UploaderConfig,
    plan: FreshnessPlan,
    error: BaseException,
) -> _ReportReason:
    message = str(error)
    lower_message = message.lower()
    if not config.bep_json_files and (
        config.freshness_source == "bep"
        or config.artifact_source == "bep"
        or config.freshness_mode == "required"
    ):
        return _ReportReason(
            code="missing_bep_json",
            message=(
                "BEP freshness or artifact staging was required, but no BEP JSON "
                "was configured."
            ),
            next_steps=(
                "Pass --bep-json from the matching bazel test invocation.",
            ),
        )
    if plan.remote_only_outputs or "remote-only" in lower_message:
        return _ReportReason(
            code="bep_output_remote_only_without_downloader",
            message=(
                "BEP selected remote-only outputs that could not be materialized "
                "locally."
            ),
            next_steps=(
                "Enable --remote-artifacts=download with a downloader, or adjust "
                "Bazel remote download settings.",
            ),
        )
    if plan.cached_outputs and not plan.eligible_outputs:
        return _ReportReason(
            code="target_cached_by_bazel",
            message=(
                "Cached Bazel outputs did not satisfy the requested freshness "
                "contract."
            ),
            next_steps=(
                "Use the BEP from the exact matching bazel test invocation.",
            ),
        )
    return _ReportReason(
        code="upload_failed_unknown",
        message=message,
        next_steps=(
            "Correct the uploader configuration or freshness inputs and retry.",
        ),
    )
