#!/usr/bin/env python3
# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Verify deterministic testlogs discovery and task creation.

Stable snapshots prevent duplicate ownership and nondeterministic reports.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from uploader_test_support import add_uploader_runtime_to_path

add_uploader_runtime_to_path()

from uploader_py.discovery import (  # noqa: E402
    DiscoveryError,
    NativeDiscoveryUnavailable,
    ScanRoot,
    bind_output_roots,
    discover_file_tasks,
    discover_file_tasks_with_ddtest,
    payload_latest_mtime,
    read_task_metadata,
    resolve_local_testlogs_root,
    tests_executed,
    wait_for_quiescence,
    with_execution_strategies,
)
from uploader_py.models import PayloadType  # noqa: E402


def _payload(output: Path, kind: str, name: str, body: bytes = b"{}") -> Path:
    destination = output / "payloads" / kind / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(body)
    return destination


class DiscoveryTests(unittest.TestCase):
    def test_builds_one_stable_task_per_direct_payload_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "bazel-testlogs"
            output = root / "pkg" / "target" / "test.outputs"
            _payload(output, "tests", "b.json")
            _payload(output, "tests", "a.msgpack")
            _payload(output, "coverage", "coverage.json")
            _payload(output, "telemetry", "telemetry.json")
            nested = output / "payloads" / "tests" / "nested" / "ignored.json"
            nested.parent.mkdir()
            nested.write_text("{}", encoding="utf-8")
            (output / "payloads" / "tests" / "ignored.txt").write_text(
                "ignored", encoding="utf-8"
            )

            discovery = discover_file_tasks((ScanRoot(root),))

            self.assertEqual(1, len(discovery.outputs))
            self.assertEqual(
                ["file-000001", "file-000002", "file-000003", "file-000004"],
                [task.task_id for task in discovery.tasks],
            )
            self.assertEqual(
                [
                    PayloadType.TEST,
                    PayloadType.TEST,
                    PayloadType.COVERAGE,
                    PayloadType.TELEMETRY,
                ],
                [task.payload_type for task in discovery.tasks],
            )
            self.assertEqual(
                "pkg/target/test.outputs/payloads/tests/a.msgpack",
                discovery.tasks[0].display_path,
            )
            self.assertEqual(
                {PayloadType.TEST: 2, PayloadType.COVERAGE: 1, PayloadType.TELEMETRY: 1},
                discovery.counts(),
            )

    def test_staged_selected_output_suppresses_same_key_from_local_root(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            base = Path(raw_root)
            local = base / "local"
            staged = base / "staged"
            key = "pkg/target/test.outputs"
            local_source = _payload(local / key, "tests", "events.json", b"local")
            staged_source = _payload(staged / key, "tests", "events.json", b"staged")

            discovery = discover_file_tasks(
                (ScanRoot(local), ScanRoot(staged, staged=True)),
                staged_output_keys=(key,),
            )

            self.assertEqual(1, len(discovery.tasks))
            self.assertEqual(staged_source.resolve(), discovery.tasks[0].source_path.resolve())
            self.assertNotEqual(local_source.resolve(), discovery.tasks[0].source_path.resolve())

    def test_payload_symlink_is_never_scheduled(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "pkg" / "target" / "test.outputs"
            outside = root / "outside.json"
            outside.write_text('{"events":[]}', encoding="utf-8")
            link = output / "payloads" / "tests" / "linked.json"
            link.parent.mkdir(parents=True)
            try:
                link.symlink_to(outside)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")

            discovery = discover_file_tasks((ScanRoot(root),))

            self.assertEqual((), discovery.tasks)
            self.assertIn("payload_symlink_skipped", discovery.warning_codes)

    def test_payload_directory_symlink_is_never_scheduled(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "pkg" / "target" / "test.outputs"
            outside = root / "outside" / "tests"
            outside.mkdir(parents=True)
            (outside / "events.json").write_text("{}", encoding="utf-8")
            link = output / "payloads" / "tests"
            link.parent.mkdir(parents=True)
            try:
                link.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlink creation unavailable: {exc}")

            discovery = discover_file_tasks((ScanRoot(root),))

            self.assertEqual((), discovery.tasks)
            self.assertIn("payload_symlink_skipped", discovery.warning_codes)

    def test_a_failing_ddtest_discovery_raises_for_the_python_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            _payload(root / "pkg" / "test.outputs", "tests", "events.json")
            with self.assertRaises(NativeDiscoveryUnavailable):
                discover_file_tasks_with_ddtest(root / "missing-ddtest", (ScanRoot(root),))

    def test_unreadable_payload_directory_does_not_hide_valid_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            unreadable = root / "a" / "test.outputs" / "payloads" / "tests"
            unreadable.mkdir(parents=True)
            unreadable = unreadable.resolve()
            valid_source = _payload(
                root / "b" / "test.outputs",
                "tests",
                "events.json",
            )
            original_scandir = os.scandir

            def scandir(path):
                if Path(path).resolve() == unreadable:
                    raise PermissionError("unreadable during discovery")
                return original_scandir(path)

            with mock.patch.object(os, "scandir", scandir):
                discovery = discover_file_tasks((ScanRoot(root),))

            self.assertEqual(
                (valid_source.resolve(),),
                tuple(task.source_path.resolve() for task in discovery.tasks),
            )
            self.assertIn("payload_directory_unreadable", discovery.warning_codes)

    def test_intermediate_payload_symlink_cannot_escape_test_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "pkg" / "target" / "test.outputs"
            outside = root / "outside" / "payloads"
            (outside / "tests").mkdir(parents=True)
            (outside / "tests" / "events.json").write_text("{}", encoding="utf-8")
            output.mkdir(parents=True)
            try:
                (output / "payloads").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlink creation unavailable: {exc}")

            discovery = discover_file_tasks((ScanRoot(root),))

            self.assertEqual((), discovery.tasks)
            self.assertIn("payload_symlink_skipped", discovery.warning_codes)

    def test_a_junction_like_payload_directory_cannot_escape_test_outputs(self) -> None:
        # A Windows junction is not a symlink to Path.is_symlink(); model one
        # with a directory link that is_symlink() does not report.
        with tempfile.TemporaryDirectory() as raw_root:
            # Discovery resolves its root; match the paths that it checks.
            root = Path(raw_root).resolve()
            output = root / "pkg" / "target" / "test.outputs"
            outside = root / "outside"
            outside.mkdir()
            (outside / "events.json").write_text("{}", encoding="utf-8")
            (output / "payloads").mkdir(parents=True)
            junction = output / "payloads" / "tests"
            try:
                junction.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlink creation unavailable: {exc}")
            original_is_symlink = Path.is_symlink

            def is_symlink(path: Path) -> bool:
                return False if path == junction else original_is_symlink(path)

            with mock.patch.object(Path, "is_symlink", is_symlink):
                discovery = discover_file_tasks((ScanRoot(root),))

            self.assertEqual((), discovery.tasks)
            self.assertIn("payload_symlink_skipped", discovery.warning_codes)

    def test_selected_output_never_falls_back_to_stale_local_when_staging_failed(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            key = "pkg/target/test.outputs"
            _payload(root / key, "tests", "events.json", b"stale")

            discovery = discover_file_tasks(
                (ScanRoot(root),),
                staged_output_keys=(key,),
            )

            self.assertEqual((), discovery.tasks)
            self.assertIn(
                "selected_staged_output_missing",
                discovery.warning_codes,
            )

    def test_max_depth_matches_find_style_root_relative_depth(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "one" / "two" / "test.outputs"
            _payload(output, "tests", "events.json")

            shallow = discover_file_tasks((ScanRoot(root),), max_depth=2)
            sufficient = discover_file_tasks((ScanRoot(root),), max_depth=3)

            self.assertEqual((), shallow.tasks)
            self.assertIn("max_depth_may_be_too_shallow", shallow.warning_codes)
            self.assertEqual(1, len(sufficient.tasks))

    def test_explicit_testlogs_precedence_and_invalid_override(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            explicit = root / "explicit"
            workspace = root / "workspace"
            cwd = root / "cwd"
            explicit.mkdir()
            (workspace / "bazel-testlogs").mkdir(parents=True)
            (cwd / "bazel-testlogs").mkdir(parents=True)

            self.assertEqual(
                explicit.resolve(),
                resolve_local_testlogs_root(
                    explicit=explicit,
                    workspace=workspace,
                    cwd=cwd,
                ),
            )
            with self.assertRaisesRegex(DiscoveryError, "TESTLOGS_DIR"):
                resolve_local_testlogs_root(
                    explicit=root / "missing",
                    workspace=workspace,
                    cwd=cwd,
                )

    def test_mtime_and_test_execution_markers_are_read_only_observations(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "pkg" / "test.outputs"
            source = _payload(output, "tests", "events.json")
            os.utime(source, (123, 123))
            (output.parent / "test.log").write_text("ran", encoding="utf-8")
            discovery = discover_file_tasks((ScanRoot(root),))

            self.assertEqual(123, payload_latest_mtime(discovery))
            self.assertTrue(tests_executed((ScanRoot(root),)))

    def test_quiescence_refreshes_discovery_and_respects_wait_budget(self) -> None:
        empty = discover_file_tasks(())
        calls = 0
        now = 100.0

        def clock() -> float:
            return now

        def sleep(delay: float) -> None:
            nonlocal now
            now += delay

        def discover():
            nonlocal calls
            calls += 1
            return empty

        result = wait_for_quiescence(
            discover,
            quiescent_seconds=10,
            max_wait_seconds=5,
            poll_seconds=2,
            clock=clock,
            sleeper=sleep,
        )

        self.assertEqual("max_wait", result.reason)
        self.assertEqual(5, result.elapsed_seconds)
        self.assertGreaterEqual(calls, 3)

    def test_quiescence_can_proceed_immediately_for_old_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            output = root / "pkg" / "test.outputs"
            source = _payload(output, "tests", "events.json")
            os.utime(source, (10, 10))

            result = wait_for_quiescence(
                lambda: discover_file_tasks((ScanRoot(root),)),
                quiescent_seconds=5,
                max_wait_seconds=30,
                clock=lambda: 100,
                sleeper=lambda _delay: self.fail("old payload should be quiescent"),
            )

            self.assertEqual("quiescent", result.reason)
            self.assertEqual(1, len(result.discovery.tasks))

    def test_bound_output_keys_come_only_from_their_bep_root(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            base = Path(raw_root).resolve()
            top = base / "bazel-testlogs"
            transitioned = base / "bazel-out" / "k8-fastbuild-ST-1234" / "testlogs"
            # A stale copy of the race test in the top-level testlogs sorts first.
            _payload(top / "pkg" / "race" / "test.outputs", "tests", "stale.json")
            _payload(top / "pkg" / "plain" / "test.outputs", "tests", "plain.json")
            _payload(transitioned / "pkg" / "race" / "test.outputs", "tests", "fresh.json")
            _payload(transitioned / "pkg" / "other" / "test.outputs", "tests", "other.json")

            # An unbound output of the top-level root stays; the transitioned
            # root contributes only what the BEP binds to it.
            _payload(top / "pkg" / "local" / "test.outputs", "tests", "local.json")
            merged = bind_output_roots(
                [discover_file_tasks((ScanRoot(root),)) for root in (top, transitioned)],
                {"pkg/race/test.outputs": transitioned, "pkg/plain/test.outputs": top},
                local_root=top,
            )

            self.assertEqual(
                ["pkg/local/test.outputs/payloads/tests/local.json",
                 "pkg/plain/test.outputs/payloads/tests/plain.json",
                 "pkg/race/test.outputs/payloads/tests/fresh.json"],
                [task.display_path for task in merged.tasks],
            )
            self.assertEqual(["file-000001", "file-000002", "file-000003"], [task.task_id for task in merged.tasks])
            self.assertEqual(transitioned / "pkg" / "race" / "test.outputs", merged.tasks[2].test_outputs_dir)
            self.assertEqual(3, merged.counts()[PayloadType.TEST])

    def test_an_unbound_key_never_comes_from_a_root_added_for_other_tests(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            base = Path(raw_root).resolve()
            top = base / "bazel-testlogs"
            transitioned = base / "bazel-out" / "k8-fastbuild-ST-1234" / "testlogs"
            staged = base / "staged"
            top.mkdir()
            _payload(transitioned / "pkg" / "race" / "test.outputs", "tests", "fresh.json")
            # An earlier run's output, which the BEP does not report, and an
            # output whose BEP root is missing: neither has a copy under top.
            _payload(transitioned / "pkg" / "old" / "test.outputs", "tests", "old.json")
            _payload(transitioned / "pkg" / "missing_root" / "test.outputs", "tests", "stale.json")
            _payload(staged / "pkg" / "staged" / "test.outputs", "tests", "staged.json")

            merged = bind_output_roots(
                [discover_file_tasks((ScanRoot(top),)), discover_file_tasks((ScanRoot(transitioned),)),
                 discover_file_tasks((ScanRoot(staged, staged=True),))],
                {"pkg/race/test.outputs": transitioned},
                local_root=top,
            )

            self.assertEqual(
                ["pkg/race/test.outputs/payloads/tests/fresh.json",
                 "pkg/staged/test.outputs/payloads/tests/staged.json"],
                [task.display_path for task in merged.tasks],
            )

    def test_bound_discovery_reports_a_missing_staged_output_once(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            base = Path(raw_root).resolve()
            top, other = base / "bazel-testlogs", base / "other" / "testlogs"
            _payload(top / "pkg" / "a" / "test.outputs", "tests", "a.json")
            _payload(other / "pkg" / "b" / "test.outputs", "tests", "b.json")

            merged = bind_output_roots(
                [discover_file_tasks((ScanRoot(root),)) for root in (top, other)],
                {"pkg/b/test.outputs": other},
                local_root=top,
                staged_output_keys=("pkg/a/test.outputs",),
            )

            self.assertEqual(["pkg/b/test.outputs/payloads/tests/b.json"], [task.display_path for task in merged.tasks])
            self.assertEqual(("selected_staged_output_missing",), merged.warning_codes)

    def test_execution_strategy_reaches_each_tasks_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "bazel-testlogs"
            with_sidecar = root / "pkg" / "remote" / "test.outputs"
            without_sidecar = root / "pkg" / "local" / "test.outputs"
            invalid_sidecar = root / "pkg" / "invalid" / "test.outputs"
            unknown = root / "pkg" / "unknown" / "test.outputs"
            for output in (with_sidecar, without_sidecar, invalid_sidecar, unknown):
                _payload(output, "tests", "events.json")
            (with_sidecar / "bazel_target_metadata.json").write_text('{"bazel.target": "//pkg:remote"}', encoding="utf-8")
            (invalid_sidecar / "bazel_target_metadata.json").write_text("[]", encoding="utf-8")

            discovery = with_execution_strategies(discover_file_tasks((ScanRoot(root),)), {
                "pkg/remote/test.outputs": "remote",
                "pkg/local/test.outputs": "linux-sandbox",
                "pkg/invalid/test.outputs": "remote",
            })
            by_target = {task.output_key.split("/")[1]: task for task in discovery.tasks}

            self.assertEqual("remote", by_target["remote"].execution_strategy)
            self.assertIsNone(by_target["unknown"].execution_strategy)
            self.assertEqual(({"bazel.target": "//pkg:remote", "bazel.execution.strategy": "remote"}, None),
                             read_task_metadata(by_target["remote"]))
            self.assertEqual(({"bazel.execution.strategy": "linux-sandbox"}, None), read_task_metadata(by_target["local"]))
            self.assertEqual((None, "bazel_metadata_invalid"), read_task_metadata(by_target["invalid"]))
            self.assertEqual((None, None), read_task_metadata(by_target["unknown"]))


if __name__ == "__main__":
    unittest.main()
