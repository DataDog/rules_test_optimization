#!/usr/bin/env python3
# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Exercise the whole uploader lifecycle without backend access.

These tests isolate preflight, cleanup, and reporting regressions from HTTP behavior.
"""

from __future__ import annotations

from contextlib import redirect_stderr
import gzip
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from uploader_test_support import complete_bep_json
from uploader_test_support import (
    add_uploader_runtime_to_path,
    resolve_runfile as _runfile,
)

add_uploader_runtime_to_path()

from topt_runtime.runfiles import RunfilesResolver  # noqa: E402
from uploader_py.application import run_uploader  # noqa: E402
from uploader_py.config import parse_uploader_config  # noqa: E402
from uploader_py.endpoints import build_endpoints  # noqa: E402
from uploader_py.freshness import FreshnessError  # noqa: E402
from uploader_py.logging_utils import configure_logging  # noqa: E402
from uploader_py.reporting import AggregateReport  # noqa: E402
from uploader_py.transport import HttpResult  # noqa: E402


def _write_payload(output: Path, kind: str, name: str, body: object) -> Path:
    path = output / "payloads" / kind / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _bep_test_result(
    label: str,
    *,
    attempt: int = 1,
    status: str = "PASSED",
    output: Path | None = None,
    cached_locally: bool = False,
    cached_remotely: bool = False,
) -> dict[str, object]:
    test_action_output = (
        []
        if output is None
        else [{"name": "test.outputs", "uri": output.as_uri()}]
    )
    event: dict[str, object] = {
        "id": {
            "testResult": {
                "label": label,
                "run": 1,
                "shard": 1,
                "attempt": attempt,
            }
        },
        "testResult": {
            "status": status,
            "testActionOutput": test_action_output,
        },
    }
    result = event["testResult"]
    assert isinstance(result, dict)
    if cached_locally:
        result["cachedLocally"] = True
    if cached_remotely:
        result["executionInfo"] = {"cachedRemotely": True}
    return event


class ApplicationTests(unittest.TestCase):
    def test_reporting_service_keeps_telemetry_facts_with_each_target(self) -> None:
        for invalid in ("none", "identity", "application", "application-array"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                arguments = ["--freshness-mode=disabled", "--workers=1"]
                sources = []
                for name in ("one", "two"):
                    context_dir = root / ("repo-" + name)
                    context_dir.mkdir()
                    context_file = context_dir / "context.json"
                    service = "tests-" + name
                    context_file.write_text(json.dumps({"topt.sync.repository_name": "repo-" + name,
                        "service.name": service, "runtime.name": "go"}))
                    (context_dir / "telemetry_facts.json").write_text(json.dumps({"schema_version": 1,
                        "service_name": service, "runtime_name": "go", "counts": [{"name": "metric-" + name, "value": 1}], "distributions": []}))
                    arguments.append(f"--context-entry=repo-{name}={context_file}")
                    arguments.append("--expected-target=//pkg:" + name)
                    output = root / f"bazel-testlogs/pkg/{name}/test.outputs"
                    source = _write_payload(output, "telemetry", "batch.json", {"api_version": "v2", "request_type": "message-batch",
                        "runtime_id": "shared-runtime", "seq_id": 1, "application": {"service_name": "application-service",
                            "language_name": "go", "tracer_version": "v1.15.0"}, "payload": []})
                    if invalid.startswith("application") and name == "two":
                        payload = json.loads(source.read_bytes())
                        payload["application"] = [payload["application"]] if invalid == "application-array" else None
                        source.write_text(json.dumps(payload))
                    sources.append((source, source.read_bytes()))
                    (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:" + name,
                        "bazel.test_optimization.repo_name": "repo-" + name,
                        "bazel.test_optimization.service_name": "wrong-service" if invalid == "identity" and name == "two" else service,
                        "bazel.test_optimization.runtime_name": "go"}))
                report_path = root / "report.json"
                arguments.append(f"--report-json={report_path}")
                config = self._config(root, dry_run=False, runtime_selection=True,
                    expected_targets=("//pkg:one", "//pkg:two"), extra_arguments=tuple(arguments),
                    extra_environment={"DD_API_KEY": "dummy", "DD_TEST_OPTIMIZATION_KEEP_PAYLOADS": "true"})
                received = []

                class Transport:
                    def post_json(self, _url, _headers, body, **_kwargs):
                        received.append(json.loads(Path(body).read_bytes()))
                        return HttpResult(200, 1)

                    def close(self):
                        pass

                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(), transport_factory=Transport)

                self.assertEqual(int(invalid != "none"), rc, json.loads(report_path.read_text())["result"])
                self.assertEqual(["tests-one"] if invalid != "none" else ["tests-one", "tests-two"],
                    sorted(body["application"]["service_name"] for body in received))
                for body in received:
                    name = body["application"]["service_name"].split("-")[-1]
                    self.assertEqual("shared-runtime", body["runtime_id"])
                    self.assertEqual(1, body["seq_id"])
                    self.assertEqual(["metric-" + name], [series["metric"] for message in body["payload"] for series in message["payload"]["series"]])
                self.assertTrue(all(path.read_bytes() == original for path, original in sources))
                if invalid != "none":
                    report = json.loads(report_path.read_text())
                    code = "reporting_service_invalid" if invalid == "identity" else "invalid_telemetry_metadata"
                    self.assertEqual(1, report["failures"][code])

    def test_log_levels_preserve_payloads_selection_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            paths = []
            events = []
            for name, cached in (("fresh", False), ("cached", True)):
                output = root / "bazel-testlogs" / "pkg" / name / "test.outputs"
                paths.append(_write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {"meta": {"event.id": name}}}]}))
                (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:" + name, "bazel.package": "pkg"}))
                events.append(_bep_test_result("//pkg:" + name, output=output, cached_locally=cached))
            original = [path.read_bytes() for path in paths]
            bep = root / "bep.json"
            bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
            report_path = root / "report.json"
            reports = []
            for level in ("ERROR", "WARN", "INFO", "DEBUG"):
                config = self._config(root, allow_cached_payload_uploads=False,
                    extra_environment={"DD_TEST_OPTIMIZATION_LOG_LEVEL": level},
                    extra_arguments=("--freshness-source=bep", "--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))
                diagnostics, summary = StringIO(), StringIO()
                rc = run_uploader(config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, log_level=level, stream=diagnostics),
                    stream=summary, clock=lambda: 0.0)
                self.assertEqual(0, rc, diagnostics.getvalue())
                report = json.loads(report_path.read_text())
                self.assertEqual(1, report["files"]["succeeded"])
                self.assertEqual(1, report["bep"]["cached_outputs"])
                self.assertEqual(0, report["requests"]["attempted"])
                performance = report.pop("performance")
                self.assertIn("worker_phases", performance)
                self.assertGreaterEqual(performance["process_cpu_seconds"]["user"], 0)
                reports.append(report)
                self.assertEqual(original, [path.read_bytes() for path in paths])
                if level in ("ERROR", "WARN"):
                    self.assertEqual("", summary.getvalue())
                    self.assertNotIn("INFO:", diagnostics.getvalue())
                self.assertEqual(level == "DEBUG", "skipping cached or non-current test output:" in diagnostics.getvalue())
            self.assertTrue(all(report == reports[0] for report in reports))

    def test_bep_roots_and_strategies_reach_the_uploaded_events(self) -> None:
        """A test with its own configuration uploads from its BEP root, with its strategy."""
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root).resolve()
            testlogs = root / "bazel-testlogs"
            transitioned = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            outputs = {
                "plain": testlogs / "pkg" / "plain" / "test.outputs",
                "race": transitioned / "pkg" / "race" / "test.outputs",
                # An earlier run's copy, which top-level discovery would otherwise find first.
                "stale": testlogs / "pkg" / "race" / "test.outputs",
            }
            for name, output in outputs.items():
                _write_payload(output, "tests", "events.json",
                               {"version": 1, "events": [{"type": "test", "content": {"meta": {"event.id": name}}}]})
                label = "//pkg:" + ("race" if name == "stale" else name)
                (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": label, "bazel.package": "pkg"}))
            events = []
            for name, strategy in (("plain", "linux-sandbox"), ("race", "remote")):
                event = _bep_test_result("//pkg:" + name, output=outputs[name])
                event["testResult"]["executionInfo"] = {"strategy": strategy}
                events.append(event)
            bep = root / "bep.json"
            bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
            report_path = root / "report.json"
            config = self._config(root, dry_run=False, fail_on_error=True, allow_cached_payload_uploads=False,
                extra_environment={"DD_API_KEY": "dummy", "DD_TEST_OPTIMIZATION_KEEP_PAYLOADS": "true"},
                extra_arguments=("--freshness-source=bep", "--freshness-mode=required", "--workers=1",
                                 f"--bep-json={bep}", f"--report-json={report_path}"))
            received: dict[str, dict] = {}

            class Transport:
                def post_json(self, _url, _headers, body, **_kwargs):
                    data = body.read_bytes() if isinstance(body, Path) else bytes(body)
                    if data[:2] == b"\x1f\x8b":
                        data = gzip.decompress(data)
                    for event in json.loads(data).get("events", []):
                        meta = event["content"]["meta"]
                        received[meta["event.id"]] = meta
                    return HttpResult(200, 1)

                def close(self):
                    pass

            diagnostics = StringIO()
            rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=diagnostics),
                stream=StringIO(), transport_factory=Transport)

            self.assertEqual(0, rc, diagnostics.getvalue())
            self.assertEqual(["plain", "race"], sorted(received))
            self.assertEqual("linux-sandbox", received["plain"]["bazel.execution.strategy"])
            self.assertEqual("remote", received["race"]["bazel.execution.strategy"])
            self.assertEqual("//pkg:race", received["race"]["bazel.target"])

    def test_a_lone_bep_root_supplies_only_the_outputs_bound_to_it(self) -> None:
        """Without bazel-testlogs, the only BEP root still holds stale copies of other tests' outputs."""
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root).resolve()
            transitioned = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            outputs = {
                "race": transitioned / "pkg" / "race" / "test.outputs",
                # An earlier run of //pkg:old, whose current root is not on this machine.
                "old": transitioned / "pkg" / "old" / "test.outputs",
            }
            for name, output in outputs.items():
                _write_payload(output, "tests", "events.json",
                               {"version": 1, "events": [{"type": "test", "content": {"meta": {"event.id": name}}}]})
                (output / "bazel_target_metadata.json").write_text(
                    json.dumps({"bazel.target": "//pkg:" + name, "bazel.package": "pkg"}))
            elsewhere = root / "bazel-out" / "k8-fastbuild-ST-ffff" / "testlogs" / "pkg" / "old" / "test.outputs"
            events = [_bep_test_result("//pkg:race", output=outputs["race"]),
                      _bep_test_result("//pkg:old", output=elsewhere)]
            bep = root / "bep.json"
            bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
            config = self._config(root, dry_run=False, allow_cached_payload_uploads=False,
                extra_environment={"DD_API_KEY": "dummy", "DD_TEST_OPTIMIZATION_KEEP_PAYLOADS": "true",
                                   "TESTLOGS_DIR": ""},
                extra_arguments=("--freshness-source=bep", "--freshness-mode=required", "--workers=1",
                                 f"--bep-json={bep}"))
            received: list[str] = []

            class Transport:
                def post_json(self, _url, _headers, body, **_kwargs):
                    data = body.read_bytes() if isinstance(body, Path) else bytes(body)
                    if data[:2] == b"\x1f\x8b":
                        data = gzip.decompress(data)
                    received.extend(event["content"]["meta"]["event.id"] for event in json.loads(data).get("events", []))
                    return HttpResult(200, 1)

                def close(self):
                    pass

            diagnostics = StringIO()
            run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=diagnostics),
                stream=StringIO(), transport_factory=Transport)

            self.assertEqual(["race"], received, diagnostics.getvalue())

    def _config(
        self,
        root: Path,
        *,
        dry_run: bool = True,
        fail_on_error: bool = False,
        expected_targets: tuple[str, ...] = (),
        runtime_selection: bool = False,
        allow_cached_payload_uploads: bool = True,
        extra_arguments: tuple[str, ...] = (),
        extra_environment: dict[str, str] | None = None,
    ):
        config_path = root / "uploader-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "quiescent_sec": 0,
                    "max_wait_sec": 0,
                    "fail_on_error": fail_on_error,
                    "expected_targets": expected_targets,
                    "runtime_selection": runtime_selection,
                    "workers": 3,
                    "rules_version": "rules-test",
                    "uploader_version": "uploader-test",
                    "workspace_name": "workspace",
                    "doctor_runtime_path": str(
                        _runfile("tools/core/test_optimization_doctor.py")
                    ),
                }
            ),
            encoding="utf-8",
        )
        environment = {
            "BUILD_WORKSPACE_DIRECTORY": str(root),
            "TESTLOGS_DIR": str(root / "bazel-testlogs"),
        }
        environment.update(extra_environment or {})
        arguments = ["--config", str(config_path)]
        if dry_run:
            arguments.append("--dry-run")
        if allow_cached_payload_uploads:
            arguments.append("--allow-cached-payload-uploads")
        arguments.extend(extra_arguments)
        return parse_uploader_config(
            arguments,
            environ=environment,
            cwd=root,
        )

    def test_runtime_target_file_limits_payloads_through_public_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = []
            for name in ("selected", "unselected"):
                output = root / "bazel-testlogs" / "pkg" / name / "test.outputs"
                paths.append(_write_payload(output, "tests", "events.json", {"events": [{"content": {"meta": {"event.id": name}}}]}))
            target_file = root / "targets λ.json"
            target_file.write_text('{"schema_version":1,"targets":["//pkg:selected"]}')
            report_file = root / "report.json"
            config = self._config(root, extra_arguments=(
                f"--expected-targets-file={target_file}", f"--report-json={report_file}"))
            rc = run_uploader(config,
                resolver=RunfilesResolver.from_environment(environ={}, cwd=root),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
            self.assertEqual(0, rc)
            report = json.loads(report_file.read_text())
            self.assertEqual(1, report["files"]["succeeded"])
            self.assertEqual(2, report["files"]["discovered"])
            self.assertEqual(1, report["files"]["eligible"])
            self.assertTrue(all(path.is_file() for path in paths))

    def test_dry_run_prepares_all_types_prints_stats_and_writes_schema_v1(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "bazel-testlogs" / "pkg" / "target" / "test.outputs"
            sources = (
                _write_payload(
                    output,
                    "tests",
                    "events.json",
                    {"events": [{"content": {"meta": {"event.id": "1"}}}]},
                ),
                _write_payload(
                    output,
                    "coverage",
                    "coverage.json",
                    {"files": []},
                ),
                _write_payload(
                    output,
                    "telemetry",
                    "telemetry.json",
                    {
                        "api_version": "v2",
                        "request_type": "app-started",
                        "runtime_id": "runtime",
                        "application": {
                            "service_name": "service",
                            "language_name": "python",
                        },
                    },
                ),
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                extra_arguments=(
                    f"--report-json={report_path}",
                    "--validate-enrichment",
                    "--expected-enriched-tag=event.id",
                ),
            )
            stream = StringIO()
            log_stream = StringIO()

            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=True, stream=log_stream),
                stream=stream,
            )

            self.assertEqual(0, exit_code)
            self.assertTrue(all(source.is_file() for source in sources))
            self.assertIn("files: discovered=3", stream.getvalue())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(1, report["schema_version"])
            self.assertEqual(3, report["files"]["succeeded"])
            self.assertEqual(3, report["requests"]["planned"])
            self.assertEqual(0, report["requests"]["attempted"])
            self.assertEqual("upload_skipped_dry_run", report["result"]["reason_code"])
            self.assertEqual(
                str(config.artifact_staging_dir),
                report["artifacts"]["staging_dir"],
            )
            self.assertIn("task=file-000001", log_stream.getvalue())
            self.assertIn("freshness filtering disabled", log_stream.getvalue())
            self.assertIn(
                "dry-run validated enriched test payload",
                log_stream.getvalue(),
            )
            self.assertIn("dry-run validated 1 test payloads", log_stream.getvalue())

            normal_log_stream = StringIO()
            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=normal_log_stream),
                stream=StringIO(),
            )

            self.assertEqual(0, exit_code)
            self.assertNotIn(
                "dry-run validated enriched test payload",
                normal_log_stream.getvalue(),
            )
            self.assertIn(
                "dry-run validated 1 test payloads",
                normal_log_stream.getvalue(),
            )

    def test_success_statistics_report_full_invocation_elapsed_time(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "bazel-testlogs" / "pkg" / "target" / "test.outputs"
            _write_payload(
                output,
                "tests",
                "events.json",
                {"events": [{"content": {}}]},
            )
            config = self._config(root)
            stream = StringIO()
            now = [100.0]

            def advance_after(function, seconds):
                def measured(*args, **kwargs):
                    result = function(*args, **kwargs)
                    now[0] += seconds
                    return result
                return measured

            from uploader_py import application
            report_path = root / "report.json"
            config = self._config(root, extra_arguments=(f"--report-json={report_path}",))
            with (
                mock.patch.object(application, "prepare_freshness", side_effect=advance_after(application.prepare_freshness, 8)),
                mock.patch.object(application, "_discover_payloads", side_effect=advance_after(application._discover_payloads, 2)),
                mock.patch.object(application, "_cleanup_staging", side_effect=advance_after(application._cleanup_staging, 15)),
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=stream,
                    clock=lambda: now[0],
                )

            self.assertEqual(0, exit_code)
            self.assertIn("elapsed=25.00s", stream.getvalue())
            performance = json.loads(report_path.read_text())["performance"]
            phases = performance["invocation_phases"]
            self.assertEqual(8, phases["freshness"]["wall_seconds"])
            self.assertEqual(2, phases["discovery_matching"]["wall_seconds"])
            self.assertEqual(15, phases["staging_cleanup"]["wall_seconds"])
            self.assertGreater(performance["processed_source_bytes"], 0)
            self.assertGreater(performance["prepared_body_bytes"], 0)

    def test_agentless_upload_without_payloads_does_not_require_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            (root / "bazel-testlogs").mkdir()
            report_path = root / "report.json"
            config = self._config(
                root,
                dry_run=False,
                extra_arguments=(f"--report-json={report_path}",),
            )
            transport_factory = mock.Mock(
                side_effect=AssertionError("transport must not be created")
            )

            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=StringIO()),
                stream=StringIO(),
                transport_factory=transport_factory,
            )

            self.assertEqual(0, exit_code)
            transport_factory.assert_not_called()
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(0, report["files"]["discovered"])
            self.assertEqual(0, report["requests"]["attempted"])

    def test_agentless_upload_with_payload_requires_api_key_before_workers(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "bazel-testlogs" / "pkg" / "target" / "test.outputs"
            _write_payload(
                output,
                "tests",
                "events.json",
                {"events": [{"content": {}}]},
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                dry_run=False,
                extra_arguments=(f"--report-json={report_path}",),
            )
            transport_factory = mock.Mock(
                side_effect=AssertionError("transport must not be created")
            )

            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=StringIO()),
                stream=StringIO(),
                transport_factory=transport_factory,
            )

            self.assertEqual(2, exit_code)
            transport_factory.assert_not_called()
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(1, report["files"]["discovered"])
            self.assertEqual(0, report["files"]["processed"])
            self.assertEqual(0, report["requests"]["attempted"])

    def test_fail_on_error_reports_tests_without_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            testlogs = root / "bazel-testlogs"
            marker = testlogs / "pkg" / "target" / "test.log"
            marker.parent.mkdir(parents=True)
            marker.write_text("ran", encoding="utf-8")
            report_path = root / "report.json"
            config = self._config(
                root,
                fail_on_error=True,
                extra_arguments=(f"--report-json={report_path}",),
            )

            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=StringIO()),
                stream=StringIO(),
            )

            self.assertEqual(1, exit_code)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual("tests_ran_without_payloads", report["result"]["reason_code"])
            self.assertEqual(0, report["files"]["processed"])

    def test_shard_gap_exit_policy_preserves_valid_payloads(self) -> None:
        for mode, fail_on_error in (("required", False), ("required", True), ("optional", False), ("optional", True)):
            for explicit_targets in (False, True):
                with self.subTest(mode=mode, fail_on_error=fail_on_error, explicit_targets=explicit_targets), tempfile.TemporaryDirectory() as raw_root:
                    root = Path(raw_root)
                    outputs = [root / "bazel-testlogs" / "pkg" / "target" / f"shard_{n}_of_2" / "test.outputs" for n in (1, 2)]
                    _write_payload(outputs[0], "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
                    _write_payload(outputs[1], "coverage", "coverage.json", {"files": []})
                    events = []
                    for shard, output in enumerate(outputs):
                        (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:target"}))
                        event = _bep_test_result("//pkg:target", output=output)
                        event["id"]["testResult"]["shard"] = shard
                        events.append(event)
                    bep = root / "bep.ndjson"
                    bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
                    report_path = root / "report.json"
                    config = self._config(root, fail_on_error=fail_on_error,
                        expected_targets=("//pkg:target",) if explicit_targets else (),
                        allow_cached_payload_uploads=False,
                        extra_arguments=("--freshness-source=bep", f"--freshness-mode={mode}", f"--bep-json={bep}", f"--report-json={report_path}"))
                    rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                        endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
                    self.assertEqual(int(mode == "required" or fail_on_error), rc)
                    report = json.loads(report_path.read_text())
                    self.assertEqual(1, report["payload_types"]["test"]["succeeded"])
                    if rc:
                        self.assertIn("shard", report["result"]["reason"])
                    else:
                        self.assertIn("bep_missing_test_evidence", report["warnings"])
                    self.assertTrue((outputs[0] / "payloads/tests/events.json").exists())

    def test_optional_freshness_rejects_ambiguous_non_test_outputs_without_sidecar(self) -> None:
        payloads = (
            ("coverage", {"files": []}),
            ("telemetry", {"api_version": "v2", "request_type": "app-started"}),
            ("tests", {"events": [{"type": "test_session_end", "content": {}}]}),
        )
        for kind, payload in payloads:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "bazel-testlogs/pkg/ambiguous/test.outputs"
                source = _write_payload(output, kind, "events.json", payload)
                original = source.read_bytes()
                fresh = _bep_test_result("//pkg:ambiguous", output=output)
                cached = _bep_test_result("//pkg:ambiguous", output=output, cached_locally=True)
                cached["id"]["testResult"]["run"] = 2
                bep = root / "bep.json"
                bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in (fresh, cached)), invocation=str(bep)))
                report_path = root / "report.json"
                config = self._config(root, allow_cached_payload_uploads=False,
                    extra_arguments=("--freshness-mode=optional", f"--bep-json={bep}", f"--report-json={report_path}"))

                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())

                report = json.loads(report_path.read_text())
                self.assertEqual(2, rc)
                self.assertIn("ambiguous", report["result"]["reason"])
                self.assertEqual(0, report["requests"]["attempted"])
                self.assertEqual(original, source.read_bytes())

    def test_optional_freshness_ignores_remote_outputs_from_uninstrumented_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "bazel-testlogs/pkg/instrumented/test.outputs"
            _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
            (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:instrumented"}))
            remote = _bep_test_result("//pkg:ordinary")
            remote["testResult"]["testActionOutput"] = [{
                "name": "test.outputs", "pathPrefix": ["bazel-out", "config", "testlogs", "pkg", "ordinary"],
                "uri": "bytestream://cache.example/blobs/ordinary-log/100",
            }]
            bep = root / "bep.json"
            bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in (
                _bep_test_result("//pkg:instrumented", output=output), remote)), invocation=str(bep)))
            report_path = root / "report.json"
            config = self._config(root, fail_on_error=True, allow_cached_payload_uploads=False,
                extra_arguments=("--freshness-mode=optional", f"--bep-json={bep}", f"--report-json={report_path}"))

            rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())

            report = json.loads(report_path.read_text())
            self.assertEqual(0, rc, report["result"])
            self.assertEqual(1, report["payload_types"]["test"]["succeeded"])
            self.assertEqual(1, report["bep"]["remote_only_outputs"])

    def test_required_remote_outputs_fail_after_usable_results_with_optional_freshness(self) -> None:
        for expected in ((), ("//pkg:instrumented", "//pkg:remote")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "bazel-testlogs/pkg/instrumented/test.outputs"
                source = _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
                (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:instrumented"}))
                remote = _bep_test_result("//pkg:remote")
                remote["testResult"]["testActionOutput"] = [{
                    "name": "test.outputs", "pathPrefix": ["bazel-out", "config", "testlogs", "pkg", "remote"],
                    "uri": "bytestream://cache.example/blobs/remote-log/100",
                }]
                bep = root / "bep.json"
                bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in (
                    _bep_test_result("//pkg:instrumented", output=output), remote)), invocation=str(bep)))
                report_path = root / "report.json"
                config = self._config(root, fail_on_error=False, expected_targets=expected,
                    allow_cached_payload_uploads=False, extra_arguments=("--freshness-mode=optional",
                        "--remote-artifacts=required", "--artifact-source=local", f"--bep-json={bep}", f"--report-json={report_path}"))

                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())

                report = json.loads(report_path.read_text())
                self.assertEqual(1, report["payload_types"]["test"]["succeeded"])
                self.assertTrue(source.exists())
                self.assertEqual(2, rc, report["result"])
                self.assertEqual("bep_output_remote_only_without_downloader", report["result"]["reason_code"])

    def test_cross_label_output_collision_does_not_block_a_valid_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outputs = []
            events = []
            for name in ("valid", "contested"):
                output = root / "bazel-testlogs/pkg" / name / "test.outputs"
                outputs.append(output)
                _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
                (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:" + name}))
                events.append(_bep_test_result("//pkg:" + name, output=output))
            events.append(_bep_test_result("//pkg:other", output=outputs[1]))
            contested = outputs[1] / "payloads/tests/events.json"
            original = contested.read_bytes()
            bep = root / "bep.json"
            bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
            report_path = root / "report.json"
            config = self._config(root, expected_targets=("//pkg:valid", "//pkg:contested", "//pkg:other"),
                allow_cached_payload_uploads=False,
                extra_arguments=("--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))

            rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())

            report = json.loads(report_path.read_text())
            self.assertEqual(2, rc)
            self.assertEqual(1, report["payload_types"]["test"]["succeeded"])
            self.assertIn("ambiguous", report["result"]["reason"])
            self.assertEqual(original, contested.read_bytes())

    def test_ambiguous_output_is_blocked_while_proven_sibling_is_processed(self) -> None:
        for cached in (False, True):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                events = []
                paths = []
                for name in ("valid", "ambiguous"):
                    output = root / "bazel-testlogs/pkg" / name / "test.outputs"
                    paths.append(_write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]}))
                    (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:" + name}))
                    events.append(_bep_test_result("//pkg:" + name, output=output))
                duplicate = _bep_test_result("//pkg:ambiguous", output=paths[1].parents[2], cached_locally=cached)
                duplicate["id"]["testResult"]["run"] = 2
                events.append(duplicate)
                bep = root / "bep.json"
                bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
                report_path = root / "report.json"
                config = self._config(root, allow_cached_payload_uploads=False,
                    expected_targets=("//pkg:valid", "//pkg:ambiguous"),
                    extra_arguments=("--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))
                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
                self.assertEqual(2, rc)
                report = json.loads(report_path.read_text())
                self.assertEqual(1, report["payload_types"]["test"]["succeeded"])
                self.assertEqual(1, report["bep"]["skipped_outputs"])
                self.assertTrue(all(path.exists() for path in paths))

    def test_core_only_payload_uses_unique_fresh_bep_binding_without_sidecar(self) -> None:
        for mode in ("required", "optional"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "bazel-testlogs/pkg/core/test.outputs"
                _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
                bep = root / "bep.json"
                bep.write_text(complete_bep_json(json.dumps(_bep_test_result("//pkg:core", output=output)), invocation=str(bep)))
                report_path = root / "report.json"
                config = self._config(root, allow_cached_payload_uploads=False,
                    extra_arguments=(f"--freshness-mode={mode}", f"--bep-json={bep}", f"--report-json={report_path}"))
                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
                self.assertEqual(0, rc)
                self.assertEqual(1, json.loads(report_path.read_text())["payload_types"]["test"]["succeeded"])

    def test_invalid_bep_status_uses_controlled_json_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "bazel-testlogs/pkg/target/test.outputs"
            _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
            event = _bep_test_result("//pkg:target", output=output)
            event["testResult"]["status"] = {}
            bep = root / "bep.json"
            bep.write_text(complete_bep_json(json.dumps(event), invocation=str(bep)))
            report_path = root / "report.json"
            config = self._config(root, allow_cached_payload_uploads=False,
                extra_arguments=("--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))
            rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
            self.assertEqual(2, rc)
            self.assertEqual("fail", json.loads(report_path.read_text())["result"]["status"])
            self.assertIn("invalid BEP TestResult status", json.dumps(json.loads(report_path.read_text())))

    def test_disabled_freshness_keeps_worker_metadata_warning_policy(self) -> None:
        for metadata in ({}, {"unrelated": "value"}):
            with self.subTest(metadata=metadata), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "bazel-testlogs/pkg/test/test.outputs"
                payload = _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
                (output / "bazel_target_metadata.json").write_text(json.dumps(metadata))
                report_path = root / "report.json"
                config = self._config(root, extra_arguments=("--freshness-mode=disabled", f"--report-json={report_path}"))
                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
                self.assertEqual(0, rc)
                self.assertEqual(1, json.loads(report_path.read_text())["payload_types"]["test"]["succeeded"])
                self.assertTrue(payload.exists())

    def test_core_only_missing_shard_is_postflight_failure_after_usable_results(self) -> None:
        for missing_first in (False, True):
            with self.subTest(missing_first=missing_first), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                events = []
                for shard in (1, 2):
                    output = root / f"bazel-testlogs/pkg/core/shard_{shard}_of_2/test.outputs"
                    kind = "test_session_end" if (shard == 1) == missing_first else "test"
                    _write_payload(output, "tests", "events.json", {"events": [{"type": kind, "content": {}}]})
                    event = _bep_test_result("//pkg:core", output=output)
                    event["id"]["testResult"]["shard"] = shard
                    events.append(event)
                bep = root / "bep.json"
                bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
                report_path = root / "report.json"
                config = self._config(root, allow_cached_payload_uploads=False,
                    extra_arguments=("--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))
                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
                self.assertEqual(1, rc)
                self.assertEqual(2, json.loads(report_path.read_text())["payload_types"]["test"]["succeeded"])

    def test_cached_results_need_no_artifact_mapping_or_transport(self) -> None:
        for remote in (False, True):
            with self.subTest(remote=remote), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "bazel-testlogs").mkdir()
                event = _bep_test_result("//pkg:cached", cached_locally=not remote, cached_remotely=remote)
                bep = root / "bep.json"
                bep.write_text(complete_bep_json("\n".join(json.dumps(item) for item in (event, _bep_test_result("//pkg:ordinary", cached_locally=True))), invocation=str(bep)))
                report_path = root / "report.json"
                config = self._config(root, dry_run=False, expected_targets=("//pkg:cached",), allow_cached_payload_uploads=False,
                    extra_arguments=("--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))
                factory = mock.Mock(side_effect=AssertionError("cached run must not construct a transport"))
                with mock.patch("uploader_py.application.wait_for_quiescence", side_effect=AssertionError("cached run must not wait for files")):
                    rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                        endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO(), transport_factory=factory)
                self.assertEqual(0, rc)
                self.assertEqual(0, json.loads(report_path.read_text())["files"]["processed"])
                factory.assert_not_called()

    def test_ambiguous_carrier_or_skip_does_not_block_proven_sibling(self) -> None:
        for source, conflict in (("local", "carrier"), ("bep", "carrier"), ("local", "remote"), ("bep", "remote"), ("local", "skipped"), ("bep", "skipped")):
            with self.subTest(source=source, conflict=conflict), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                events = []
                for name in ("valid", "ambiguous"):
                    output = root / "bazel-testlogs/pkg" / name / "test.outputs"
                    _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
                    (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:" + name}))
                    events.append(_bep_test_result("//pkg:" + name, output=output))
                if conflict in ("carrier", "remote"):
                    events[1]["testResult"]["testActionOutput"] = [
                        {"name": "test.outputs", "pathPrefix": ["bazel-out", "config", "testlogs", "pkg", "ambiguous"], "uri": f"http://127.0.0.1:1/{carrier}/test.outputs" if conflict == "remote" else (root / carrier / "test.outputs").as_uri()}
                        for carrier in ("carrier-one", "carrier-two")]
                else:
                    events.append({"id": {"targetCompleted": {"label": "//pkg:ambiguous", "configuration": {"id": "config"}}},
                        "aborted": {"reason": "SKIPPED"}})
                bep = root / "bep.json"
                bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
                report_path = root / "report.json"
                config = self._config(root, expected_targets=("//pkg:valid", "//pkg:ambiguous"), allow_cached_payload_uploads=False,
                    extra_arguments=("--freshness-mode=required", f"--artifact-source={source}", f"--artifact-staging-dir={root}/staged", f"--bep-json={bep}", f"--report-json={report_path}"))
                rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
                self.assertEqual(2, rc)
                report = json.loads(report_path.read_text())
                self.assertEqual(1, report["payload_types"]["test"]["succeeded"])
                if source == "local":
                    self.assertEqual(1, report["bep"]["skipped_outputs"])

    def test_cached_sidecar_does_not_identify_a_current_unknown_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "bazel-testlogs/pkg/target/shard_1_of_2/test.outputs"
            _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {}}]})
            (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:target"}))
            records = [_bep_test_result("//pkg:target", output=output, cached_locally=True), _bep_test_result("//pkg:target", output=None)]
            records[1]["id"]["testResult"]["shard"] = 2
            bep = root / "bep.json"
            bep.write_text(complete_bep_json("\n".join(json.dumps(record) for record in records), invocation=str(bep)))
            report_path = root / "report.json"
            config = self._config(root, allow_cached_payload_uploads=False,
                extra_arguments=("--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))
            rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
            self.assertEqual(0, rc)
            self.assertEqual(0, json.loads(report_path.read_text())["files"]["processed"])

    def test_retry_layout_processes_payloads_from_both_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            base = root / "bazel-testlogs/pkg/target"
            outputs = (base / "test_attempts/attempt_1.outputs/test.outputs", base / "test.outputs")
            events = []
            for attempt, output in enumerate(outputs, start=1):
                _write_payload(output, "tests", "events.json", {"events": [{"type": "test", "content": {"meta": {"attempt": str(attempt)}}}]})
                (output / "bazel_target_metadata.json").write_text(json.dumps({"bazel.target": "//pkg:target"}))
                events.append(_bep_test_result("//pkg:target", attempt=attempt, status="FAILED" if attempt == 1 else "PASSED", output=output))
            bep = root / "bep.ndjson"
            bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events), invocation=str(bep)))
            report_path = root / "report.json"
            config = self._config(root, expected_targets=("//pkg:target",), allow_cached_payload_uploads=False,
                extra_arguments=("--freshness-source=bep", "--freshness-mode=required", f"--bep-json={bep}", f"--report-json={report_path}"))
            rc = run_uploader(config, resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config), logger=configure_logging(debug=False, stream=StringIO()), stream=StringIO())
            self.assertEqual(0, rc)
            report = json.loads(report_path.read_text())
            self.assertEqual(2, report["files"]["processed"])

    def test_expected_target_accepts_payload_from_one_of_multiple_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            testlogs = root / "bazel-testlogs"
            attempts = (
                testlogs
                / "pkg"
                / "target"
                / "test_attempts"
                / "attempt_1.outputs"
                / "test.outputs",
                testlogs / "pkg" / "target" / "test.outputs",
            )
            attempts[0].mkdir(parents=True)
            _write_payload(
                attempts[1],
                "tests",
                "events.json",
                {"events": [{"type": "test", "content": {}}]},
            )
            (attempts[1] / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.target": "//pkg:target"}),
                encoding="utf-8",
            )
            bep = root / "bep.ndjson"
            bep.write_text(
                complete_bep_json("\n".join(
                    json.dumps(
                        _bep_test_result(
                            "//pkg:target",
                            attempt=attempt,
                            status="FAILED",
                            output=output,
                        )
                    )
                    for attempt, output in enumerate(attempts, start=1)
                )
                + "\n", invocation=str(bep)),
                encoding="utf-8",
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                fail_on_error=True,
                expected_targets=("//pkg:target",),
                allow_cached_payload_uploads=False,
                extra_arguments=(
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    f"--bep-json={bep}",
                    f"--report-json={report_path}",
                ),
            )

            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=StringIO()),
                stream=StringIO(),
            )

            self.assertEqual(0, exit_code)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual("upload_skipped_dry_run", report["result"]["reason_code"])
            self.assertEqual(2, report["bep"]["eligible_outputs"])
            self.assertEqual(1, report["files"]["processed"])

    def test_missing_expected_output_fails_after_valid_payload_is_processed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "bazel-testlogs" / "pkg" / "valid" / "test.outputs"
            _write_payload(
                output,
                "tests",
                "events.json",
                {"events": [{"content": {}}]},
            )
            (output / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.target": "//pkg:valid"}),
                encoding="utf-8",
            )
            bep = root / "bep.ndjson"
            events = (
                _bep_test_result("//pkg:valid", output=output),
                _bep_test_result("//pkg:missing", status="TIMEOUT"),
            )
            bep.write_text(
                complete_bep_json("\n".join(json.dumps(event) for event in events) + "\n", invocation=str(bep)),
                encoding="utf-8",
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                fail_on_error=True,
                expected_targets=("//pkg:valid", "//pkg:missing"),
                allow_cached_payload_uploads=False,
                extra_arguments=(
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    f"--bep-json={bep}",
                    f"--report-json={report_path}",
                ),
            )
            log_stream = StringIO()

            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=log_stream),
                stream=StringIO(),
            )

            self.assertEqual(1, exit_code, log_stream.getvalue())
            self.assertIn(
                "the fresh TestResult did not contain a mappable test.outputs reference",
                log_stream.getvalue(),
            )
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(
                "fresh_output_without_payloads",
                report["result"]["reason_code"],
            )
            self.assertEqual(1, report["bep"]["eligible_outputs"])
            self.assertEqual(1, report["bep"]["missing_output_labels"])
            self.assertEqual(1, report["files"]["processed"])
            self.assertEqual(1, report["files"]["succeeded"])
            self.assertEqual(1, report["requests"]["planned"])
            self.assertEqual(0, report["requests"]["attempted"])

    def test_fail_on_error_all_cached_bep_without_testlogs_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            bep = _runfile("tools/tests/python/fixtures/bep_cached_local.ndjson")
            report_path = root / "report.json"
            config = self._config(
                root,
                dry_run=False,
                fail_on_error=True,
                expected_targets=("//pkg:target",),
                allow_cached_payload_uploads=False,
                extra_arguments=(
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    f"--bep-json={bep}",
                    f"--report-json={report_path}",
                ),
            )
            transport_factory = mock.Mock(
                side_effect=AssertionError("transport must not be created")
            )
            log_stream = StringIO()

            with mock.patch(
                "uploader_py.application.resolve_local_testlogs_root",
                return_value=None,
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=log_stream),
                    stream=StringIO(),
                    transport_factory=transport_factory,
                )

            self.assertEqual(0, exit_code, log_stream.getvalue())
            transport_factory.assert_not_called()
            self.assertIn(
                "freshness filtering enabled: source=bep",
                log_stream.getvalue(),
            )
            self.assertIn(
                "freshness summary: skipped_cached_or_non_current_outputs=1",
                log_stream.getvalue(),
            )
            self.assertNotIn("skipping cached or non-current test output:", log_stream.getvalue())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual("ok", report["result"]["reason_code"])
            self.assertEqual(1, report["bep"]["cached_outputs"])
            self.assertEqual(0, report["files"]["discovered"])
            self.assertEqual(0, report["requests"]["attempted"])

    def test_platform_skipped_target_without_testlogs_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            bep = root / "skipped.ndjson"
            skipped_event = {
                "id": {
                    "targetCompleted": {
                        "label": "//pkg:target",
                        "configuration": {"id": "config"},
                    }
                },
                "aborted": {
                    "reason": "SKIPPED",
                    "description": "Target //pkg:target build was skipped.",
                },
            }
            bep.write_text(
                complete_bep_json(json.dumps(skipped_event) + "\n", invocation=str(bep)),
                encoding="utf-8",
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                dry_run=False,
                fail_on_error=True,
                expected_targets=("//pkg:target",),
                allow_cached_payload_uploads=False,
                extra_arguments=(
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    f"--bep-json={bep}",
                    f"--report-json={report_path}",
                ),
            )
            transport_factory = mock.Mock(
                side_effect=AssertionError("transport must not be created")
            )

            with mock.patch(
                "uploader_py.application.resolve_local_testlogs_root",
                return_value=None,
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(),
                    transport_factory=transport_factory,
                )

            self.assertEqual(0, exit_code)
            transport_factory.assert_not_called()
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual("ok", report["result"]["reason_code"])
            self.assertEqual(1, report["bep"]["skipped_targets"])
            self.assertEqual(0, report["files"]["discovered"])
            self.assertEqual(0, report["requests"]["attempted"])

            bep.write_text(
                complete_bep_json("\n".join(
                    json.dumps(event)
                    for event in (
                        skipped_event,
                        _bep_test_result(
                            "//pkg:target",
                            cached_locally=True,
                        ),
                    )
                )
                + "\n", invocation=str(bep)),
                encoding="utf-8",
            )
            conflict_log = StringIO()
            with redirect_stderr(conflict_log), mock.patch(
                "uploader_py.application.resolve_local_testlogs_root", return_value=None
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=conflict_log),
                    stream=StringIO(),
                    transport_factory=transport_factory,
                )

            self.assertEqual(2, exit_code, conflict_log.getvalue())
            transport_factory.assert_not_called()
            self.assertIn(
                "both platform-skipped and executed",
                conflict_log.getvalue(),
            )

    def test_all_cached_bep_skips_wait_and_stale_test_markers(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            stale_marker = root / "bazel-testlogs" / "pkg" / "old" / "test.log"
            stale_marker.parent.mkdir(parents=True)
            stale_marker.write_text("stale prior invocation", encoding="utf-8")
            bep = _runfile("tools/tests/python/fixtures/bep_cached_local.ndjson")
            report_path = root / "report.json"
            config = self._config(
                root,
                dry_run=False,
                fail_on_error=True,
                expected_targets=("//pkg:target",),
                allow_cached_payload_uploads=False,
                extra_arguments=(
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    f"--bep-json={bep}",
                    f"--report-json={report_path}",
                ),
            )

            with mock.patch(
                "uploader_py.application.wait_for_quiescence",
                side_effect=AssertionError("cached-only plan must not wait"),
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(),
                    transport_factory=mock.Mock(
                        side_effect=AssertionError("transport must not be created")
                    ),
                )

            self.assertEqual(0, exit_code)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual("ok", report["result"]["reason_code"])
            self.assertEqual(1, report["bep"]["cached_outputs"])
            self.assertEqual(0, report["files"]["discovered"])
            self.assertEqual(0, report["requests"]["attempted"])

    def test_partial_cached_coverage_does_not_short_circuit_remote_output(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            bep = _runfile(
                "tools/tests/python/fixtures/bep_snake_case_remote_cached.ndjson"
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                dry_run=False,
                fail_on_error=True,
                expected_targets=("//pkg:target", "//pkg:remote_only"),
                allow_cached_payload_uploads=False,
                extra_arguments=(
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                    f"--bep-json={bep}",
                    f"--report-json={report_path}",
                ),
            )

            with mock.patch(
                "uploader_py.application.resolve_local_testlogs_root",
                return_value=None,
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(),
                )

            self.assertEqual(2, exit_code)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(
                "bep_output_remote_only_without_downloader",
                report["result"]["reason_code"],
            )
            self.assertEqual(1, report["bep"]["cached_outputs"])
            self.assertEqual(1, report["bep"]["remote_only_outputs"])
            self.assertEqual(0, report["requests"]["attempted"])

    def test_remote_only_expected_output_fails_with_existing_empty_testlogs(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            (root / "bazel-testlogs").mkdir()
            bep = _runfile(
                "tools/tests/python/fixtures/bep_snake_case_remote_cached.ndjson"
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                dry_run=False,
                fail_on_error=True,
                expected_targets=("//pkg:target", "//pkg:remote_only"),
                allow_cached_payload_uploads=False,
                extra_arguments=(
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                    f"--bep-json={bep}",
                    f"--report-json={report_path}",
                ),
            )

            exit_code = run_uploader(
                config,
                resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                endpoints=build_endpoints(config),
                logger=configure_logging(debug=False, stream=StringIO()),
                stream=StringIO(),
                transport_factory=mock.Mock(
                    side_effect=AssertionError("transport must not be created")
                ),
            )

            self.assertEqual(2, exit_code)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(
                "bep_output_remote_only_without_downloader",
                report["result"]["reason_code"],
            )
            self.assertEqual(1, report["bep"]["remote_only_outputs"])
            self.assertEqual(0, report["requests"]["attempted"])

    def test_runtime_selection_is_validated_before_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            config = self._config(root, runtime_selection=True)

            with mock.patch(
                "uploader_py.application.resolve_local_testlogs_root",
                side_effect=AssertionError("discovery must not start"),
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(),
                )

            self.assertEqual(2, exit_code)

    def test_interrupted_worker_report_is_printed_and_written(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "bazel-testlogs" / "pkg" / "target" / "test.outputs"
            source = _write_payload(
                output,
                "tests",
                "events.json",
                {"events": [{"content": {}}]},
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                extra_arguments=(f"--report-json={report_path}",),
            )
            stream = StringIO()

            def interrupted_report(discovery, *, settings, **_kwargs):
                report = AggregateReport.create(
                    dry_run=settings.dry_run,
                    exit_code=130,
                    configured_workers=settings.workers,
                    worker_threads=1,
                    peak_active_workers=1,
                    elapsed_seconds=0.1,
                    discovered_by_type=discovery.counts(),
                    results=(),
                    cancelled=len(discovery.tasks),
                    initialization_warning_codes=("invocation_interrupted",),
                )
                return report

            with mock.patch(
                "uploader_py.application.run_discovered_tasks",
                side_effect=interrupted_report,
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=stream,
                )

            self.assertEqual(130, exit_code)
            self.assertTrue(source.exists())
            self.assertIn("exit_code=130", stream.getvalue())
            self.assertIn("cancelled=1", stream.getvalue())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual("interrupted", report["result"]["reason_code"])
            self.assertEqual(1, report["files"]["cancelled"])

    def test_staging_cleanup_failure_preserves_completed_worker_statistics(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "bazel-testlogs" / "pkg" / "target" / "test.outputs"
            _write_payload(
                output,
                "tests",
                "events.json",
                {"events": [{"content": {}}]},
            )
            report_path = root / "report.json"
            config = self._config(
                root,
                extra_arguments=(f"--report-json={report_path}",),
            )
            from uploader_py import application

            real_prepare = application.prepare_freshness

            def preparation_with_failed_cleanup(*args, **kwargs):
                prepared = real_prepare(*args, **kwargs)
                return mock.Mock(
                    plan=prepared.plan,
                    scan_roots=prepared.scan_roots,
                    staged_roots=prepared.staged_roots,
                    output_roots=prepared.output_roots,
                    execution_strategies=prepared.execution_strategies,
                    local_root=prepared.local_root,
                    cleanup=mock.Mock(
                        side_effect=FreshnessError("simulated staging cleanup failure")
                    ),
                )

            with mock.patch(
                "uploader_py.application.prepare_freshness",
                side_effect=preparation_with_failed_cleanup,
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(),
                )

            self.assertEqual(2, exit_code)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(1, report["files"]["processed"])
            self.assertEqual(1, report["files"]["succeeded"])
            self.assertEqual(1, report["requests"]["planned"])
            self.assertEqual("staging_cleanup_failed", report["result"]["reason_code"])
            self.assertEqual(1, report["warnings"]["staging_cleanup_failed"])

    def test_workspace_lock_is_held_until_final_report_is_emitted(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            (root / "bazel-testlogs").mkdir()
            config = self._config(root)
            events: list[str] = []
            locks = []

            class RecordingLock:
                def __init__(self, workspace: str) -> None:
                    self.workspace = workspace
                    self.acquired = False
                    locks.append(self)

                def acquire(self):
                    self.acquired = True
                    events.append("acquire")
                    return self

                def release(self) -> None:
                    events.append("release")
                    self.acquired = False

            def record_report(*_args, **_kwargs) -> None:
                self.assertTrue(locks[0].acquired)
                events.append("report")

            with mock.patch(
                "uploader_py.application.WorkspaceLock",
                RecordingLock,
            ), mock.patch(
                "uploader_py.application.emit_report",
                side_effect=record_report,
            ):
                exit_code = run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(),
                )

            self.assertEqual(0, exit_code)
            self.assertEqual(config.lock_workspace, locks[0].workspace)
            self.assertEqual(["acquire", "report", "release"], events)

            events.clear()

            def fail_report(*_args, **_kwargs) -> None:
                self.assertTrue(locks[-1].acquired)
                events.append("report")
                raise RuntimeError("report stream failed")

            with mock.patch(
                "uploader_py.application.WorkspaceLock",
                RecordingLock,
            ), mock.patch(
                "uploader_py.application.emit_report",
                side_effect=fail_report,
            ), self.assertRaisesRegex(RuntimeError, "report stream failed"):
                run_uploader(
                    config,
                    resolver=RunfilesResolver.from_environment(cwd=root, environ={}),
                    endpoints=build_endpoints(config),
                    logger=configure_logging(debug=False, stream=StringIO()),
                    stream=StringIO(),
                )

            self.assertFalse(locks[-1].acquired)
            self.assertEqual(["acquire", "report", "release"], events)


if __name__ == "__main__":
    unittest.main()
