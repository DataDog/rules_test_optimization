#!/usr/bin/env python3
# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Exercise repository-owned Python tools through one Bazel test target.

The shared suite gives small developer scripts consistent runfiles and CI coverage.
"""

from __future__ import annotations

import ast
import contextlib
import functools
import gzip
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Iterator, Optional
import unittest
import zipfile
from unittest import mock


def _runfile(rel_path: str) -> Path:
    """Internal helper for runfile behavior."""
    test_srcdir = os.environ.get("TEST_SRCDIR", "")
    test_workspace = os.environ.get("TEST_WORKSPACE", "")
    workspace_dir = os.environ.get("BUILD_WORKSPACE_DIRECTORY", "")
    candidates = []
    if test_srcdir and test_workspace:
        candidates.append(Path(test_srcdir) / test_workspace / rel_path)
    if test_srcdir:
        candidates.append(Path(test_srcdir) / rel_path)
    if workspace_dir:
        candidates.append(Path(workspace_dir) / rel_path)

    # Non-Bazel fallback: allow direct execution from a checked-out repository.
    # This keeps the tests usable by lightweight CI coverage probes.
    here = Path(__file__).resolve().parent
    for candidate in [here] + list(here.parents):
        if (candidate / "MODULE.bazel").exists() or (candidate / ".git").exists():
            candidates.append(candidate / rel_path)
            break

    for cand in candidates:
        if cand.exists():
            return cand

    # Manifest-mode fallback (common on Windows).
    manifest_path = os.environ.get("RUNFILES_MANIFEST_FILE", "")
    if manifest_path:
        manifest = Path(manifest_path)
        if manifest.exists():
            keys = [rel_path]
            if test_workspace:
                keys.insert(0, f"{test_workspace}/{rel_path}")
            with manifest.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    key, sep, value = line.partition(" ")
                    if not sep:
                        continue
                    if key in keys and value:
                        return Path(value)

    raise FileNotFoundError(f"runfile not found: {rel_path} (checked: {candidates})")


def _cleanup_tempdir_with_windows_retry(path: Path) -> None:
    """Remove a temp directory, tolerating short-lived Windows subprocess handles."""
    for attempt in range(6):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if os.name != "nt" or attempt == 5:
                raise
            time.sleep(0.25 * (attempt + 1))


def _load_module(name: str, rel_path: str) -> types.ModuleType:
    """Internal helper for load module behavior."""
    path = _runfile(rel_path)
    if rel_path.startswith("tools/core/"):
        # Coverage loads this file with runpy, without the test directory on
        # sys.path. Resolve the runtime through runfiles, not a sibling import.
        runtime_root = str(_runfile("tools/core/topt_runtime/__init__.py").parent.parent)
        if runtime_root not in sys.path:
            sys.path.insert(0, runtime_root)
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _require_functional_bash(testcase: unittest.TestCase) -> str:
    """Return a usable Bash executable or skip the caller's test."""
    system_bash = Path("/bin/bash")
    bash = str(system_bash) if system_bash.is_file() else shutil.which("bash")
    if bash is None:
        testcase.skipTest("bash is required for Bash runtime execution")
    result = subprocess.run(
        [bash, "-lc", "true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        testcase.skipTest(f"bash is not functional in this environment: {result.stderr.strip()}")
    return bash


def _require_command(testcase: unittest.TestCase, command: str, reason: str) -> str:
    """Return an executable command path or skip the caller's test."""
    path = shutil.which(command)
    if path is None:
        testcase.skipTest(reason)
    return path


_BEP_ARTIFACT_STAGE_HELPER_RLOC = "tools/core/bep_artifact_stage_helper.py"
_DOCTOR_RUNTIME_RLOC = "tools/core/test_optimization_doctor.py"
_NON_SIBLING_DOCTOR_RUNTIME_RLOC = "tools/tests/python/fixtures/runtime_doctor/test_optimization_doctor.py"


def complete_bep_json(text: str, *, invocation: str = "unit-fixture") -> str:
    # Lazy loading preserves this suite's isolated runpy entrypoint.
    helper = _load_module("bep_fixture_support", "tools/tests/python/uploader_test_support.py")
    return helper.complete_bep_json(text, invocation=invocation)


class QuietSimpleHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP handler that keeps unit test stderr deterministic."""

    def log_message(self, format: str, *args: object) -> None:
        return


class QuietBaseHTTPRequestHandler(http.server.BaseHTTPRequestHandler):
    """Base HTTP handler that keeps unit test stderr deterministic."""

    def log_message(self, format: str, *args: object) -> None:
        return


@contextlib.contextmanager
def _serve_directory(root: Path) -> Iterator[str]:
    """Serve a directory over local HTTP for BEP artifact staging tests."""
    handler = functools.partial(QuietSimpleHTTPRequestHandler, directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextlib.contextmanager
def _serve_handler(handler: type[http.server.BaseHTTPRequestHandler]) -> Iterator[str]:
    """Serve a custom local HTTP handler for BEP artifact staging tests."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextlib.contextmanager
def _serve_test_uploads(responder):
    """Record decoded citestcycle requests and return responder-selected statuses."""
    records: list[dict[str, object]] = []

    class Handler(QuietBaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            length = int(self.headers.get("Content-Length", "0"))
            wire_body = self.rfile.read(length)
            encoding = self.headers.get("Content-Encoding", "").lower()
            decoded_body = gzip.decompress(wire_body) if "gzip" in encoding else wire_body
            payload = json.loads(decoded_body.decode("utf-8"))
            status, response = responder(payload, records)
            response_body = json.dumps(response, separators=(",", ":")).encode("utf-8")
            records.append({
                "decoded_bytes": len(decoded_body),
                "encoding": encoding,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "payload": payload,
                "status": status,
                "wire_bytes": len(wire_body),
            })
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

    with _serve_handler(Handler) as base_url:
        yield base_url, records


def _render_uploader_runtime_template(
    rel_path: str,
    *,
    bep_artifact_stage_helper_rloc: str = _BEP_ARTIFACT_STAGE_HELPER_RLOC,
    doctor_runtime_rloc: str = _DOCTOR_RUNTIME_RLOC,
    expected_targets_path: str = "",
    expected_targets_file_path: str = "",
    fail_on_error: bool = False,
    runtime_selection: bool = False,
    curl_retry_flags: str = "--retry 3 --retry-delay 2 --retry-connrefused",
) -> str:
    """Render uploader runtime template placeholders for direct unit tests."""
    text = _runfile(rel_path).read_text(encoding="utf-8")
    substitutions = {
        "bep_artifact_stage_helper_rloc": bep_artifact_stage_helper_rloc,
        "context_json_path": "",
        "context_json_rloc": "",
        "context_manifest_path": "",
        "context_manifest_rloc": "",
        "curl_retry_flags": curl_retry_flags,
        "debug": "false",
        "doctor_runtime_rloc": doctor_runtime_rloc,
        "expected_targets_file_path": expected_targets_file_path,
        "expected_targets_file_rloc": "",
        "expected_targets_path": expected_targets_path,
        "expected_targets_rloc": "",
        "fail_on_error": "true" if fail_on_error else "false",
        "filter_prefix": "false",
        "gzip_payloads": "false",
        "keep_payloads": "false",
        "max_wait_sec": "300",
        "ps_name": "generated_uploader.ps1",
        "quiescent_sec": "10",
        "rules_version": "test-rules-version",
        "runtime_selection": "true" if runtime_selection else "false",
        "schema_json_path": "",
        "schema_json_rloc": "",
        "schema_validator_path": "",
        "schema_validator_rloc": "",
        "telemetry_facts_manifest_path": "",
        "telemetry_facts_manifest_rloc": "",
        "uploader_version": "test-uploader-version",
    }
    for key, value in substitutions.items():
        text = text.replace(f"__DDTPL_{key.upper()}__", value)
    unresolved = sorted(set(re.findall(r"__DDTPL_[A-Z0-9_]+__", text)))
    if unresolved:
        raise AssertionError(f"unresolved template placeholders in {rel_path}: {unresolved}")
    return text


class ValidatePayloadSchemaTests(unittest.TestCase):
    """Test case group covering ValidatePayloadSchemaTests behaviors."""
    @classmethod
    def setUpClass(cls) -> None:
        """Execute setUpClass lifecycle behavior."""
        cls.mod = _load_module(
            "validate_payload_schema_mod",
            "tools/core/validate_payload_schema.py",
        )

    def test_type_only_leaves_keep_json_types_and_diagnostics(self) -> None:
        cases = [
            ("string", "ok", 3),
            ("integer", 3, True),
            ("number", 3.5, False),
            ("boolean", True, 1),
            ("null", None, "null"),
            ("array", [None, {"anything": True}], {}),
            ("object", {"anything": [None]}, []),
            (["null", "integer"], None, True),
        ]
        for expected, accepted, rejected in cases:
            with self.subTest(expected=expected):
                schema = {"type": expected}
                valid = self.mod.validate_payload(accepted, schema)
                invalid = self.mod.validate_payload(rejected, schema)
                self.assertTrue(valid.valid)
                self.assertEqual((f"$: expected type {expected}",), invalid.errors)
                self.assertEqual((), valid.warnings)
                self.assertEqual(1, valid.stats["nodes"])
                self.assertEqual(1, valid.stats["type_checks"])
                self.assertEqual(valid.stats, invalid.stats)
                self.assertEqual({"type": expected}, schema)

    def test_type_leaves_do_not_bypass_other_schema_constraints(self) -> None:
        for constraint in ({"const": "other"}, {"enum": ["other"]}, {"not": {}}):
            with self.subTest(constraint=constraint):
                result = self.mod.validate_payload("value", {"type": "string", **constraint})
                self.assertFalse(result.valid)
        warned = self.mod.validate_payload("value", {"type": "string", "not": {}}, unsupported_policy="warn")
        self.assertTrue(warned.valid)
        self.assertEqual(1, len(warned.warnings))

    def _run_main(
        self,
        schema_path: str,
        payload_path: str,
        extra_args: Optional[list[str]] = None,
    ) -> int:
        """Internal helper for run main behavior."""
        old_argv = list(self.mod.sys.argv)
        self.mod.sys.argv = [
            "validate_payload_schema.py",
            schema_path,
            payload_path,
            *(extra_args or []),
        ]
        try:
            return self.mod.main()
        finally:
            self.mod.sys.argv = old_argv

    def test_valid_and_invalid_payload(self) -> None:
        """Validate valid and invalid payload behavior."""
        schema = {
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
            "additionalProperties": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            schema_path = Path(tmp) / "schema.json"
            payload_path = Path(tmp) / "payload.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")

            payload_path.write_text(json.dumps({"ok": True}), encoding="utf-8")
            rc_valid = self._run_main(str(schema_path), str(payload_path))
            self.assertEqual(0, rc_valid)

            payload_path.write_text(json.dumps({"bad": 1}), encoding="utf-8")
            rc_invalid = self._run_main(str(schema_path), str(payload_path))
            self.assertEqual(1, rc_invalid)

    def test_safe_size_handles_missing(self) -> None:
        """Validate safe size handles missing behavior."""
        missing_path = os.path.join(
            tempfile.gettempdir(),
            "does-not-exist-validate-payload-schema",
        )
        value = self.mod._safe_size(missing_path)
        self.assertIsNone(value)

    def test_max_errors_flag_is_supported(self) -> None:
        """Validate max errors flag is supported behavior."""
        schema = {"type": "object"}
        with tempfile.TemporaryDirectory() as tmp:
            schema_path = Path(tmp) / "schema.json"
            payload_path = Path(tmp) / "payload.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            payload_path.write_text(json.dumps({"ok": True}), encoding="utf-8")
            rc = self._run_main(
                str(schema_path),
                str(payload_path),
                extra_args = ["--max-errors", "3"],
            )
            self.assertEqual(0, rc)

    def test_invalid_max_errors_env_returns_usage_error(self) -> None:
        """Validate invalid max errors env returns usage error behavior."""
        schema = {"type": "object"}
        with tempfile.TemporaryDirectory() as tmp:
            schema_path = Path(tmp) / "schema.json"
            payload_path = Path(tmp) / "payload.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            payload_path.write_text(json.dumps({"ok": True}), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"DD_TEST_OPTIMIZATION_SCHEMA_MAX_ERRORS": "not-a-number"},
            ):
                rc = self._run_main(str(schema_path), str(payload_path))
            self.assertEqual(2, rc)

    def test_missing_input_paths_return_usage_error(self) -> None:
        """Validate missing input paths return usage error behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            missing_schema = str(Path(tmp) / "missing-schema.json")
            missing_payload = str(Path(tmp) / "missing-payload.json")
            rc = self._run_main(missing_schema, missing_payload)
            self.assertEqual(2, rc)

    def test_unsupported_keywords_default_to_error(self) -> None:
        """Validate unsupported keywords default to error behavior."""
        schema = {"oneOf": [{"const": "ok"}]}
        errors: list[str] = []
        self.mod._validate("ok", schema, schema, "$", errors, 10)
        self.assertEqual(1, len(errors))
        self.assertIn("unsupported JSON Schema keyword 'oneOf'", errors[0])

    def test_unsupported_keywords_warn_mode(self) -> None:
        """Validate unsupported keywords warn mode behavior."""
        schema = {"oneOf": [{"const": "ok"}]}
        errors: list[str] = []
        stderr = io.StringIO()
        with mock.patch.object(self.mod.sys, "stderr", stderr):
            self.mod._validate(
                "ok",
                schema,
                schema,
                "$",
                errors,
                10,
                unsupported_policy = "warn",
            )
        self.assertEqual([], errors)
        self.assertIn("unsupported JSON Schema keyword 'oneOf'", stderr.getvalue())

    def test_internal_predicates_and_helpers(self) -> None:
        """Validate internal predicates and helpers behavior."""
        self.assertTrue(self.mod._is_number(3))
        self.assertTrue(self.mod._is_number(3.14))
        self.assertFalse(self.mod._is_number(True))
        self.assertFalse(self.mod._is_number("3"))

        self.assertTrue(self.mod._is_type({"a": 1}, "object"))
        self.assertTrue(self.mod._is_type([1], "array"))
        self.assertTrue(self.mod._is_type("x", "string"))
        self.assertTrue(self.mod._is_type(7, "integer"))
        self.assertFalse(self.mod._is_type(True, "integer"))
        self.assertTrue(self.mod._is_type(None, "null"))
        self.assertFalse(self.mod._is_type({}, "unknown"))

        self.assertEqual("unknown", self.mod._format_size(None))
        self.assertEqual("42", self.mod._format_size(42))
        self.assertEqual("a, b", self.mod._sample_keys({"a": 1, "b": 2}))

    def test_resolve_ref_supports_list_indices(self) -> None:
        """Validate resolve ref supports list indices behavior."""
        root = {
            "$defs": {
                "variants": [
                    {"type": "object", "required": ["ok"]},
                ],
            },
        }
        resolved = self.mod._resolve_ref(root, "#/$defs/variants/0")
        self.assertEqual({"type": "object", "required": ["ok"]}, resolved)
        with self.assertRaises(ValueError):
            self.mod._resolve_ref(root, "#/$defs/variants/2")

    def test_validate_direct_number_bounds(self) -> None:
        """Validate validate direct number bounds behavior."""
        schema = {"type": "number", "minimum": 10, "maximum": 20}
        errors: list[str] = []
        self.mod._validate(7, schema, schema, "$", errors, 10)
        self.assertIn("value 7 < minimum 10", errors[0])

        errors = []
        self.mod._validate(42, schema, schema, "$", errors, 10)
        self.assertIn("value 42 > maximum 20", errors[0])

    def test_validate_number_bounds_stops_at_max_errors(self) -> None:
        # Deliberately inconsistent schema to force both bounds to fail.
        """Validate validate number bounds stops at max errors behavior."""
        schema = {"type": "number", "minimum": 10, "maximum": 5}
        errors: list[str] = []
        self.mod._validate(7, schema, schema, "$", errors, 1)
        self.assertEqual(1, len(errors))

    def test_validate_invalid_pattern_properties_regex(self) -> None:
        """Validate validate invalid pattern properties regex behavior."""
        schema = {
            "type": "object",
            "patternProperties": {
                "[": {"type": "string"},
            },
        }
        errors: list[str] = []
        self.mod._validate({"key": "value"}, schema, schema, "$", errors, 10)
        self.assertEqual(1, len(errors))
        self.assertIn("invalid patternProperties regex", errors[0])

    def test_main_resets_stats_between_runs(self) -> None:
        """Validate main resets stats between runs behavior."""
        schema = {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        }
        payload = {"ok": True}
        with tempfile.TemporaryDirectory() as tmp:
            schema_path = Path(tmp) / "schema.json"
            payload_path = Path(tmp) / "payload.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            payload_path.write_text(json.dumps(payload), encoding="utf-8")

            rc_first = self._run_main(str(schema_path), str(payload_path))
            self.assertEqual(0, rc_first)
            nodes_first = self.mod._STATS["nodes"]
            self.assertGreater(nodes_first, 0)

            rc_second = self._run_main(str(schema_path), str(payload_path))
            self.assertEqual(0, rc_second)
            nodes_second = self.mod._STATS["nodes"]
            self.assertEqual(nodes_first, nodes_second)

    def test_parse_args_supports_max_errors(self) -> None:
        """Validate parse args supports max errors behavior."""
        parsed = self.mod._parse_args(["schema.json", "payload.json", "--max-errors", "5"])
        self.assertEqual("schema.json", parsed.schema_path)
        self.assertEqual("payload.json", parsed.payload_path)
        self.assertEqual(5, parsed.max_errors)

    def test_help_exit_returns_zero(self) -> None:
        """Validate help exit returns zero behavior."""
        with mock.patch.object(self.mod, "_parse_args", side_effect=SystemExit(0)):
            rc = self.mod.main()
        self.assertEqual(0, rc)


class TestOptimizationCiWrapperTests(unittest.TestCase):
    """Test case group covering checked-in CI wrapper script contracts."""

    def test_bash_and_powershell_wrappers_use_per_run_bep_files(self) -> None:
        """Validate wrappers avoid shared BEP paths and pass BEP args explicitly."""
        bash_text = _runfile("tools/test_optimization/run_test_optimization_ci.sh").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/test_optimization/run_test_optimization_ci.ps1").read_text(encoding="utf-8")

        for text in (bash_text, powershell_text):
            self.assertIn("--build_event_json_file", text)
            self.assertIn("--bep-json", text)
            self.assertIn("--freshness-source=bep", text)
            self.assertIn("--freshness-mode=required", text)
            self.assertIn("--artifact-source=bep", text)
            self.assertIn("--artifact-staging-dir", text)
            self.assertIn("--report-json", text)
            self.assertIn("DD_TEST_OPTIMIZATION_REPORT_DIR", text)
            self.assertIn("DD_TEST_OPTIMIZATION_DOCTOR_REPORT_JSON", text)
            self.assertIn("uploader-dry-run-report.json", text)
            self.assertIn("uploader-upload-report.json", text)
            self.assertIn("--dry-run", text)
            self.assertIn("--validate-enrichment", text)
            self.assertIn("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE", text)
            self.assertIn("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_COLLECTOR", text)
            self.assertIn("DD_TEST_OPTIMIZATION_PYTHON", text)
            self.assertIn("create_support_bundle.py", text)
            self.assertIn("--tmp-root", text)
            self.assertNotIn(".topt/bazel-bep.json", text)
            self.assertNotIn("DD_TEST_OPTIMIZATION_BEP_JSON=", text)

        self.assertIn("mktemp -d", bash_text)
        self.assertIn("DD_TEST_OPTIMIZATION_KEEP_TMP", bash_text)
        self.assertIn("resolve_python", bash_text)
        self.assertIn("resolve_output_base", bash_text)
        self.assertIn("NewGuid", powershell_text)
        self.assertIn("DD_TEST_OPTIMIZATION_KEEP_TMP", powershell_text)
        self.assertIn("Get-PythonForSupportBundle", powershell_text)
        self.assertIn("Get-OutputBase", powershell_text)

    def test_bash_wrapper_preserves_failed_test_status(self) -> None:
        """Validate Bash wrapper reports the original bazel test exit code."""
        bash = _require_functional_bash(self)
        wrapper = _runfile("tools/test_optimization/run_test_optimization_ci.sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bazel = root / "bazel"
            log_path = root / "bazel.log"
            fake_bazel.write_text(
                f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> {str(log_path)!r}
case "$1" in
  test) exit 7 ;;
  run) exit 0 ;;
  *) exit 99 ;;
esac
""",
                encoding="utf-8",
            )
            fake_bazel.chmod(0o755)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            env = os.environ.copy()
            env["BAZEL"] = str(fake_bazel)
            env["DD_TEST_OPTIMIZATION_TMPDIR"] = str(tmpdir)

            result = subprocess.run(
                [
                    bash,
                    str(wrapper),
                    "--keep-tmp",
                    "--report-dir",
                    str(root / "reports"),
                    "//pkg:target",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )

            self.assertEqual(7, result.returncode, result.stderr)
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("test --config=test-optimization", log_text)
            self.assertIn("--build_event_json_file=", log_text)
            # One run: the uploader applies its doctor's checks and writes the doctor's report.
            self.assertNotIn("dd_test_optimization_doctor", log_text)
            self.assertIn("--artifact-staging-dir=", log_text)
            normalized_log_text = log_text.replace("\\", "/")
            self.assertIn(f"--doctor-report-json={(root / 'reports' / 'doctor-report.json').as_posix()}", normalized_log_text)
            self.assertIn(
                f"--report-json={(root / 'reports' / 'uploader-dry-run-report.json').as_posix()}",
                normalized_log_text,
            )

    def test_bash_wrapper_uploads_after_partial_validation_failures(self) -> None:
        """Validate upload still processes fresh payloads after validation failures."""
        bash = _require_functional_bash(self)
        wrapper = _runfile("tools/test_optimization/run_test_optimization_ci.sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bazel = root / "bazel"
            log_path = root / "bazel.log"
            fake_bazel.write_text(
                f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> {str(log_path)!r}
if [[ "$1" == "test" ]]; then exit 0; fi
if [[ "$1" == "run" && "$3" == "//:dd_test_optimization_doctor" ]]; then exit 11; fi
if [[ "$1" == "run" && "$*" == *"--dry-run"* ]]; then exit 12; fi
if [[ "$1" == "run" && "$3" == "//:dd_upload_payloads" ]]; then exit 0; fi
exit 99
""",
                encoding="utf-8",
            )
            fake_bazel.chmod(0o755)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            env = os.environ.copy()
            env["BAZEL"] = str(fake_bazel)
            env["DD_TEST_OPTIMIZATION_TMPDIR"] = str(tmpdir)
            uploader_report = root / "custom-uploader-report.json"

            result = subprocess.run(
                [
                    bash,
                    str(wrapper),
                    "--upload",
                    "--doctor-target",
                    "//:dd_test_optimization_doctor",
                    "--uploader-report-json",
                    str(uploader_report),
                    "//pkg:target",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )

            self.assertEqual(11, result.returncode, result.stderr)
            upload_commands = [
                line
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if "//:dd_upload_payloads" in line
            ]
            self.assertEqual(1, len(upload_commands), upload_commands)
            self.assertIn("--validate-enrichment", upload_commands[0])
            self.assertNotIn("--dry-run", upload_commands[0])
            self.assertIn(f"--report-json={uploader_report}", upload_commands[0])

    def test_bash_wrapper_support_bundle_preserves_failed_test_status(self) -> None:
        """Validate Bash support bundle path preserves the original test status."""
        if os.name == "nt":
            self.skipTest("Windows support bundle execution is covered by the PowerShell wrapper")
        bash = _require_functional_bash(self)
        wrapper = _runfile("tools/test_optimization/run_test_optimization_ci.sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bazel = root / "bazel"
            log_path = root / "bazel.log"
            fake_bazel.write_text(
                f"""#!/usr/bin/env bash
printf '%s\n' "$*" >> {str(log_path)!r}
case "$1 $2" in
  "info output_base") printf '%s\n' {str(root / 'output-base')!r}; exit 0 ;;
esac
case "$1" in
  test) exit 7 ;;
  run) exit 0 ;;
  *) exit 99 ;;
esac
""",
                encoding="utf-8",
            )
            fake_bazel.chmod(0o755)
            fake_collector = root / "create_support_bundle.py"
            collector_log = root / "collector.log"
            fake_collector.write_text(
                f"""#!/usr/bin/env python3
import json
import pathlib
import sys

args = sys.argv[1:]
pathlib.Path({str(collector_log)!r}).write_text("\\n".join(args), encoding="utf-8")
manifest_path = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--command-manifest-json="))
manifest = json.loads(pathlib.Path(manifest_path).read_text(encoding="utf-8"))
assert manifest["targets"] == ["//pkg:target"], manifest
assert manifest["test_flags"] == ["--remote_download_regex=.*test[.]outputs.*"], manifest
assert len(manifest["bep_files"]) == 1 and manifest["bep_files"][0].endswith(".bep.json"), manifest
assert manifest["doctor_report_json"] == {str(root / "custom-doctor.json")!r}, manifest
assert manifest["upload_enabled"] is False, manifest
assert manifest["artifact_staging_dir"], manifest
output_path = None
for arg in args:
    if arg.startswith("--output="):
        output_path = arg.split("=", 1)[1]
        break
if output_path is None:
    raise AssertionError(f"missing --output argument: {{args!r}}")
pathlib.Path(output_path).write_bytes(b"fake support bundle")
sys.exit(0)
""",
                encoding="utf-8",
            )
            fake_collector.chmod(0o755)
            python_shim = root / "python-shim"
            python_shim_log = root / "python-shim.log"
            python_shim.write_text(
                f"""#!/usr/bin/env bash
printf '%s\n' "$1" >> {str(python_shim_log)!r}
exec {sys.executable!r} "$@"
""",
                encoding="utf-8",
            )
            python_shim.chmod(0o755)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            env = os.environ.copy()
            env["BAZEL"] = str(fake_bazel)
            env["DD_TEST_OPTIMIZATION_TMPDIR"] = str(tmpdir)
            env["DD_TEST_OPTIMIZATION_PYTHON"] = str(python_shim)

            result = subprocess.run(
                [
                    bash,
                    str(wrapper),
                    "--keep-tmp",
                    "--report-dir",
                    str(root / "reports"),
                    "--doctor-report-json",
                    str(root / "custom-doctor.json"),
                    "--test-flag",
                    "--remote_download_regex=.*test[.]outputs.*",
                    "--support-bundle",
                    str(root / "support.zip"),
                    "--support-bundle-collector",
                    str(fake_collector),
                    "//pkg:target",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )

            self.assertEqual(7, result.returncode, result.stderr)
            self.assertTrue((root / "support.zip").exists())
            collector_args = collector_log.read_text(encoding="utf-8")
            self.assertIn("--command-manifest-json=", collector_args)
            self.assertIn(f"--report-json={root / 'custom-doctor.json'}", collector_args)
            self.assertIn("--tmp-root=", collector_args)
            self.assertIn("--bep-json=", collector_args)
            shim_calls = python_shim_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("-", shim_calls)
            self.assertIn(str(fake_collector), shim_calls)

    def test_bash_wrapper_support_bundle_with_real_collector_writes_zip(self) -> None:
        """Validate Bash wrapper can create a real support bundle archive."""
        if os.name == "nt":
            self.skipTest("Windows support bundle execution is covered by the PowerShell wrapper")
        bash = _require_functional_bash(self)
        wrapper = _runfile("tools/test_optimization/run_test_optimization_ci.sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bazel = root / "bazel"
            log_path = root / "bazel.log"
            fake_bazel.write_text(
                f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> {str(log_path)!r}
case "$1 $2" in
  "info output_base") printf '%s\\n' {str(root / 'output-base')!r}; exit 0 ;;
esac
if [[ "$1" == "test" ]]; then
  bep_json=""
  target=""
  for arg in "$@"; do
    case "$arg" in
      --build_event_json_file=*) bep_json="${{arg#--build_event_json_file=}}" ;;
      //*) target="$arg" ;;
    esac
  done
  mkdir -p "$(dirname "$bep_json")"
  cat > "$bep_json" <<JSON
{{"id":{{"testResult":{{"label":"$target","run":1,"shard":1,"attempt":1}}}},"testResult":{{"cachedLocally":false,"testActionOutput":[{{"name":"outputs.zip","uri":"file://{str(root / 'outputs.zip')}"}}]}}}}
JSON
  exit 0
fi
if [[ "$1" == "run" ]]; then
  report_json=""
  for arg in "$@"; do
    case "$arg" in
      --report-json=*) report_json="${{arg#--report-json=}}" ;;
      --doctor-report-json=*)
        doctor_json="${{arg#--doctor-report-json=}}"
        mkdir -p "$(dirname "$doctor_json")"
        cat > "$doctor_json" <<JSON
{{"tool":"dd-test-optimization-doctor","result":{{"status":"ok","reason_code":"ok","reason":"","next_steps":[]}},"summary":{{"payloads":{{"tests":1,"coverage":0,"telemetry":0}}}}}}
JSON
        ;;
    esac
  done
  if [[ -n "$report_json" ]]; then
    mkdir -p "$(dirname "$report_json")"
    case "$3" in
      *dd_test_optimization_doctor*) tool="dd-test-optimization-doctor" ;;
      *) tool="dd-test-optimization-uploader" ;;
    esac
    cat > "$report_json" <<JSON
{{"tool":"$tool","result":{{"status":"ok","reason_code":"ok","reason":"","next_steps":[]}},"summary":{{"payloads":{{"tests":1,"coverage":0,"telemetry":0}}}}}}
JSON
  fi
  exit 0
fi
exit 99
""",
                encoding="utf-8",
            )
            fake_bazel.chmod(0o755)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            support_bundle = root / "reports" / "support.zip"
            env = os.environ.copy()
            env["BAZEL"] = str(fake_bazel)
            env["DD_TEST_OPTIMIZATION_TMPDIR"] = str(tmpdir)
            env["DD_TEST_OPTIMIZATION_PYTHON"] = sys.executable

            result = subprocess.run(
                [
                    bash,
                    str(wrapper),
                    "--keep-tmp",
                    "--report-dir",
                    str(root / "reports"),
                    "--test-flag",
                    "--remote_download_regex=.*test[.]outputs.*",
                    "--support-bundle",
                    str(support_bundle),
                    "//pkg:target",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )

            self.assertEqual(0, result.returncode, result.stderr)
            with zipfile.ZipFile(support_bundle) as zf:
                names = set(zf.namelist())
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                command = json.loads(zf.read("command/flags.json").decode("utf-8"))

        self.assertIn("summary.md", names)
        self.assertIn("environment/runtime.json", names)
        self.assertIn("reports/doctor-report.json", names)
        self.assertIn("reports/uploader-dry-run-report.json", names)
        self.assertIn("command/flags.json", names)
        self.assertEqual("ok", diagnostics["summary"]["status"])
        self.assertEqual(2, diagnostics["summary"]["report_count"])
        self.assertEqual(1, diagnostics["summary"]["bep_summary_count"])
        self.assertEqual("ok", diagnostics["summary"]["primary_reason_code"])
        self.assertEqual(["//pkg:target"], command["targets"])
        self.assertEqual(["--remote_download_regex=.*test[.]outputs.*"], command["test_flags"])
        self.assertEqual("dd-test-optimization-doctor", diagnostics["reports"][0]["tool"])
        self.assertEqual("dd-test-optimization-uploader", diagnostics["reports"][1]["tool"])

    def test_powershell_wrapper_reaches_uploader_when_bazel_writes_stdout(self) -> None:
        """Validate PowerShell wrapper keeps command statuses separate from Bazel stdout."""
        pwsh = _require_command(self, "pwsh", "pwsh is required for PowerShell wrapper smoke")
        wrapper = _runfile("tools/test_optimization/run_test_optimization_ci.ps1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bazel = root / "bazel.ps1"
            log_path = root / "bazel.log"
            fake_bazel.write_text(
                f"""
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$BazelArgs)
Write-Output ("fake bazel stdout: " + ($BazelArgs -join ' '))
Add-Content -LiteralPath {str(log_path)!r} -Value ($BazelArgs -join ' ')
if ($BazelArgs.Count -gt 1 -and $BazelArgs[0] -eq 'info' -and $BazelArgs[1] -eq 'output_base') {{
  Write-Output {str(root / 'output-base')!r}
  exit 0
}}
if ($BazelArgs.Count -gt 0 -and $BazelArgs[0] -eq 'test') {{
  foreach ($Arg in $BazelArgs) {{
    if ($Arg.StartsWith("--build_event_json_file=")) {{
      $BepJson = $Arg.Substring("--build_event_json_file=".Length)
      New-Item -ItemType Directory -Force -Path (Split-Path -Parent $BepJson) | Out-Null
      Set-Content -LiteralPath $BepJson -Encoding UTF8 -Value '{{"id":{{"testResult":{{"label":"//pkg:target","run":1,"shard":1,"attempt":1}}}},"testResult":{{"cachedLocally":false,"testActionOutput":[{{"name":"outputs.zip","uri":"file:///tmp/outputs.zip"}}]}}}}'
    }}
  }}
  exit 0
}}
if ($BazelArgs.Count -gt 0 -and $BazelArgs[0] -eq 'run') {{
  $ReportJson = ""
  foreach ($Arg in $BazelArgs) {{
    if ($Arg.StartsWith("--report-json=")) {{
      $ReportJson = $Arg.Substring("--report-json=".Length)
    }}
    if ($Arg.StartsWith("--doctor-report-json=")) {{
      $DoctorJson = $Arg.Substring("--doctor-report-json=".Length)
      New-Item -ItemType Directory -Force -Path (Split-Path -Parent $DoctorJson) | Out-Null
      Set-Content -LiteralPath $DoctorJson -Encoding UTF8 -Value '{{"tool":"dd-test-optimization-doctor","status":"ok","result":{{"status":"ok","reason_code":"ok","reason":"","next_steps":[]}}}}'
    }}
  }}
  if (-not [string]::IsNullOrWhiteSpace($ReportJson)) {{
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ReportJson) | Out-Null
    if (($BazelArgs -join ' ') -like '*dd_test_optimization_doctor*') {{
      Set-Content -LiteralPath $ReportJson -Encoding UTF8 -Value '{{"tool":"dd-test-optimization-doctor","status":"ok","result":{{"status":"ok","reason_code":"ok","reason":"","next_steps":[]}}}}'
    }} else {{
      Set-Content -LiteralPath $ReportJson -Encoding UTF8 -Value '{{"tool":"dd-test-optimization-uploader","config":{{"artifact_source":"bep"}},"payloads":{{"tests":{{"processed":1}}}}}}'
    }}
  }}
  exit 0
}}
exit 99
""",
                encoding="utf-8",
            )
            fake_bazel.chmod(0o755)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            env = os.environ.copy()
            env["DD_TEST_OPTIMIZATION_TMPDIR"] = str(tmpdir)

            result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(wrapper),
                    "-Bazel",
                    str(fake_bazel),
                    "-ReportDir",
                    str(root / "reports"),
                    "-TestFlag",
                    "--remote_download_regex=.*test[.]outputs.*",
                    "//pkg:target",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )

            self.assertEqual(0, result.returncode, result.stderr + result.stdout)
            self.assertTrue((root / "reports" / "doctor-report.json").exists(), result.stderr + result.stdout)
            self.assertTrue((root / "reports" / "uploader-dry-run-report.json").exists(), result.stderr + result.stdout)
            log_text = log_path.read_text(encoding="utf-8")

        self.assertIn("//:dd_upload_payloads", log_text)
        self.assertIn("--dry-run --validate-enrichment", log_text)

    def test_powershell_wrapper_uploads_after_partial_validation_failures(self) -> None:
        """Validate PowerShell uploads fresh payloads after validation failures."""
        pwsh = _require_command(self, "pwsh", "pwsh is required for PowerShell wrapper smoke")
        wrapper = _runfile("tools/test_optimization/run_test_optimization_ci.ps1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bazel = root / "bazel.ps1"
            log_path = root / "bazel.log"
            fake_bazel.write_text(
                f"""
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$BazelArgs)
$Command = $BazelArgs -join ' '
Add-Content -LiteralPath {str(log_path)!r} -Value $Command
if ($BazelArgs[0] -eq 'test') {{ exit 0 }}
if ($Command -like '*//:dd_test_optimization_doctor*') {{ exit 11 }}
if ($Command -like '*//:dd_upload_payloads*--dry-run*') {{ exit 12 }}
if ($Command -like '*//:dd_upload_payloads*') {{ exit 0 }}
exit 99
""",
                encoding="utf-8",
            )
            fake_bazel.chmod(0o755)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            env = os.environ.copy()
            env["DD_TEST_OPTIMIZATION_TMPDIR"] = str(tmpdir)
            uploader_report = root / "custom-uploader-report.json"
            env["DD_TEST_OPTIMIZATION_UPLOADER_REPORT_JSON"] = str(uploader_report)

            result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(wrapper),
                    "-Bazel",
                    str(fake_bazel),
                    "-Upload",
                    "-DoctorTarget",
                    "//:dd_test_optimization_doctor",
                    "//pkg:target",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )

            self.assertEqual(11, result.returncode, result.stderr + result.stdout)
            upload_commands = [
                line
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if "//:dd_upload_payloads" in line
            ]
            self.assertEqual(1, len(upload_commands), upload_commands)
            self.assertIn("--validate-enrichment", upload_commands[0])
            self.assertNotIn("--dry-run", upload_commands[0])
            self.assertIn(f"--report-json={uploader_report}", upload_commands[0])

    def test_powershell_wrapper_support_bundle_preserves_failed_test_status(self) -> None:
        """Validate PowerShell support bundle path preserves the original test status."""
        pwsh = _require_command(self, "pwsh", "pwsh is required for PowerShell support bundle smoke")
        wrapper = _runfile("tools/test_optimization/run_test_optimization_ci.ps1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bazel = root / "bazel.ps1"
            log_path = root / "bazel.log"
            fake_bazel.write_text(
                f"""
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$BazelArgs)
Add-Content -LiteralPath {str(log_path)!r} -Value ($BazelArgs -join ' ')
if ($BazelArgs.Count -gt 1 -and $BazelArgs[0] -eq 'info' -and $BazelArgs[1] -eq 'output_base') {{
  Write-Output {str(root / 'output-base')!r}
  exit 0
}}
if ($BazelArgs.Count -gt 0 -and $BazelArgs[0] -eq 'test') {{ exit 7 }}
if ($BazelArgs.Count -gt 0 -and $BazelArgs[0] -eq 'run') {{ exit 0 }}
exit 99
""",
                encoding="utf-8",
            )
            fake_bazel.chmod(0o755)
            fake_collector = root / "create_support_bundle.py"
            collector_log = root / "collector.log"
            fake_python = root / "fake_python.ps1"
            fake_collector.write_text(
                "# Placeholder collector path. fake_python.ps1 validates the forwarded arguments.\n",
                encoding="utf-8",
            )
            fake_collector.chmod(0o755)
            fake_python.write_text(
                f"""
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$ShimArgs)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
if ($ShimArgs.Count -lt 1) {{
  throw "missing collector path"
}}
if (-not (Test-Path -LiteralPath $ShimArgs[0] -PathType Leaf) -or -not $ShimArgs[0].EndsWith("create_support_bundle.py")) {{
  throw "unexpected collector path: $($ShimArgs[0])"
}}
$CollectorArgs = @()
if ($ShimArgs.Count -gt 1) {{
  $CollectorArgs = $ShimArgs[1..($ShimArgs.Count - 1)]
}}
Set-Content -LiteralPath {str(collector_log)!r} -Value ($CollectorArgs -join "`n") -Encoding UTF8
$ManifestPath = ""
$OutputPath = ""
foreach ($Arg in $CollectorArgs) {{
  if ($Arg.StartsWith("--command-manifest-json=")) {{
    $ManifestPath = $Arg.Substring("--command-manifest-json=".Length)
  }}
  if ($Arg.StartsWith("--output=")) {{
    $OutputPath = $Arg.Substring("--output=".Length)
  }}
}}
if ([string]::IsNullOrWhiteSpace($ManifestPath)) {{
  throw "missing --command-manifest-json argument: $($CollectorArgs -join ' ')"
}}
if ([string]::IsNullOrWhiteSpace($OutputPath)) {{
  throw "missing --output argument: $($CollectorArgs -join ' ')"
}}
$Manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
$Targets = @($Manifest.targets)
if ($Targets.Count -ne 1 -or $Targets[0] -ne "//pkg:target") {{
  throw "unexpected targets: $($Targets -join ',')"
}}
$TestFlags = @($Manifest.test_flags)
if ($TestFlags.Count -ne 1 -or $TestFlags[0] -ne "--remote_download_regex=.*test[.]outputs.*") {{
  throw "unexpected test flags: $($TestFlags -join ',')"
}}
$BepFiles = @($Manifest.bep_files)
if ($BepFiles.Count -ne 1 -or -not $BepFiles[0].EndsWith(".bep.json")) {{
  throw "unexpected BEP files: $($BepFiles -join ',')"
}}
if (-not $Manifest.doctor_report_json.EndsWith("custom-doctor.json")) {{
  throw "unexpected doctor report: $($Manifest.doctor_report_json)"
}}
if ($Manifest.upload_enabled -ne $false) {{
  throw "unexpected upload flag: $($Manifest.upload_enabled)"
}}
if ([string]::IsNullOrWhiteSpace($Manifest.artifact_staging_dir)) {{
  throw "missing artifact staging dir"
}}
[System.IO.File]::WriteAllBytes($OutputPath, [System.Text.Encoding]::UTF8.GetBytes("fake support bundle"))
exit 0
""",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            tmpdir = root / "tmp"
            tmpdir.mkdir()
            env = os.environ.copy()
            env["DD_TEST_OPTIMIZATION_TMPDIR"] = str(tmpdir)
            env["DD_TEST_OPTIMIZATION_PYTHON"] = str(fake_python)

            result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(wrapper),
                    "-Bazel",
                    str(fake_bazel),
                    "-KeepTmp",
                    "-ReportDir",
                    str(root / "reports"),
                    "-DoctorReportJson",
                    str(root / "custom-doctor.json"),
                    "-TestFlag",
                    "--remote_download_regex=.*test[.]outputs.*",
                    "-SupportBundle",
                    str(root / "support.zip"),
                    "-SupportBundleCollector",
                    str(fake_collector),
                    "//pkg:target",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )

            self.assertEqual(7, result.returncode, result.stderr)
            failure_output = result.stderr + result.stdout
            self.assertTrue(collector_log.exists(), failure_output)
            collector_args = collector_log.read_text(encoding="utf-8")
            self.assertTrue((root / "support.zip").exists(), failure_output + "\n" + collector_args)
            self.assertIn("--command-manifest-json=", collector_args)
            self.assertIn(f"--report-json={root / 'custom-doctor.json'}", collector_args)
            self.assertIn("--tmp-root=", collector_args)
            self.assertIn("--bep-json=", collector_args)


class ReportSummaryRendererTests(unittest.TestCase):
    """Test case group covering customer-facing diagnostic summary rendering."""

    def test_render_report_summary_explains_dry_run_no_upload(self) -> None:
        """Validate summary renderer prints the no-upload reason and next step."""
        mod = _load_module("render_report_summary", "tools/test_optimization/render_report_summary.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doctor = root / "doctor-report.json"
            uploader = root / "uploader-dry-run-report.json"
            doctor.write_text(
                json.dumps({
                    "tool": "dd-test-optimization-doctor",
                    "result": {
                        "status": "ok",
                        "reason_code": "ok",
                        "reason": "Doctor validation succeeded.",
                        "next_steps": [],
                    },
                    "summary": {"expected_targets": 3, "payloads": {"tests": 5, "coverage": 0, "telemetry": 8}},
                    "bep": {"eligible_outputs": 3, "cached_outputs": 0, "remote_only_outputs": []},
                    "artifacts": {"staged_count": 3},
                }),
                encoding="utf-8",
            )
            uploader.write_text(
                json.dumps({
                    "tool": "dd-test-optimization-uploader",
                    "result": {
                        "status": "ok",
                        "reason_code": "upload_skipped_dry_run",
                        "reason": "Dry-run completed successfully; real upload was not requested.",
                        "next_steps": ["Run again with --upload to send payloads."],
                    },
                    "upload": {"attempted": False, "dry_run": True},
                    "payloads": {"discovered": {"tests": 5, "coverage": 0, "telemetry": 8}},
                }),
                encoding="utf-8",
            )

            text = mod.render_summary([doctor, uploader])

        self.assertIn("Reason: upload_skipped_dry_run", text)
        self.assertIn("Payloads discovered: tests=5, coverage=0, telemetry=8", text)
        self.assertIn("Run again with --upload", text)


class SupportBundleTests(unittest.TestCase):
    """Test case group covering support bundle collection."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module(
            "create_support_bundle",
            "tools/test_optimization/create_support_bundle.py",
        )

    def test_create_support_bundle_writes_redacted_zip(self) -> None:
        """Validate support bundle zip content and redaction behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "reports"
            report_dir.mkdir()
            long_reason = "remote bytestream://remote-cas/blobs/abc/123?token=secret " + ("x" * 20005)
            doctor_report = report_dir / "doctor-report.json"
            doctor_report.write_text(
                json.dumps({
                    "tool": "dd-test-optimization-doctor",
                    "result": {
                        "status": "fail",
                        "reason_code": "bep_output_remote_only_without_downloader",
                        "reason": long_reason,
                        "next_steps": ["Use --remote_download_regex to materialize outputs."],
                    },
                    "summary": {"payloads": {"tests": 2, "coverage": 0, "telemetry": 1}},
                    "config": {"workspace": str(root), "testlogs_dir": str(root / "bazel-testlogs")},
                    "outputs": [{"path": str(root / "bazel-testlogs" / "pkg" / "target" / "test.outputs")}],
                    "bep": {"remote_only_outputs": [{"uri": "https://example.invalid/a?X-Amz-Signature=abc"}]},
                }),
                encoding="utf-8",
            )
            bep = root / "one.bep.json"
            bep.write_text(
                complete_bep_json(json.dumps({
                    "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "cachedLocally": False,
                        "testActionOutput": [
                            {
                                "name": "outputs.zip",
                                "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                "pathPrefix": [
                                    "bazel-out",
                                    "darwin_arm64-fastbuild",
                                    "testlogs",
                                    "pkg",
                                    "target",
                                    "test.outputs",
                                ],
                            }
                        ],
                    },
                }) + "\n", invocation=str(bep)),
                encoding="utf-8",
            )
            command_manifest = root / "flags.json"
            command_manifest.write_text(
                json.dumps({
                    "bazel": "/opt/homebrew/bin/bazel",
                    "targets": ["//pkg:target"],
                    "test_flags": [
                        "--remote_download_regex=.*test\\.outputs.*",
                        "--test_env=DD_API_KEY=abc123",
                        "--test_env=DD_AUTHORIZATION=Bearer abc",
                    ],
                    "bep_files": [str(bep)],
                    "artifact_staging_dir": str(root / "tmp" / "bep-artifacts"),
                    "workspace_root": str(root),
                    "output_base": str(root / "output-base"),
                }),
                encoding="utf-8",
            )
            output = root / "support.zip"

            rc = self.mod.main([
                "--report-dir",
                str(report_dir),
                "--bep-json",
                str(bep),
                "--command-manifest-json",
                str(command_manifest),
                "--workspace-root",
                str(root),
                "--output-base",
                str(root / "output-base"),
                "--tmp-root",
                str(root / "tmp"),
                "--output",
                str(output),
            ])

            self.assertEqual(0, rc)
            with zipfile.ZipFile(output) as zf:
                names = set(zf.namelist())
                self.assertIn("diagnostics.json", names)
                self.assertIn("summary.md", names)
                self.assertIn("reports/doctor-report.json", names)
                self.assertIn("bep/1_one.bep.summary.json", names)
                self.assertIn("command/flags.json", names)
                self.assertIn("environment/runtime.json", names)
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                report_text = zf.read("reports/doctor-report.json").decode("utf-8")
                flags = json.loads(zf.read("command/flags.json").decode("utf-8"))
                summary = zf.read("summary.md").decode("utf-8")
                runtime = zf.read("environment/runtime.json").decode("utf-8")

        self.assertEqual(sorted(names), diagnostics["bundle"]["files"])
        self.assertEqual(
            "bep_output_remote_only_without_downloader",
            diagnostics["summary"]["primary_reason_code"],
        )
        self.assertEqual("fail", diagnostics["summary"]["status"])
        self.assertEqual("bep/1_one.bep.summary.json", diagnostics["bep"][0]["path"])
        self.assertIn("# Datadog Test Optimization Upload Diagnostics", summary)
        self.assertIn("## Support bundle", summary)
        self.assertIn("Primary reason: bep_output_remote_only_without_downloader", summary)
        self.assertNotIn(str(root), report_text)
        self.assertNotIn("X-Amz-Signature=abc", report_text)
        self.assertIn("<workspace>", report_text)
        self.assertNotIn("token=secret", summary)
        self.assertIn("...<truncated", summary)
        self.assertNotIn(str(root), summary)
        self.assertNotIn(str(root), runtime)
        self.assertEqual(str(Path("<tmp>") / "bep-artifacts"), flags["artifact_staging_dir"])
        self.assertEqual(
            [
                "--remote_download_regex=.*test\\.outputs.*",
                "--test_env=DD_API_KEY=<redacted>",
                "--test_env=DD_AUTHORIZATION=<redacted>",
            ],
            flags["test_flags"],
        )
        self.assertNotIn("abc123", json.dumps(flags, sort_keys=True))
        self.assertNotIn("Bearer abc", json.dumps(flags, sort_keys=True))

    def test_create_support_bundle_includes_explicit_report_paths(self) -> None:
        """Validate explicit reports are included before standard report names."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "reports"
            report_dir.mkdir()
            explicit_report = root / "custom-doctor-report.json"
            explicit_report.write_text(
                json.dumps({
                    "tool": "dd-test-optimization-doctor",
                    "result": {"status": "ok", "reason_code": "ok", "reason": "", "next_steps": []},
                    "summary": {"payloads": {"tests": 1, "coverage": 0, "telemetry": 0}},
                }),
                encoding="utf-8",
            )
            second_dir = root / "other"
            second_dir.mkdir()
            second_report = second_dir / "custom-doctor-report.json"
            second_report.write_text(
                json.dumps({
                    "tool": "dd-test-optimization-uploader",
                    "result": {"status": "ok", "reason_code": "ok", "reason": "", "next_steps": []},
                    "summary": {"payloads": {"tests": 1, "coverage": 0, "telemetry": 0}},
                }),
                encoding="utf-8",
            )
            output = root / "support.zip"

            rc = self.mod.main([
                "--report-dir",
                str(report_dir),
                "--report-json",
                str(explicit_report),
                "--report-json",
                str(second_report),
                "--workspace-root",
                str(root),
                "--output",
                str(output),
            ])

            self.assertEqual(0, rc)
            with zipfile.ZipFile(output) as zf:
                names = set(zf.namelist())
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))

        self.assertIn("reports/custom-doctor-report.json", names)
        self.assertIn("reports/custom-doctor-report_2.json", names)
        self.assertEqual(2, diagnostics["summary"]["report_count"])
        self.assertEqual("dd-test-optimization-doctor", diagnostics["reports"][0]["tool"])
        self.assertEqual("dd-test-optimization-uploader", diagnostics["reports"][1]["tool"])

    def test_create_support_bundle_keeps_success_status_with_remote_only_warning(self) -> None:
        """Validate remote-only BEP warnings do not override successful reports."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "reports"
            report_dir.mkdir()
            (report_dir / "doctor-report.json").write_text(
                json.dumps({
                    "tool": "dd-test-optimization-doctor",
                    "result": {"status": "ok", "reason_code": "ok", "reason": "", "next_steps": []},
                    "summary": {"payloads": {"tests": 1, "coverage": 0, "telemetry": 0}},
                }),
                encoding="utf-8",
            )
            bep = root / "remote.bep.json"
            bep.write_text(
                complete_bep_json(json.dumps({
                    "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "cachedLocally": False,
                        "testActionOutput": [
                            {"name": "outputs.zip", "uri": "bytestream://remote-cas/blobs/deadbeef/123"}
                        ],
                    },
                }) + "\n", invocation=str(bep)),
                encoding="utf-8",
            )
            output = root / "support.zip"

            self.mod.main([
                "--report-dir",
                str(report_dir),
                "--bep-json",
                str(bep),
                "--workspace-root",
                str(root),
                "--output",
                str(output),
            ])

            with zipfile.ZipFile(output) as zf:
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))

        self.assertEqual("ok", diagnostics["summary"]["status"])
        self.assertEqual(["BEP file 1 contained 1 remote-only uploadable outputs."], diagnostics["summary"]["warnings"])

    def test_create_support_bundle_skips_missing_bep_with_warning(self) -> None:
        """Validate missing BEP paths are warnings, not fatal errors."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "reports"
            report_dir.mkdir()
            (report_dir / "doctor-report.json").write_text(
                json.dumps({
                    "tool": "dd-test-optimization-doctor",
                    "result": {"status": "ok", "reason_code": "ok", "reason": "", "next_steps": []},
                    "summary": {"payloads": {"tests": 1, "coverage": 0, "telemetry": 0}},
                }),
                encoding="utf-8",
            )
            missing_bep = root / "missing.bep.json"
            output = root / "support.zip"

            rc = self.mod.main([
                "--report-dir",
                str(report_dir),
                "--bep-json",
                str(missing_bep),
                "--workspace-root",
                str(root),
                "--output",
                str(output),
            ])

            self.assertEqual(0, rc)
            with zipfile.ZipFile(output) as zf:
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))

        self.assertEqual("ok", diagnostics["summary"]["status"])
        self.assertEqual(0, diagnostics["summary"]["bep_summary_count"])
        self.assertEqual(
            ["BEP file 1 was missing or unreadable and was skipped: missing.bep.json"],
            diagnostics["summary"]["warnings"],
        )

    def test_create_support_bundle_marks_missing_reports_as_failure(self) -> None:
        """Validate a bundle with no usable reports is not reported as ok."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "reports"
            report_dir.mkdir()
            output = root / "support.zip"

            rc = self.mod.main([
                "--report-dir",
                str(report_dir),
                "--workspace-root",
                str(root),
                "--output",
                str(output),
            ])

            self.assertEqual(0, rc)
            with zipfile.ZipFile(output) as zf:
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))

        self.assertEqual("fail", diagnostics["summary"]["status"])
        self.assertEqual("missing_reports", diagnostics["summary"]["primary_reason_code"])
        self.assertEqual(0, diagnostics["summary"]["report_count"])
        self.assertIn(
            "No usable doctor or uploader reports were included.",
            diagnostics["summary"]["warnings"],
        )

    def test_create_support_bundle_skips_malformed_report_with_warning(self) -> None:
        """Validate malformed reports are skipped without losing usable reports."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "reports"
            report_dir.mkdir()
            (report_dir / "doctor-report.json").write_text("{not-json", encoding="utf-8")
            (report_dir / "uploader-dry-run-report.json").write_text(
                json.dumps({
                    "tool": "dd-test-optimization-uploader",
                    "result": {"status": "ok", "reason_code": "ok", "reason": "", "next_steps": []},
                    "summary": {"payloads": {"tests": 1, "coverage": 0, "telemetry": 0}},
                }),
                encoding="utf-8",
            )
            output = root / "support.zip"

            rc = self.mod.main([
                "--report-dir",
                str(report_dir),
                "--workspace-root",
                str(root),
                "--output",
                str(output),
            ])

            self.assertEqual(0, rc)
            with zipfile.ZipFile(output) as zf:
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                names = set(zf.namelist())

        self.assertEqual("ok", diagnostics["summary"]["status"])
        self.assertEqual(1, diagnostics["summary"]["report_count"])
        self.assertIn("reports/uploader-dry-run-report.json", names)
        self.assertNotIn("reports/doctor-report.json", names)
        self.assertIn(
            "Report file doctor-report.json was unreadable or malformed and was skipped (JSONDecodeError)",
            diagnostics["summary"]["warnings"],
        )

    def test_summarize_bep_supports_snake_case_and_cached_remote_events(self) -> None:
        """Validate BEP summary supports snake_case and cached remote events."""
        summary = self.mod.summarize_bep(
            _runfile("tools/tests/python/fixtures/bep_snake_case_remote_cached.ndjson")
        )

        self.assertEqual(2, summary["test_result_events"])
        self.assertEqual(["//pkg:remote_only", "//pkg:target"], summary["labels"])
        self.assertEqual(2, summary["labels_total"])
        self.assertFalse(summary["labels_truncated"])
        self.assertEqual(2, summary["uploadable_outputs"])
        self.assertEqual(1, summary["cached_outputs"])
        self.assertEqual(1, summary["remote_only_outputs"])
        self.assertEqual({"test.outputs": 2}, summary["outputs_by_name"])

    def test_summarize_bep_maps_log_xml_outputs_to_test_outputs(self) -> None:
        """Validate log and XML BEP outputs authorize sibling test.outputs."""
        summary = self.mod.summarize_bep(
            _runfile("tools/tests/python/fixtures/bep_captured_bazelw_wrapper_fresh.ndjson")
        )

        self.assertEqual(1, summary["test_result_events"])
        self.assertEqual(["//tools/tests/python:bazelw_wrapper_test"], summary["labels"])
        self.assertEqual(2, summary["uploadable_outputs"])
        self.assertEqual(0, summary["cached_outputs"])
        self.assertEqual(0, summary["remote_only_outputs"])
        self.assertEqual({"test.outputs": 2}, summary["outputs_by_name"])

    def test_summarize_bep_counts_http_and_opaque_remote_artifacts(self) -> None:
        """Validate HTTP and opaque CAS artifacts count as remote-only outputs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bep = root / "remote-artifacts.bep.json"
            events = [
                {
                    "id": {"testResult": {"label": "//pkg:http", "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "testActionOutput": [
                            {
                                "name": "outputs.zip",
                                "uri": "https://user:pass@example.test/outputs.zip?sig=secret#fragment",
                                "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "http", "test.outputs"],
                            }
                        ]
                    },
                },
                {
                    "id": {"test_result": {"label": "//pkg:cas", "run": 1, "shard": 1, "attempt": 1}},
                    "test_result": {
                        "test_action_output": [
                            {"name": "outputs.zip", "uri": "blobs/deadbeef/123"}
                        ]
                    },
                },
            ]
            bep.write_text(complete_bep_json("\n".join(json.dumps(event) for event in events) + "\n", invocation=str(bep)), encoding="utf-8")

            summary = self.mod.summarize_bep(bep)

        self.assertEqual(2, summary["test_result_events"])
        self.assertEqual(["//pkg:cas", "//pkg:http"], summary["labels"])
        self.assertEqual(2, summary["uploadable_outputs"])
        self.assertEqual(0, summary["cached_outputs"])
        self.assertEqual(2, summary["remote_only_outputs"])
        self.assertEqual({"outputs.zip": 2}, summary["outputs_by_name"])

    def test_redact_json_scrubs_secret_like_keys(self) -> None:
        """Validate support bundle redaction scrubs secrets, URLs, and local paths."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace_root = Path(tmp) / "repo"
            data = {
                "DD_API_KEY": "abc",
                "safe": "value",
                "nested": {"token": "secret", "path": str(workspace_root / "file.txt")},
                "url": "https://user:pass@example.test/outputs.zip?sig=secret#fragment",
                "message": "remote bytestream://remote-cas/blobs/deadbeef/123?token=secret",
                "flags": [
                    "--test_env=DD_API_KEY=abc",
                    "--repo_env=TOKEN=secret",
                    "--test_env=DD_AUTHORIZATION=Bearer abc",
                    "SAFE=value",
                ],
            }
            redacted = self.mod.redact_json(
                data,
                workspace_root=workspace_root,
                output_base=None,
                tmp_root=None,
            )
        self.assertEqual("<redacted>", redacted["DD_API_KEY"])
        self.assertEqual("<redacted>", redacted["nested"]["token"])
        self.assertEqual(str(Path("<workspace>") / "file.txt"), redacted["nested"]["path"])
        self.assertEqual("https://example.test/outputs.zip", redacted["url"])
        self.assertIn("token=<redacted>", redacted["message"])
        self.assertEqual(
            [
                "--test_env=DD_API_KEY=<redacted>",
                "--repo_env=TOKEN=<redacted>",
                "--test_env=DD_AUTHORIZATION=<redacted>",
                "SAFE=value",
            ],
            redacted["flags"],
        )
        self.assertEqual("value", redacted["safe"])
        rendered = json.dumps(redacted, sort_keys=True)
        for sensitive in ("abc", "secret", "user", "pass", "fragment"):
            self.assertNotIn(sensitive, rendered)

    def test_bound_json_truncates_large_lists_and_strings(self) -> None:
        """Validate bounded JSON truncates oversized lists and strings."""
        bounded = self.mod.bound_json({
            "items": list(range(105)),
            "message": "x" * 20005,
        })

        self.assertEqual(101, len(bounded["items"]))
        self.assertEqual(
            {"truncated": True, "total_items": 105, "omitted_items": 5},
            bounded["items"][-1],
        )
        self.assertTrue(bounded["message"].endswith("...<truncated 5 chars>"))


class TestOptimizationDoctorTests(unittest.TestCase):
    """Test case group covering TestOptimizationDoctor behaviors."""

    @classmethod
    def setUpClass(cls) -> None:
        """Load the doctor module once for focused unit tests."""
        cls.mod = _load_module(
            "test_optimization_doctor_mod",
            "tools/core/test_optimization_doctor.py",
        )

    @staticmethod
    def _write_doctor_output(root: Path, selection: str, target: str = "//pkg:target") -> Path:
        """Create a minimal Test Optimization output tree for doctor tests."""
        output = root / "pkg" / "target" / "test.outputs"
        payload_dir = output / "payloads" / "tests"
        payload_dir.mkdir(parents=True)
        (payload_dir / "span_events_1.json").write_text('{"events":[{"type":"test","content":{}}]}', encoding="utf-8")
        (output / "bazel_target_metadata.json").write_text(
            json.dumps({
                "bazel.target": target,
                "bazel.go.payload_selection": selection,
            }),
            encoding="utf-8",
        )
        return output

    def test_diagnostic_payload_counts_bucket_by_payload_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pkg" / "target" / "test.outputs"
            for relative in ("tests/a.json", "tests/nested/b.json", "coverage/c.json", "telemetry/t.json",
                             "other/o.json", "x.json"):
                (output / "payloads" / relative).parent.mkdir(parents=True, exist_ok=True)
                (output / "payloads" / relative).write_text("{}", encoding="utf-8")
            with self.mod._cached_filesystem():
                counts = self.mod._diagnostic_payload_counts(output)
            self.assertEqual({"json": 6, "msgpack": 0, "tests": 2, "coverage": 1, "telemetry": 1}, counts)

    def test_local_output_keys_are_relative_to_the_testlogs_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            testlogs = Path(tmp).resolve() / "bazel-testlogs"
            retry = testlogs / "pkg" / "t" / "test_attempts" / "attempt_1.outputs"
            other = Path(tmp).resolve() / "elsewhere" / "testlogs" / "pkg" / "o" / "test.outputs"
            for directory in (testlogs / "pkg" / "t" / "test.outputs", retry, other):
                directory.mkdir(parents=True)
            with self.mod._cached_filesystem():
                keys = [self.mod._local_test_output_key(path, testlogs_dir=testlogs)
                        for path in (testlogs / "pkg" / "t" / "test.outputs", retry, other, testlogs)]
            self.assertEqual(["pkg/t/test.outputs", "pkg/t/test_attempts/attempt_1.outputs/test.outputs",
                              "pkg/o/test.outputs", ""], keys)

    def test_output_listing_finds_what_rglob_finds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "pkg" / "target" / "test.outputs"
            payloads = output / "payloads"
            for relative in ("tests/a.json", "tests/nested/b.json", "coverage/c.msgpack", "x/d.msgpack.gz",
                             "tests/notes.txt", "nested/bazel_target_metadata.json"):
                (payloads / relative).parent.mkdir(parents=True, exist_ok=True)
                (payloads / relative).write_text("{}", encoding="utf-8")
            (payloads / "tests" / "directory.json").mkdir()
            (output / "bazel_target_metadata.json").write_text("{}", encoding="utf-8")
            outside = root / "outside"
            (outside / "inner").mkdir(parents=True)
            (outside / "linked.json").write_text("{}", encoding="utf-8")
            (outside / "inner" / "hidden.json").write_text("{}", encoding="utf-8")
            (outside / "inner" / "bazel_target_metadata.json").write_text("{}", encoding="utf-8")
            try:
                (payloads / "tests" / "link.json").symlink_to(outside / "linked.json")
                (payloads / "linked_dir").symlink_to(outside / "inner", target_is_directory=True)
                (payloads / "tests" / "dangling.json").symlink_to(root / "missing.json")
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            self.assertEqual(sorted(p for p in payloads.rglob("*.json") if p.is_file()), self.mod._payload_files(output))
            self.assertEqual(
                sorted(p for pattern in ("*.msgpack", "*.msgpack.gz") for p in payloads.rglob(pattern) if p.is_file()),
                self.mod._msgpack_payload_files(output),
            )
            self.assertEqual(sorted(p for p in output.rglob("bazel_target_metadata.json") if p.is_file()),
                             self.mod._metadata_files(output))
            self.assertIn(payloads / "tests" / "link.json", self.mod._payload_files(output))
            self.assertNotIn(payloads / "linked_dir" / "hidden.json", self.mod._payload_files(output))

    def test_a_broken_sidecar_still_fails_after_the_report_reads_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / "bazel_target_metadata.json"
            sidecar.write_text("{broken", encoding="utf-8")
            with self.mod._cached_filesystem():
                self.assertIsNone(self.mod._report_metadata(sidecar))
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    self.mod._load_metadata(sidecar)

    def _inspection(self, report: dict, returncode: int = 0, stderr: str = ""):
        """Replace the ddtest inspection with a fixed report."""
        def run(command, **kwargs):
            self.assertEqual(["instrument", "bazel", "inspect"], command[1:])
            return subprocess.CompletedProcess(command, returncode, json.dumps(report), stderr)
        return mock.patch.object(self.mod.subprocess, "run", run)

    def test_ddtest_inspection_supplies_listings_facts_and_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pkg" / "target" / "test.outputs"
            tests = output / "payloads" / "tests"
            tests.mkdir(parents=True)
            # The files disagree with the report, which the doctor must use.
            (tests / "a.json").write_text('{"events": []}', encoding="utf-8")
            (tests / "broken.json").write_text("{", encoding="utf-8")
            (output / "bazel_target_metadata.json").write_text("{}", encoding="utf-8")
            report = {"schema_version": 1, "outputs": [{
                "path": str(output),
                "json_payloads": [
                    {"path": "payloads/tests/broken.json", "decoded": False, "test_events": 0, "empty_session": False},
                    {"path": "payloads/tests/a.json", "decoded": True, "test_events": 3, "empty_session": False},
                ],
                "msgpack_payloads": [],
                "metadata": [{"path": "bazel_target_metadata.json", "document": {"bazel.target": "//pkg:target"}}],
            }]}
            with self.mod._cached_filesystem(), self._inspection(report):
                self.mod._run_cache.inspector = Path("ddtest")
                self.mod._inspect_outputs([output])
                self.assertEqual([tests / "a.json", tests / "broken.json"], self.mod._payload_files(output))
                self.assertEqual((3, False), self.mod._payload_test_facts(tests / "a.json"))
                self.assertEqual({"bazel.target": "//pkg:target"}, self.mod._load_metadata(output / "bazel_target_metadata.json"))
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                    self.mod._payload_test_facts(tests / "broken.json")
                self.assertIn("invalid JSON in", stderr.getvalue())

    def test_a_failed_ddtest_inspection_warns_and_reads_the_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "test.outputs"
            (output / "payloads" / "tests").mkdir(parents=True)
            (output / "payloads" / "tests" / "a.json").write_text('{"events": [{"type": "test", "content": {}}]}', encoding="utf-8")
            stderr = io.StringIO()
            with self.mod._cached_filesystem(), self._inspection({}, returncode=1, stderr="no such command"), \
                    contextlib.redirect_stderr(stderr):
                self.mod._run_cache.inspector = Path("ddtest")
                self.mod._inspect_outputs([output])
                self.assertIsNone(self.mod._run_cache.inspector)
                self.assertEqual((1, False), self.mod._payload_test_facts(output / "payloads" / "tests" / "a.json"))
            self.assertIn("ddtest could not inspect the outputs (no such command)", stderr.getvalue())

    def _recording_inspection(self, calls: list, discoveries: list | None = None):
        """Answer ddtest inspections from the requested outputs, recording each request.

        Discoveries of target roots are answered as the doctor finds them
        itself, and recorded in discoveries.
        """
        def run(command, **kwargs):
            request = json.loads(kwargs["input"])
            if command[1:] == ["instrument", "bazel", "validate"]:
                # Leave the validation to the doctor, which then uses the other commands.
                result = {"status": "fallback", "exit_code": 0, "reason": "test", "stdout": "", "stderr": ""}
                return subprocess.CompletedProcess(command, 0, json.dumps(result), "")
            if command[1:] == ["instrument", "bazel", "freshness"]:
                # Leave the BEP to the doctor's own parser.
                return subprocess.CompletedProcess(command, 0, json.dumps({"schema_version": 1, "status": "fallback"}), "")
            if command[1:] == ["instrument", "bazel", "discover"]:
                roots = request["target_roots"]
                if discoveries is not None:
                    discoveries.append(roots)
                targets = [{"root": root, "exists": Path(root).exists(),
                            "outputs": [str(path) for path in self.mod.find_test_output_directories(
                                Path(root), root_is_target=True)] if Path(root).exists() else []}
                           for root in roots]
                report = {"schema_version": 1, "outputs": [], "sources": [], "warnings": [], "targets": targets}
                return subprocess.CompletedProcess(command, 0, json.dumps(report), "")
            self.assertEqual(["instrument", "bazel", "inspect"], command[1:])
            outputs = request["outputs"]
            calls.append(outputs)
            entries = []
            for raw in outputs:
                output = Path(raw)
                entries.append({
                    "path": raw,
                    "json_payloads": [{"path": path.relative_to(output).as_posix(), "decoded": True,
                                       "test_events": 1, "empty_session": False}
                                      for path in sorted((output / "payloads").rglob("*.json"))],
                    "msgpack_payloads": [],
                    "metadata": [{"path": "bazel_target_metadata.json",
                                  "document": json.loads((output / "bazel_target_metadata.json").read_text(encoding="utf-8"))}],
                })
            report = {"schema_version": 1, "outputs": entries}
            return subprocess.CompletedProcess(command, 0, json.dumps(report), "")
        return mock.patch.object(self.mod.subprocess, "run", run)

    def test_discovered_outputs_are_inspected_with_ddtest(self) -> None:
        # Without expected targets, candidate discovery lists outputs before
        # the inspection; the listing must not stand in for it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._write_doctor_config(root, [])
            document = json.loads(config.read_text(encoding="utf-8"))
            (root / "ddtest").write_text("", encoding="utf-8")
            document["ddtest_path"] = str(root / "ddtest")
            config.write_text(json.dumps(document), encoding="utf-8")
            output = self._write_doctor_output(root, "module")
            calls: list = []
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                    self._recording_inspection(calls), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, self.mod.main(["--config", str(config), "--freshness-mode=disabled"]))
            self.assertEqual([[str(output)]], calls)
            self.assertNotIn("warning", stderr.getvalue())

    def test_strict_freshness_inspects_only_fresh_expected_outputs(self) -> None:
        # A cached target's outputs are never read, so ddtest must not inspect them.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            labels = ["//pkg:cached", "//pkg:fresh"]
            config = self._write_doctor_config(root, labels)
            document = json.loads(config.read_text(encoding="utf-8"))
            (root / "ddtest").write_text("", encoding="utf-8")
            document["ddtest_path"] = str(root / "ddtest")
            config.write_text(json.dumps(document), encoding="utf-8")
            outputs = {}
            for label in labels:
                name = label.split(":")[1]
                output = root / "pkg" / name / "test.outputs"
                (output / "payloads" / "tests").mkdir(parents=True)
                (output / "payloads" / "tests" / "span_events_1.json").write_text(
                    '{"events":[{"type":"test","content":{}}]}', encoding="utf-8")
                (output / "bazel_target_metadata.json").write_text(
                    json.dumps({"bazel.target": label, "bazel.go.payload_selection": "module"}), encoding="utf-8")
                outputs[name] = output
            bep = root / "bep.json"
            self._write_bep(bep, [
                self._bep_test_result("//pkg:cached", "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/cached/test.outputs",
                                      cached_remotely=True),
                self._bep_test_result("//pkg:fresh", "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/fresh/test.outputs"),
            ])
            calls: list = []
            stderr, stdout = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                    self._recording_inspection(calls), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
                self.assertEqual(0, self.mod.main(["--config", str(config), f"--bep-json={bep}",
                                                   "--freshness-source=bep", "--freshness-mode=required"]),
                                 stderr.getvalue())
            self.assertEqual([[str(outputs["fresh"])]], calls)
            self.assertIn("validated 1 test output", stdout.getvalue() + stderr.getvalue())
            self.assertNotIn("warning", stderr.getvalue())

    def _strict_doctor_run(self, statuses: dict[str, str], *, expected: bool = True, selection: str = "module",
                           sidecars: bool = True, require_metadata: bool = True) -> tuple[int, str]:
        """Run the doctor under a required BEP; only //pkg:a wrote test payloads.

        The other targets' sidecars declare selection, or are left out without
        sidecars, which also leaves their test.outputs empty.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._write_doctor_config(root, [f"//pkg:{name}" for name in statuses] if expected else [])
            if not require_metadata:
                document = json.loads(config.read_text(encoding="utf-8"))
                document["require_bazel_metadata"] = False
                config.write_text(json.dumps(document), encoding="utf-8")
            events = []
            for name, status in statuses.items():
                output = root / "pkg" / name / "test.outputs"
                output.mkdir(parents=True)
                if name == "a":
                    (output / "payloads" / "tests").mkdir(parents=True)
                    (output / "payloads" / "tests" / "span_events_1.json").write_text(
                        '{"events":[{"type":"test","content":{}}]}', encoding="utf-8")
                if name == "a" or sidecars:
                    (output / "bazel_target_metadata.json").write_text(json.dumps(
                        {"bazel.target": f"//pkg:{name}", "bazel.go.payload_selection": "module" if name == "a" else selection}),
                        encoding="utf-8")
                event = self._bep_test_result(
                    f"//pkg:{name}", f"file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/{name}/test.outputs")
                event["testResult"]["status"] = status
                events.append(event)
            bep = root / "bep.json"
            self._write_bep(bep, events)
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                    contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                try:
                    rc = self.mod.main(["--config", str(config), f"--bep-json={bep}",
                                        "--freshness-source=bep", "--freshness-mode=required"])
                except SystemExit as exit_:
                    rc = exit_.code
            return rc, stderr.getvalue()

    def test_strict_freshness_warns_on_a_failed_shard_without_payloads(self) -> None:
        # A test that times out writes no payloads; that is its outcome, so
        # under a required BEP, as without one, the doctor warns.
        rc, stderr = self._strict_doctor_run({"a": "PASSED", "b": "TIMEOUT"})
        self.assertEqual(0, rc, stderr)
        self.assertIn("warning: failed shard produced no test-result evidence: //pkg:b configuration=", stderr)
        self.assertIn("; its test process wrote no Test Optimization results", stderr)

    def test_strict_freshness_fails_a_passed_shard_without_payloads(self) -> None:
        rc, stderr = self._strict_doctor_run({"a": "PASSED", "b": "PASSED"})
        self.assertEqual(1, rc, stderr)
        self.assertIn("fresh shard produced no test-result evidence: //pkg:b configuration=", stderr)

    def test_strict_freshness_checks_the_sidecar_of_a_failed_shard_without_payloads(self) -> None:
        """A payload-less output's sidecar goes through the metadata checks, with and without expected targets."""
        for expected in (True, False):
            with self.subTest(expected=expected):
                rc, stderr = self._strict_doctor_run({"a": "PASSED", "b": "TIMEOUT"}, expected=expected,
                                                     selection="full_bundle_no_match")
                self.assertEqual(1, rc, stderr)
                self.assertIn("bazel.go.payload_selection='full_bundle_no_match'", stderr)

    def test_strict_freshness_warns_on_an_empty_failed_shard_with_optional_metadata(self) -> None:
        rc, stderr = self._strict_doctor_run({"a": "PASSED", "b": "TIMEOUT"}, sidecars=False, require_metadata=False)
        self.assertEqual(0, rc, stderr)
        self.assertIn("warning: failed shard produced no test-result evidence: //pkg:b configuration=", stderr)

    def _expected_targets_fixture(self, root: Path, labels: list[str]) -> Path:
        """A doctor config with ddtest that expects labels, each with one output."""
        config = self._write_doctor_config(root, labels)
        document = json.loads(config.read_text(encoding="utf-8"))
        (root / "ddtest").write_text("", encoding="utf-8")
        document["ddtest_path"] = str(root / "ddtest")
        config.write_text(json.dumps(document), encoding="utf-8")
        for label in labels:
            if label.endswith(":missing"):
                continue
            output = root / "pkg" / label.split(":")[1] / "test.outputs"
            (output / "payloads" / "tests").mkdir(parents=True)
            (output / "payloads" / "tests" / "span_events_1.json").write_text(
                '{"events":[{"type":"test","content":{}}]}', encoding="utf-8")
            (output / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.target": label, "bazel.go.payload_selection": "module"}), encoding="utf-8")
        return config

    def test_expected_target_outputs_come_from_one_ddtest_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._expected_targets_fixture(root, ["//pkg:a", "//pkg:b"])
            calls: list = []
            discoveries: list = []
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                    self._recording_inspection(calls, discoveries), contextlib.redirect_stderr(stderr), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, self.mod.main(["--config", str(config), "--freshness-mode=disabled"]), stderr.getvalue())
            self.assertEqual([[str(root / "pkg" / "a"), str(root / "pkg" / "b")]], discoveries)
            self.assertEqual([[str(root / "pkg" / name / "test.outputs") for name in ("a", "b")]], calls)
            self.assertNotIn("warning", stderr.getvalue())

    def test_a_missing_optional_bep_keeps_expected_outputs_local(self) -> None:
        """With optional freshness, a missing BEP falls back to local validation, ignoring the other BEP's roots."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._expected_targets_fixture(root, ["//pkg:a"])
            # The other BEP's root for //pkg:a still exists, without the output.
            transitioned = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            (transitioned / "pkg" / "a").mkdir(parents=True)
            bep = root / "bep.json"
            self._write_bep(bep, [self._bep_test_result("//pkg:a", (transitioned / "pkg" / "a" / "test.outputs").as_uri())])
            calls: list = []
            stderr, stdout = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                    self._recording_inspection(calls), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
                rc = self.mod.main(["--config", str(config), f"--bep-json={bep}", f"--bep-json={root / 'missing.json'}",
                                    "--freshness-source=bep", "--freshness-mode=optional"])
            self.assertEqual(0, rc, stderr.getvalue())
            self.assertIn("validated 1 test output", stdout.getvalue() + stderr.getvalue())

    @staticmethod
    def _write_bep_root_output(output: Path, label: str) -> None:
        (output / "payloads" / "tests").mkdir(parents=True)
        (output / "payloads" / "tests" / "span_events_1.json").write_text(
            '{"events":[{"type":"test","content":{}}]}', encoding="utf-8")
        (output / "bazel_target_metadata.json").write_text(
            json.dumps({"bazel.target": label, "bazel.go.payload_selection": "module"}), encoding="utf-8")

    def _run_doctor_main(self, root: Path, arguments: list[str], environment: dict[str, str]) -> tuple[int, str]:
        stderr, stdout = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), **environment}), \
                contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            try:
                rc = self.mod.main(arguments)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return rc, stdout.getvalue() + stderr.getvalue()

    def test_discovery_mode_needs_no_bazel_testlogs_when_the_bep_has_roots(self) -> None:
        """Without expected targets or bazel-testlogs, the doctor finds outputs under the BEP's roots."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._write_doctor_config(root, [])
            output = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs" / "pkg" / "a" / "test.outputs"
            self._write_bep_root_output(output, "//pkg:a")
            bep = root / "bep.json"
            self._write_bep(bep, [self._bep_test_result("//pkg:a", output.as_uri())])
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TESTLOGS_DIR", None)
                rc, logs = self._run_doctor_main(root, ["--config", str(config), f"--bep-json={bep}",
                                                        "--freshness-source=bep", "--freshness-mode=required"], {})
            self.assertEqual(0, rc, logs)
            self.assertIn("validated 1 test output", logs)

    def test_bep_roots_apply_only_when_freshness_accepts_the_bep(self) -> None:
        """Freshness disabled, or an optional BEP it rejects, keeps validation on bazel-testlogs."""
        for mode, broken in (("disabled", False), ("optional", True)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                config = self._write_doctor_config(root, ["//pkg:a"])
                self._write_bep_root_output(root / "pkg" / "a" / "test.outputs", "//pkg:a")
                # The BEP's root for //pkg:a exists without the output.
                transitioned = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
                (transitioned / "pkg" / "a").mkdir(parents=True)
                bep = root / "bep.json"
                self._write_bep(bep, [self._bep_test_result("//pkg:a", (transitioned / "pkg" / "a" / "test.outputs").as_uri())])
                if broken:
                    bep.write_text(bep.read_text(encoding="utf-8") + "{broken\n", encoding="utf-8")
                rc, logs = self._run_doctor_main(root, ["--config", str(config), f"--bep-json={bep}",
                                                        "--freshness-source=bep", f"--freshness-mode={mode}"],
                                                 {"TESTLOGS_DIR": str(root)})
                self.assertEqual(0, rc, logs)
                self.assertIn("validated 1 test output", logs)

    def test_expected_target_outputs_are_bound_to_the_run_that_wrote_them(self) -> None:
        """A stale copy of one run's output in another run's root is not fresh evidence."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._write_doctor_config(root, ["//pkg:a"])
            top = root / "bazel-out" / "k8-fastbuild" / "testlogs"
            transitioned = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            top.mkdir(parents=True)
            sharded = transitioned / "pkg" / "a" / "shard_1_of_2" / "test.outputs"
            self._write_bep_root_output(sharded, "//pkg:a")
            # The unsharded run wrote under bazel-testlogs, where its output is
            # missing; an earlier copy remains under the sharded run's root.
            self._write_bep_root_output(transitioned / "pkg" / "a" / "test.outputs", "//pkg:a")
            shard_result = self._bep_test_result("//pkg:a", sharded.as_uri())
            plain_result = self._bep_test_result("//pkg:a", (top / "pkg" / "a" / "test.outputs").as_uri())
            plain_result["id"]["testResult"]["run"] = 2
            bep = root / "bep.json"
            self._write_bep(bep, [shard_result, plain_result])
            rc, logs = self._run_doctor_main(root, ["--config", str(config), f"--bep-json={bep}",
                                                    "--freshness-source=bep", "--freshness-mode=required"],
                                             {"TESTLOGS_DIR": str(top)})
            self.assertNotEqual(0, rc, logs)
            self.assertIn("fresh shard produced no test-result evidence: //pkg:a", logs)

    def test_expected_outputs_whose_bep_root_is_missing_come_from_bazel_testlogs(self) -> None:
        """A run whose root is not on this machine keeps its output under bazel-testlogs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._write_doctor_config(root, ["//pkg:a"])
            top = root / "bazel-out" / "k8-fastbuild" / "testlogs"
            transitioned = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            sharded = transitioned / "pkg" / "a" / "shard_1_of_2" / "test.outputs"
            self._write_bep_root_output(sharded, "//pkg:a")
            self._write_bep_root_output(top / "pkg" / "a" / "test.outputs", "//pkg:a")
            shard_result = self._bep_test_result("//pkg:a", sharded.as_uri())
            # The unsharded run's root is not on this machine.
            elsewhere = root / "bazel-out" / "k8-fastbuild-ST-ffff" / "testlogs" / "pkg" / "a" / "test.outputs"
            plain_result = self._bep_test_result("//pkg:a", elsewhere.as_uri())
            plain_result["id"]["testResult"]["run"] = 2
            bep = root / "bep.json"
            self._write_bep(bep, [shard_result, plain_result])
            rc, logs = self._run_doctor_main(root, ["--config", str(config), f"--bep-json={bep}",
                                                    "--freshness-source=bep", "--freshness-mode=required"],
                                             {"TESTLOGS_DIR": str(top)})
            self.assertEqual(0, rc, logs)
            self.assertIn("validated 2 test output", logs)

    def test_a_package_named_testlogs_keeps_its_bep_root_binding(self) -> None:
        """//pkg/testlogs:target binds its key with the package, so the stale local copy is left out."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._write_doctor_config(root, ["//pkg/testlogs:target"])
            top = root / "bazel-out" / "k8-fastbuild" / "testlogs"
            transitioned = root / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            fresh = transitioned / "pkg" / "testlogs" / "target" / "test.outputs"
            self._write_bep_root_output(fresh, "//pkg/testlogs:target")
            # An earlier run's copy, with a payload selection the config forbids.
            stale = top / "pkg" / "testlogs" / "target" / "test.outputs"
            self._write_bep_root_output(stale, "//pkg/testlogs:target")
            (stale / "bazel_target_metadata.json").write_text(json.dumps(
                {"bazel.target": "//pkg/testlogs:target", "bazel.go.payload_selection": "full_bundle_no_match"}),
                encoding="utf-8")
            bep = root / "bep.json"
            self._write_bep(bep, [self._bep_test_result("//pkg/testlogs:target", fresh.as_uri())])
            rc, logs = self._run_doctor_main(root, ["--config", str(config), f"--bep-json={bep}",
                                                    "--freshness-source=bep", "--freshness-mode=required"],
                                             {"TESTLOGS_DIR": str(top)})
            self.assertEqual(0, rc, logs)
            self.assertIn("validated 1 test output", logs)

    def test_a_package_named_testlogs_under_bazel_testlogs_has_fresh_evidence(self) -> None:
        """//pkg/testlogs:target under the local testlogs root keeps its package in the evidence key."""
        for copied in (False, True):
            with self.subTest(copied=copied):
                self._validate_a_package_named_testlogs(copied)

    def _validate_a_package_named_testlogs(self, copied: bool) -> None:
        """Outputs where the BEP names them, or copied to a custom root the BEP never names."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._write_doctor_config(root, ["//pkg/testlogs:target"])
            top = root / "bazel-out" / "k8-fastbuild" / "testlogs"
            reported = top / "pkg" / "testlogs" / "target" / "test.outputs"
            if copied:
                top = root / "copy" / "testlogs"
            output = top / "pkg" / "testlogs" / "target" / "test.outputs"
            self._write_bep_root_output(output, "//pkg/testlogs:target")
            bep = root / "bep.json"
            self._write_bep(bep, [self._bep_test_result("//pkg/testlogs:target", reported.as_uri())])
            rc, logs = self._run_doctor_main(root, ["--config", str(config), f"--bep-json={bep}",
                                                    "--freshness-source=bep", "--freshness-mode=required"],
                                             {"TESTLOGS_DIR": str(top)})
            self.assertEqual(0, rc, logs)
            self.assertIn("validated 1 test output", logs)

    def test_a_failed_ddtest_discovery_warns_and_finds_the_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = self._expected_targets_fixture(root, ["//pkg:a"])
            calls: list = []
            recorded = self._recording_inspection(calls).new

            def run(command, **kwargs):
                if command[1:] == ["instrument", "bazel", "discover"]:
                    return subprocess.CompletedProcess(command, 2, "", "unknown field target_roots")
                return recorded(command, **kwargs)
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                    mock.patch.object(self.mod.subprocess, "run", run), contextlib.redirect_stderr(stderr), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, self.mod.main(["--config", str(config), "--freshness-mode=disabled"]), stderr.getvalue())
            self.assertIn("ddtest could not find the expected targets' outputs (unknown field target_roots)",
                          stderr.getvalue())
            self.assertEqual([[str(root / "pkg" / "a" / "test.outputs")]], calls)

    def test_a_missing_expected_target_fails_as_without_ddtest(self) -> None:
        messages = []
        for with_ddtest in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                config = self._expected_targets_fixture(root, ["//pkg:a", "//pkg:missing"])
                if not with_ddtest:
                    document = json.loads(config.read_text(encoding="utf-8"))
                    del document["ddtest_path"]
                    config.write_text(json.dumps(document), encoding="utf-8")
                stderr = io.StringIO()
                with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                        self._recording_inspection([]), contextlib.redirect_stderr(stderr), \
                        contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    self.mod.main(["--config", str(config), "--freshness-mode=disabled"])
                messages.append([line.replace(str(root), "<root>") for line in stderr.getvalue().splitlines()
                                 if "expected target" in line])
        self.assertIn("expected target output root not found for //pkg:missing", messages[0][0])
        self.assertEqual(messages[0], messages[1])

    def test_ddtest_is_found_below_an_inferred_execroot(self) -> None:
        # Windows bazel run can start the doctor without runfiles variables;
        # ddtest's execroot-relative path needs the inferred execroot.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            execroot = root / "output_base" / "execroot" / "_main"
            ddtest = execroot / "external" / "+ddtest+topt_ddtest" / "ddtest"
            ddtest.parent.mkdir(parents=True)
            ddtest.write_text("", encoding="utf-8")
            (execroot / "bazel-out" / "bin").mkdir(parents=True)
            config = self._write_doctor_config(execroot / "bazel-out" / "bin", [])
            document = json.loads(config.read_text(encoding="utf-8"))
            document["ddtest_path"] = "external/+ddtest+topt_ddtest/ddtest"
            config.write_text(json.dumps(document), encoding="utf-8")
            testlogs = root / "testlogs"
            self._write_doctor_output(testlogs, "module")
            environment = {key: value for key, value in os.environ.items()
                           if key not in {"RUNFILES_DIR", "RUNFILES_MANIFEST_FILE", "DD_TEST_OPTIMIZATION_DOCTOR_EXECROOT"}}
            environment.update({"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(testlogs)})
            calls: list = []
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(self.mod, "_runfiles_roots", return_value=[]), \
                    self._recording_inspection(calls), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, self.mod.main(["--config", str(config), "--freshness-mode=disabled"]))
            self.assertEqual(1, len(calls), stderr.getvalue())
            self.assertNotIn("missing from the doctor's runfiles", stderr.getvalue())

    def test_a_missing_ddtest_warns_and_validates_without_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write_doctor_config(root, [])
            document = json.loads(config.read_text(encoding="utf-8"))
            document["ddtest_path"] = str(root / "missing-ddtest")
            config.write_text(json.dumps(document), encoding="utf-8")
            self._write_doctor_output(root, "module")
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}), \
                    contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, self.mod.main(["--config", str(config), "--freshness-mode=disabled"]))
            self.assertIn("ddtest is missing from the doctor's runfiles", stderr.getvalue())

    @staticmethod
    def _write_doctor_config(root: Path, expected_targets: list[str]) -> Path:
        """Create a minimal doctor config for runtime main() tests."""
        config = {
            "context_manifest_path": "",
            "context_manifest_short_path": "",
            "forbid_dd_git_test_env": False,
            "require_git_metadata": False,
            "expected_targets": expected_targets,
            "expected_targets_file_path": "",
            "expected_targets_file_short_path": "",
            "require_json_payloads": True,
            "require_bazel_metadata": True,
            "forbid_full_bundle_no_match": True,
            "forbid_msgpack_payloads": True,
            "allowed_payload_selections": ["module"],
            "expected_payload_selection_by_target": {},
        }
        config_path = root / "doctor.config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        return config_path

    def test_doctor_runtime_target_file_reaches_full_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write_doctor_config(root, [])
            self._write_doctor_output(root, "module", "//pkg:target")
            targets = root / "targets space λ.json"
            targets.write_text('{"schema_version":1,"targets":["//pkg:target"]}')
            report = root / "report.json"
            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": str(root)}):
                rc = self.mod.main(["--config", str(config),
                    "--expected-targets-file", str(targets),
                    "--freshness-mode=disabled", "--report-json", str(report)])
            self.assertEqual(0, rc)
            self.assertEqual(["//pkg:target"], json.loads(report.read_text())["targets"]["expected"])

    def test_resolve_expected_targets_from_generated_file(self) -> None:
        """Validate dynamic target files are strict, sorted, and selected."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_doctor_config(root, [])
            targets_path = root / "expected_targets.json"
            targets_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "targets": ["//pkg:a_test", "//pkg:b_test"],
                }),
                encoding="utf-8",
            )
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["expected_targets_file_path"] = str(targets_path)

            targets, source = self.mod._resolve_expected_targets(config, config_path)

        self.assertEqual(["//pkg:a_test", "//pkg:b_test"], targets)
        self.assertEqual("file", source)

    def test_resolve_expected_targets_rejects_static_file_mismatch(self) -> None:
        """Validate two configured sources cannot silently disagree."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_doctor_config(root, ["//pkg:a_test"])
            targets_path = root / "expected_targets.json"
            targets_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "targets": ["//pkg:b_test"],
                }),
                encoding="utf-8",
            )
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["expected_targets_file_path"] = str(targets_path)

            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._resolve_expected_targets(config, config_path)
            self.assertIn("different target sets", stderr.getvalue())

    def test_runtime_expected_targets_are_sorted_and_must_match_configured_inputs(self) -> None:
        """Validate runtime target selection is exact, deterministic, and fail closed."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_doctor_config(root, ["//pkg:a_test", "//pkg:b_test"])
            config = json.loads(config_path.read_text(encoding="utf-8"))

            targets, source = self.mod._resolve_expected_targets(
                config,
                config_path,
                ["//pkg:b_test", "//pkg:a_test"],
                True,
            )
            self.assertEqual(["//pkg:a_test", "//pkg:b_test"], targets)
            self.assertEqual("runtime_and_configured", source)

            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._resolve_expected_targets(
                    config,
                    config_path,
                    ["//pkg:a_test", "//pkg:a_test"],
                    True,
                )
            self.assertIn("duplicate target labels", stderr.getvalue())

            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._resolve_expected_targets(config, config_path, [], True)
            self.assertIn("requires at least one --expected-target", stderr.getvalue())

    def test_runtime_contexts_validate_and_sort_keyed_context_telemetry_pairs(self) -> None:
        """Validate runtime contexts preserve exact repo, service, and runtime identity."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entries = []
            for repo_name, service_name in (("repo-b", "service-b"), ("repo-a", "service-a")):
                repo_dir = root / repo_name
                repo_dir.mkdir()
                context_path = repo_dir / "context.json"
                context_path.write_text(
                    json.dumps({
                        "topt.sync.repository_name": repo_name,
                        "service.name": service_name,
                        "runtime.name": "go",
                    }),
                    encoding="utf-8",
                )
                (repo_dir / "telemetry_facts.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "service_name": service_name,
                        "runtime_name": "go",
                        "counts": [],
                        "distributions": [],
                    }),
                    encoding="utf-8",
                )
                entries.append(f"{repo_name}={context_path}")

            contexts = self.mod._load_runtime_contexts(entries)
            self.assertEqual(["repo-a", "repo-b"], [repo for repo, _ in contexts])

            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._load_runtime_contexts([entries[0], entries[0]])
            self.assertIn("duplicate --context-entry repository", stderr.getvalue())

            context_path = contexts[0][1]
            context_doc = json.loads(context_path.read_text(encoding="utf-8"))
            context_doc["topt.sync.repository_name"] = "other-repo"
            context_path.write_text(json.dumps(context_doc), encoding="utf-8")
            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._load_runtime_contexts([f"repo-a={context_path}"])
            self.assertIn("repository mismatch", stderr.getvalue())

    def test_expected_targets_file_rejects_duplicates_and_invalid_labels(self) -> None:
        """Validate generated target input cannot weaken local exactness."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            duplicate_path = root / "duplicates.json"
            duplicate_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "targets": ["//pkg:a_test", "//pkg:a_test"],
                }),
                encoding="utf-8",
            )
            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._load_expected_targets_file(duplicate_path)
            self.assertIn("duplicate target labels", stderr.getvalue())

            external_path = root / "external.json"
            external_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "targets": ["@other//pkg:a_test"],
                }),
                encoding="utf-8",
            )
            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._load_expected_targets_file(external_path)
            self.assertIn("does not support external labels", stderr.getvalue())

            invalid_labels = {
                "//pkg/../other:a_test": "unsupported package path",
                "//pkg:bad test": "whitespace or control characters",
                "//pkg:a_test:extra": "exactly one ':'",
            }
            for index, (label, message) in enumerate(invalid_labels.items()):
                invalid_path = root / f"invalid-{index}.json"
                invalid_path.write_text(
                    json.dumps({
                        "schema_version": 1,
                        "targets": [label],
                    }),
                    encoding="utf-8",
                )
                stderr = io.StringIO()
                with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                    self.mod._load_expected_targets_file(invalid_path)
                self.assertIn(message, stderr.getvalue())

            unsorted_path = root / "unsorted.json"
            unsorted_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "targets": ["//pkg:b_test", "//pkg:a_test"],
                }),
                encoding="utf-8",
            )
            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._load_expected_targets_file(unsorted_path)
            self.assertIn("targets must be sorted", stderr.getvalue())

    @staticmethod
    def _write_bep(path: Path, events: list[dict[str, object]]) -> None:
        """Write newline-delimited BEP JSON events."""
        path.write_text(
            complete_bep_json("".join(json.dumps(event) + "\n" for event in events), invocation=str(path)),
            encoding="utf-8",
        )

    @staticmethod
    def _write_outputs_zip(
        zip_path: Path,
        *,
        target: str = "//pkg:remote_only",
        payload_name: str = "span_events_1.json",
        payload_content: str = "{}",
    ) -> None:
        """Create a minimal Bazel outputs.zip carrier for staging tests."""
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr(f"payloads/tests/{payload_name}", payload_content)
            archive.writestr(
                "bazel_target_metadata.json",
                json.dumps({
                    "bazel.target": target,
                    "bazel.go.payload_selection": "module",
                }),
            )

    def _http_outputs_zip_freshness(self, root: Path, url: str, *, label: str = "//pkg:remote_only") -> object:
        """Create BEP freshness for one HTTP outputs.zip carrier."""
        bep = root / "freshness.bep.json"
        target = label.split(":")[-1]
        self._write_bep(
            bep,
            [
                {
                    "id": {"testResult": {"label": label, "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "status": "PASSED",
                        "testActionOutput": [
                            {
                                "name": "test.outputs",
                                "uri": url,
                                "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", target],
                            },
                        ],
                    },
                },
            ],
        )
        return self.mod._parse_bep_freshness([bep])

    @staticmethod
    def _bep_test_result(
        label: str,
        output: str | None,
        *,
        cached_locally: bool = False,
        cached_remotely: bool = False,
    ) -> dict[str, object]:
        """Return a minimal BEP TestResult event for doctor freshness tests."""
        event: dict[str, object] = {
            "id": {
                "testResult": {
                    "label": label,
                    "run": 1,
                    "shard": 1,
                    "attempt": 1,
                },
            },
            "testResult": {
                "testActionOutput": (
                    []
                    if output is None
                    else [
                        {
                            "name": "test.outputs",
                            "uri": output,
                        },
                    ]
                ),
                "status": "PASSED",
            },
        }
        result = event["testResult"]
        assert isinstance(result, dict)
        if cached_locally:
            result["cachedLocally"] = True
        if cached_remotely:
            result["executionInfo"] = {"cachedRemotely": True}
        return event

    @staticmethod
    def _bep_skipped_target(
        label: str,
        *,
        snake_case: bool = False,
        reason: str = "SKIPPED",
    ) -> dict[str, object]:
        """Return the target-completed event Bazel emits for a skipped target."""
        id_key = "target_completed" if snake_case else "targetCompleted"
        return {
            "id": {id_key: {"label": label, "configuration": {"id": "config"}}},
            "aborted": {
                "reason": reason,
                "description": f"Target {label} build was skipped.",
            },
        }

    def test_bep_freshness_reads_only_platform_skipped_target_events(self) -> None:
        """Treat Bazel's explicit SKIPPED reason as the platform-skip contract."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "skipped.ndjson"
            self._write_bep(
                bep,
                [
                    self._bep_skipped_target("//pkg:camel"),
                    self._bep_skipped_target("//pkg:snake", snake_case=True),
                    self._bep_skipped_target("//pkg:failed", reason="ANALYSIS_FAILURE"),
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({"//pkg:camel", "//pkg:snake"}, freshness.skipped_targets)

    def test_bep_freshness_rejects_target_reported_as_skipped_and_executed(self) -> None:
        """Reject overlapping BEPs that disagree about whether a target ran."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bep = root / "ambiguous.ndjson"
            self._write_bep(
                bep,
                [
                    self._bep_skipped_target("//pkg:target"),
                    self._bep_test_result(
                        "//pkg:target",
                        (root / "bazel-testlogs/pkg/target/test.outputs").as_uri(),
                    ),
                ],
            )

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual(frozenset({"//pkg:target"}), freshness.ambiguous_labels)

    def test_bep_freshness_rejects_cached_result_for_skipped_target_without_outputs(self) -> None:
        """Treat every cached TestResult as execution evidence, even without outputs."""
        for cache_kind in ("local", "remote"):
            with self.subTest(cache_kind=cache_kind), tempfile.TemporaryDirectory() as tmp:
                bep = Path(tmp) / "ambiguous.ndjson"
                self._write_bep(
                    bep,
                    [
                        self._bep_skipped_target("//pkg:target"),
                        self._bep_test_result(
                            "//pkg:target",
                            None,
                            cached_locally=cache_kind == "local",
                            cached_remotely=cache_kind == "remote",
                        ),
                    ],
                )

                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    freshness = self.mod._parse_bep_freshness([bep])

            self.assertEqual(frozenset({"//pkg:target"}), freshness.ambiguous_labels)

    def _remote_outputs_zip_freshness(self, root: Path, *, label: str = "//pkg:remote_only") -> object:
        """Create BEP freshness for one remote stageable outputs.zip carrier."""
        bep = root / "freshness.bep.json"
        self._write_bep(
            bep,
            [
                {
                    "id": {"testResult": {"label": label, "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "status": "PASSED",
                        "testActionOutput": [
                            {
                                "name": "test.outputs",
                                "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "remote_only"],
                            },
                        ],
                    },
                },
            ],
        )
        return self.mod._parse_bep_freshness([bep])

    @staticmethod
    def _write_python_downloader(path: Path, source: str) -> Path:
        """Create a small downloader executable that works on POSIX and Windows."""
        script = path.with_suffix(".py")
        script.write_text("#!/usr/bin/env python3\n" + source.lstrip(), encoding="utf-8")
        if os.name == "nt":
            launcher = path.with_suffix(".cmd")
            launcher.write_text(
                f'@echo off\r\n"{sys.executable}" "{script}" %*\r\nexit /b %ERRORLEVEL%\r\n',
                encoding="utf-8",
            )
            return launcher
        script.chmod(0o755)
        return script

    @staticmethod
    def _extract_single_quoted_block(text: str, variable_name: str) -> str:
        """Extract a single-quoted multiline shell variable body from a template."""
        match = re.search(rf"{re.escape(variable_name)}='\n(?P<body>.*?)\n[ \t]*'", text, re.S)
        if match is None:
            raise AssertionError(f"unable to locate {variable_name}")
        return match.group("body")

    @staticmethod
    def _extract_powershell_function_block(text: str, start: str, end: str) -> str:
        """Extract a contiguous PowerShell function block by marker strings."""
        start_index = text.index(start)
        end_index = text.index(end, start_index)
        return text[start_index:end_index]

    @staticmethod
    def _extract_text_block(text: str, start: str, end: str) -> str:
        """Extract a contiguous text block by marker strings."""
        start_index = text.index(start)
        end_index = text.index(end, start_index)
        return text[start_index:end_index]

    def _python_canonical_bep_output_key(self, output: object) -> str:
        """Return the Python runtime's canonical output key for one BEP output."""
        candidates = self.mod._bep_file_reference_candidates(output)
        for candidate in self.mod._bep_canonical_output_key_candidates(output, candidates):
            output_key = self.mod._bep_test_output_key(candidate)
            if output_key:
                return output_key
        return ""

    def test_python_canonical_bep_output_key_precedence_is_unconditional(self) -> None:
        """Validate canonical Python output-key precedence without jq/pwsh availability."""
        cases: list[tuple[str, object, str]] = [
            (
                "pathPrefix beats external carrier uri",
                {
                    "name": "test.outputs",
                    "uri": "file:///tmp/workspace/.topt/simulated-remote-artifacts/app/hello_test/test.outputs",
                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "app", "hello_test"],
                },
                "app/hello_test/test.outputs",
            ),
            (
                "path beats external carrier uri",
                {
                    "name": "test.outputs",
                    "uri": "file:///tmp/workspace/.topt/simulated-remote-artifacts/pkg/path_target/test.outputs",
                    "path": "bazel-out/k8-fastbuild/testlogs/pkg/path_target/test.outputs",
                },
                "pkg/path_target/test.outputs",
            ),
            (
                "arbitrary external carrier has no key",
                {
                    "name": "test.outputs",
                    "uri": "file:///tmp/copied/test.outputs",
                },
                "",
            ),
            (
                "bare carrier name has no key",
                {"name": "test.outputs"},
                "",
            ),
            (
                "opaque remote carrier without metadata has no key",
                {
                    "name": "test.outputs",
                    "uri": "bytestream://remote-cas/blobs/no-key/123",
                },
                "",
            ),
        ]

        for name, output, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(expected, self._python_canonical_bep_output_key(output))

    def _bash_jq_canonical_bep_output_keys(self, cases: list[dict[str, object]]) -> dict[str, str]:
        """Run Bash runtime jq functions against BEP output-key parity cases."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        key_defs = self._extract_single_quoted_block(bash_text, "bep_test_output_key_jq")
        remote_defs = self._extract_single_quoted_block(bash_text, "is_remote_only_bep_reference_jq")
        jq_program = key_defs + "\n" + remote_defs + r"""
def field($obj; $camel; $snake):
  ($obj[$camel] // $obj[$snake]);
def candidates($output):
  if ($output | type) == "string" then [$output]
  else
    ($output.name // "") as $name
    | (field($output; "pathPrefix"; "path_prefix") // []) as $path_prefix
    | [
        ($output.uri // ""),
        ($output.path // ""),
        $name,
        (if (($path_prefix | type) == "array" and ($name | type) == "string" and $name != "")
         then (($path_prefix + [$name]) | map(select(type == "string" and . != "")) | join("/"))
         else ""
         end)
      ]
  end
  | map(select(type == "string" and . != ""));
.[] as $case
| ($case.output) as $output
| (candidates($output)) as $raw_candidates
| ([
    bep_canonical_output_key_candidates($output; $raw_candidates)[]?
    | test_outputs_key
    | select(. != "")
  ] | .[0] // "") as $output_key
| [$case.name, $output_key]
| @tsv
"""
        result = subprocess.run(
            ["jq", "-r", jq_program],
            input=json.dumps(cases),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        return dict(line.split("\t", 1) for line in result.stdout.splitlines() if line)

    def _powershell_canonical_bep_output_keys(self, cases: list[dict[str, object]]) -> dict[str, str]:
        """Run PowerShell runtime functions against BEP output-key parity cases."""
        powershell_text = self._generated_powershell_runtime_text()
        script = "\n".join([
            "$ErrorActionPreference = 'Stop'",
            self._extract_powershell_function_block(
                powershell_text,
                "function Get-MapValue",
                "function Get-StringPropertyValue",
            ),
            self._extract_powershell_function_block(
                powershell_text,
                "function Get-BepTestOutputKey",
                "function Initialize-BepEligibility",
            ),
            r"""
$cases = [Console]::In.ReadToEnd() | ConvertFrom-Json
$rows = New-Object System.Collections.Generic.List[object]
foreach ($case in @($cases)) {
  $output = $case.output
  $rawCandidates = @(Get-BepFileReferenceCandidates $output)
  $outputKey = ""
  foreach ($candidate in @(Get-BepCanonicalOutputKeyCandidates $output $rawCandidates)) {
    $candidateKey = Get-BepTestOutputKey $candidate
    if (-not [string]::IsNullOrWhiteSpace($candidateKey)) {
      $outputKey = $candidateKey
      break
    }
  }
  $rows.Add([pscustomobject]@{ name = [string]$case.name; key = $outputKey }) | Out-Null
}
$rows | ConvertTo-Json -Compress
""",
        ])
        result = subprocess.run(
            ["pwsh", "-NoLogo", "-NoProfile", "-Command", script],
            input=json.dumps(cases),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        rows = json.loads(result.stdout or "[]")
        if isinstance(rows, dict):
            rows = [rows]
        return {str(row["name"]): str(row.get("key", "")) for row in rows}

    def _generated_powershell_runtime_text(self) -> str:
        """Return the rendered PowerShell uploader used by parity tests."""
        try:
            return _runfile("tools/tests/python/fixtures/generated_uploader/generated_uploader.ps1").read_text(
                encoding="utf-8"
            )
        except FileNotFoundError:
            if os.environ.get("TEST_SRCDIR"):
                raise
            return _render_uploader_runtime_template("tools/core/uploader_powershell_runtime.ps1.tpl")

    def test_parse_args_accepts_bep_freshness_flags(self) -> None:
        """Validate doctor accepts BEP freshness CLI flags passed through Bazel launchers."""
        args = self.mod._parse_args([
            "--config",
            "doctor.config.json",
            "--bep-json",
            ".topt/fresh.bep.json",
            "--freshness-source=bep",
            "--freshness-mode=required",
        ])

        self.assertEqual("doctor.config.json", args.config)
        self.assertEqual([".topt/fresh.bep.json"], args.bep_json)
        self.assertEqual("bep", args.freshness_source)
        self.assertEqual("required", args.freshness_mode)

    def test_parse_args_accepts_bep_artifact_resolution_flags(self) -> None:
        """Validate doctor accepts BEP artifact resolution flags."""
        args = self.mod._parse_args([
            "--config",
            "doctor.config.json",
            "--artifact-source=bep",
            "--remote-artifacts=download",
            "--artifact-staging-dir=.topt/custom-bep-artifacts",
            "--bep-artifact-downloader=/tmp/fetcher",
            "--bep-artifact-downloader-timeout-sec=1.5",
        ])

        self.assertEqual("bep", args.artifact_source)
        self.assertEqual("download", args.remote_artifacts)
        self.assertEqual(".topt/custom-bep-artifacts", args.artifact_staging_dir)
        self.assertEqual("/tmp/fetcher", args.bep_artifact_downloader)
        self.assertEqual(1.5, args.bep_artifact_downloader_timeout_sec)

    def test_parse_args_accepts_support_bundle_flag(self) -> None:
        """Validate doctor accepts a first-class support bundle output path."""
        args = self.mod._parse_args([
            "--config",
            "doctor.config.json",
            "--support-bundle",
            ".topt/reports/dd-test-optimization-support.zip",
        ])

        self.assertEqual(".topt/reports/dd-test-optimization-support.zip", args.support_bundle)

    def test_doctor_report_json_success_includes_payload_diagnostics(self) -> None:
        """Validate doctor writes a machine-readable report for successful local validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = self._write_doctor_output(root, "module", "//pkg:target")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            report_path = root / "doctor-report.json"

            with mock.patch.dict(
                os.environ,
                {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)},
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--report-json",
                    str(report_path),
                ])

            report = json.loads(report_path.read_text(encoding="utf-8"))

        self.assertEqual(0, rc)
        self.assertEqual(1, report["schema_version"])
        self.assertEqual("dd-test-optimization-doctor", report["tool"])
        self.assertEqual("ok", report["status"])
        self.assertEqual("ok", report["result"]["status"])
        self.assertEqual("ok", report["result"]["reason_code"])
        self.assertEqual([], report["result"]["next_steps"])
        self.assertEqual(["//pkg:target"], report["config"]["expected_targets"])
        self.assertEqual(["//pkg:target"], report["targets"]["expected"])
        self.assertEqual([], report["targets"]["missing"])
        self.assertEqual(1, report["summary"]["validated_output_dirs"])
        self.assertEqual(1, report["summary"]["payloads"]["json"])
        self.assertEqual({"module": 1}, report["summary"]["payload_selection"])
        self.assertEqual([], report["errors"])
        self.assertEqual(1, len(report["outputs"]))
        output_report = report["outputs"][0]
        self.assertEqual(str(output.resolve()), output_report["path"])
        self.assertEqual("//pkg:target", output_report["label"])
        self.assertEqual("local", output_report["source"])
        self.assertEqual(1, output_report["payloads"]["json"])
        self.assertEqual(1, output_report["payloads"]["tests"])
        self.assertEqual(1, output_report["metadata"]["count"])
        self.assertEqual("module", output_report["metadata"]["payload_selection"])

    def test_doctor_support_bundle_success_includes_doctor_report_without_report_json(self) -> None:
        """Validate doctor-only support bundle creation does not require a report-json path."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = self._write_doctor_output(root, "module", "//pkg:target")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            bundle_path = root / "dd-test-optimization-support.zip"

            with mock.patch.dict(
                os.environ,
                {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)},
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--support-bundle",
                    str(bundle_path),
                ])

            with zipfile.ZipFile(bundle_path) as zf:
                names = set(zf.namelist())
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                doctor_report = json.loads(zf.read("reports/doctor-report.json").decode("utf-8"))
                command = json.loads(zf.read("command/flags.json").decode("utf-8"))

        self.assertEqual(0, rc)
        self.assertIn("summary.md", names)
        self.assertIn("environment/runtime.json", names)
        self.assertEqual("ok", diagnostics["summary"]["status"])
        self.assertEqual("ok", diagnostics["summary"]["primary_reason_code"])
        self.assertEqual(1, diagnostics["summary"]["report_count"])
        self.assertEqual("dd-test-optimization-doctor", doctor_report["tool"])
        self.assertEqual("ok", doctor_report["result"]["status"])
        self.assertEqual(
            str(Path("<workspace>") / "pkg" / "target" / "test.outputs"),
            doctor_report["outputs"][0]["path"],
        )
        self.assertNotIn(str(root), json.dumps(doctor_report, sort_keys=True))
        self.assertEqual("doctor", command["source"])
        self.assertEqual("doctor_only_no_uploader", command["upload_mode"])
        self.assertEqual(["//pkg:target"], command["targets"])

    def test_doctor_report_json_failure_includes_error_and_partial_outputs(self) -> None:
        """Validate doctor writes partial diagnostics before raising controlled failures."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = self._write_doctor_output(root, "module", "//pkg:target")
            shutil.rmtree(output / "payloads")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            report_path = root / "doctor-report.json"
            stderr = io.StringIO()

            with (
                mock.patch.dict(os.environ, {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)}),
                mock.patch("sys.stderr", stderr),
            ):
                with self.assertRaises(SystemExit) as raised:
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--report-json",
                        str(report_path),
                    ])

            report = json.loads(report_path.read_text(encoding="utf-8"))

        self.assertEqual(1, raised.exception.code)
        self.assertIn("missing JSON payloads", stderr.getvalue())
        self.assertEqual("fail", report["status"])
        self.assertTrue(report["errors"])
        self.assertIn("missing JSON payloads", report["errors"][0])
        self.assertEqual(1, report["summary"]["validated_output_dirs"])
        self.assertEqual(0, report["summary"]["payloads"]["json"])
        self.assertEqual(1, len(report["outputs"]))
        self.assertEqual(str(output.resolve()), report["outputs"][0]["path"])
        self.assertEqual(0, report["outputs"][0]["payloads"]["json"])

    def test_doctor_support_bundle_failure_preserves_exit_and_writes_bundle(self) -> None:
        """Validate support bundle creation does not mask doctor validation failure."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = self._write_doctor_output(root, "module", "//pkg:target")
            shutil.rmtree(output / "payloads")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            bundle_path = root / "dd-test-optimization-support.zip"
            stderr = io.StringIO()

            with (
                mock.patch.dict(os.environ, {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)}),
                mock.patch("sys.stderr", stderr),
            ):
                with self.assertRaises(SystemExit) as raised:
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--support-bundle",
                        str(bundle_path),
                    ])

            with zipfile.ZipFile(bundle_path) as zf:
                diagnostics = json.loads(zf.read("diagnostics.json").decode("utf-8"))
                doctor_report = json.loads(zf.read("reports/doctor-report.json").decode("utf-8"))

        self.assertEqual(1, raised.exception.code)
        self.assertIn("missing JSON payloads", stderr.getvalue())
        self.assertEqual("fail", diagnostics["summary"]["status"])
        self.assertEqual("no_payload_json_found", diagnostics["summary"]["primary_reason_code"])
        self.assertEqual("fail", doctor_report["result"]["status"])
        self.assertEqual("no_payload_json_found", doctor_report["result"]["reason_code"])

    def test_doctor_report_json_accepts_cached_bep_outputs_as_no_op(self) -> None:
        """Validate doctor reports an all-cached invocation as a successful no-op."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            testlogs = root / "bazel-testlogs"
            output = self._write_doctor_output(testlogs, "module")
            bep = root / "cached.ndjson"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "cachedLocally": True,
                            "testActionOutput": [
                                {"name": "test.outputs", "uri": output.as_uri()},
                            ],
                        },
                    },
                ],
            )
            config = self._write_doctor_config(root, ["//pkg:target"])
            report_path = root / "doctor-report.json"

            with mock.patch.dict(
                os.environ,
                {"TESTLOGS_DIR": str(testlogs), "BUILD_WORKSPACE_DIRECTORY": str(root)},
            ):
                rc = self.mod.main([
                    "--config",
                    str(config),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--report-json",
                    str(report_path),
                ])

            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(0, rc)
            self.assertEqual("ok", report["result"]["status"])
            self.assertEqual("ok", report["result"]["reason_code"])
            self.assertEqual(["//pkg:target"], report["targets"]["cached"])
            self.assertEqual(0, report["summary"]["validated_output_dirs"])
            self.assertEqual(0, report["summary"]["payloads"]["json"])

    def test_doctor_report_accepts_platform_skipped_expected_target(self) -> None:
        """A platform-incompatible target is accounted for without a payload."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bep = root / "skipped.ndjson"
            self._write_bep(
                bep,
                [self._bep_skipped_target("//pkg:target")],
            )
            config = self._write_doctor_config(root, ["//pkg:target"])
            report_path = root / "doctor-report.json"

            with mock.patch.dict(
                os.environ,
                {"BUILD_WORKSPACE_DIRECTORY": str(root)},
                clear=False,
            ):
                os.environ.pop("TESTLOGS_DIR", None)
                rc = self.mod.main([
                    "--config",
                    str(config),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--report-json",
                    str(report_path),
                ])

            report = json.loads(report_path.read_text(encoding="utf-8"))

        self.assertEqual(0, rc)
        self.assertEqual("ok", report["result"]["reason_code"])
        self.assertEqual(["//pkg:target"], report["bep"]["skipped_targets"])
        self.assertEqual(["//pkg:target"], report["targets"]["skipped"])
        self.assertEqual([], report["targets"]["missing"])
        self.assertEqual(0, report["summary"]["validated_output_dirs"])

    def test_doctor_report_json_classifies_remote_only_without_downloader(self) -> None:
        """Validate strict BEP artifact mode reports remote-only artifacts without a downloader."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write_doctor_config(root, ["//pkg:remote_only"])
            bep = root / "remote-only.ndjson"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "executionInfo": {"strategy": "remote"},
                            "testActionOutput": [
                                {
                                    "name": "outputs.zip",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                    "pathPrefix": [
                                        "bazel-out",
                                        "k8-fastbuild",
                                        "testlogs",
                                        "pkg",
                                        "remote_only",
                                        "test.outputs",
                                    ],
                                },
                            ],
                        },
                    },
                ],
            )
            report_path = root / "doctor-report.json"

            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root)}, clear=False):
                os.environ.pop("TESTLOGS_DIR", None)
                with self.assertRaises(SystemExit):
                    self.mod.main([
                        "--config",
                        str(config),
                        "--bep-json",
                        str(bep),
                        "--freshness-source=bep",
                        "--freshness-mode=required",
                        "--artifact-source=bep",
                        "--remote-artifacts=required",
                        "--report-json",
                        str(report_path),
                    ])

            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual("fail", report["result"]["status"])
            self.assertEqual("bep_output_remote_only_without_downloader", report["result"]["reason_code"])
            self.assertEqual(["//pkg:remote_only"], report["targets"]["remote_only"])

    def test_doctor_report_json_includes_bep_staged_outputs_zip(self) -> None:
        """Validate report records BEP-selected outputs.zip staging diagnostics."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = (
                root
                / "execroot"
                / "bazel-out"
                / "k8-fastbuild"
                / "testlogs"
                / "pkg"
                / "zip_target"
                / "test.outputs"
                / "outputs.zip"
            )
            zip_path.parent.mkdir(parents=True)
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("payloads/tests/span_events_1.json", '{"events":[{"type":"test","content":{}}]}')
                archive.writestr(
                    "bazel_target_metadata.json",
                    json.dumps({
                        "bazel.target": "//pkg:zip_target",
                        "bazel.go.payload_selection": "module",
                    }),
                )
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:zip_target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [{"uri": zip_path.as_uri()}],
                        },
                    },
                ],
            )
            report_path = root / "doctor-report.json"

            with mock.patch.dict(
                os.environ,
                {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": ""},
                clear=False,
            ):
                os.environ.pop("TESTLOGS_DIR", None)
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                    "--report-json",
                    str(report_path),
                ])

            report = json.loads(report_path.read_text(encoding="utf-8"))

        self.assertEqual(0, rc)
        self.assertEqual("ok", report["status"])
        self.assertEqual([str(bep.resolve())], report["bep"]["files"])
        self.assertEqual(1, report["bep"]["eligible_outputs"])
        self.assertEqual(0, report["bep"]["cached_outputs"])
        self.assertEqual([], report["bep"]["remote_only_outputs"])
        self.assertEqual([["//pkg:zip_target", "pkg/zip_target/test.outputs"]], report["bep"]["selected_artifact_outputs"])
        self.assertEqual(1, report["artifacts"]["staged_count"])
        self.assertEqual(1, len(report["artifacts"]["staged"]))
        self.assertFalse(report["artifacts"]["staged"][0]["downloaded"])
        self.assertEqual("outputs_zip", report["artifacts"]["staged"][0]["carrier"])
        self.assertEqual(1, len(report["outputs"]))
        self.assertEqual("staged", report["outputs"][0]["source"])
        self.assertEqual("//pkg:zip_target", report["outputs"][0]["label"])
        self.assertEqual(1, report["outputs"][0]["payloads"]["json"])

    def test_doctor_report_redacts_http_remote_only_artifact(self) -> None:
        """Validate doctor report redacts signed HTTP remote-only artifact URIs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._write_doctor_config(root, ["//pkg:remote_only"])
            bep = root / "remote-only.ndjson"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "executionInfo": {"strategy": "remote"},
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "https://user:pass@example.test/outputs.zip?sig=secret-token#fragment",
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "remote_only"],
                                },
                            ],
                        },
                    },
                ],
            )
            report_path = root / "doctor-report.json"
            stderr = io.StringIO()

            with (
                mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root)}, clear=False),
                mock.patch("sys.stderr", stderr),
            ):
                os.environ.pop("TESTLOGS_DIR", None)
                with self.assertRaises(SystemExit):
                    self.mod.main([
                        "--config",
                        str(config),
                        "--bep-json",
                        str(bep),
                        "--freshness-source=bep",
                        "--freshness-mode=required",
                        "--artifact-source=bep",
                        "--remote-artifacts=disabled",
                        "--report-json",
                        str(report_path),
                    ])

            report_text = report_path.read_text(encoding="utf-8")
            report = json.loads(report_text)

        self.assertEqual("https://example.test/outputs.zip", report["bep"]["remote_only_outputs"][0]["artifact"])
        for sensitive in ("secret-token", "fragment", "user", "pass"):
            self.assertNotIn(sensitive, report_text)
            self.assertNotIn(sensitive, stderr.getvalue())

    def test_doctor_report_redacts_http_staged_fetch_value(self) -> None:
        """Validate doctor staged artifact diagnostics redact signed HTTP fetch values."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            served_root = root / "http"
            self._write_outputs_zip(served_root / "outputs.zip", target="//pkg:remote_only",
                payload_content='{"events":[{"type":"test","content":{}}]}')
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            with _serve_directory(served_root) as base_url:
                self._write_bep(
                    bep,
                    [
                        {
                            "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                            "testResult": {
                                "status": "PASSED",
                                "testActionOutput": [
                                    {
                                        "name": "test.outputs",
                                        "uri": f"{base_url}/outputs.zip?sig=secret-token#fragment",
                                        "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "remote_only"],
                                    },
                                ],
                            },
                        },
                    ],
                )
                report_path = root / "doctor-report.json"
                with mock.patch.dict(
                    os.environ,
                    {"BUILD_WORKSPACE_DIRECTORY": str(root), "TESTLOGS_DIR": ""},
                    clear=False,
                ):
                    os.environ.pop("TESTLOGS_DIR", None)
                    rc = self.mod.main([
                        "--config",
                        str(config_path),
                        "--bep-json",
                        str(bep),
                        "--freshness-source=bep",
                        "--freshness-mode=required",
                        "--artifact-source=bep",
                        "--remote-artifacts=required",
                        "--report-json",
                        str(report_path),
                    ])
                expected = f"{base_url}/outputs.zip"
                report_text = report_path.read_text(encoding="utf-8")
                report = json.loads(report_text)

        self.assertEqual(0, rc)
        self.assertEqual(expected, report["artifacts"]["staged"][0]["fetch_value"])
        self.assertNotIn("secret-token", report_text)
        self.assertNotIn("fragment", report_text)

    def test_parse_args_rejects_scientific_downloader_timeout(self) -> None:
        """Validate downloader timeout rejects scientific notation before staging."""
        with self.assertRaises(SystemExit):
            self.mod._parse_args([
                "--config",
                "doctor.config.json",
                "--bep-artifact-downloader-timeout-sec=1e3",
            ])

    def test_parse_args_rejects_invalid_artifact_resolution_env_defaults(self) -> None:
        """Validate env defaults fail through controlled artifact resolution errors."""
        cases = [
            (
                {"DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE": "remote"},
                "unsupported artifact-source 'remote'",
            ),
            (
                {"DD_TEST_OPTIMIZATION_REMOTE_ARTIFACTS": "maybe"},
                "unsupported remote-artifacts 'maybe'",
            ),
            (
                {"DD_TEST_OPTIMIZATION_BEP_ARTIFACT_DOWNLOADER_TIMEOUT_SEC": "1e3"},
                "--bep-artifact-downloader-timeout-sec must be a finite number greater than zero",
            ),
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                stderr = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit),
                ):
                    self.mod._parse_args(["--config", "doctor.config.json"])
                error = stderr.getvalue()
                self.assertIn(expected, error)
                self.assertIn("[dd-test-optimization-doctor]", error)
                self.assertNotIn("Traceback", error)
                self.assertNotIn("usage:", error)

    def test_local_artifact_path_from_file_uri_normalizes_windows_drive(self) -> None:
        """Validate Windows drive-letter file URIs are converted before Path handling."""
        self.assertEqual(
            Path("C:/tmp/out/test.outputs"),
            self.mod._local_artifact_path_from_reference("file:///C:/tmp/out/test.outputs"),
        )
        self.assertEqual(
            Path("C:/tmp/out/test.outputs"),
            self.mod._local_artifact_path_from_reference("file://localhost/C:/tmp/out/test.outputs"),
        )

    def test_local_artifact_path_from_file_uri_preserves_unc_share(self) -> None:
        """Validate UNC file URI references keep their server/share prefix."""
        self.assertEqual(
            Path("//server/share/out/test.outputs"),
            self.mod._local_artifact_path_from_reference("file://server/share/out/test.outputs"),
        )

    def test_doctor_stages_bep_artifact_when_local_testlogs_are_missing(self) -> None:
        """Validate doctor can validate BEP-staged payloads without local bazel-testlogs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_output = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": source_output.as_uri(),
                                    "pathPrefix": [
                                        "bazel-out",
                                        "k8-fastbuild",
                                        "testlogs",
                                        "pkg",
                                        "target",
                                    ],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(
                os.environ,
                {"BUILD_WORKSPACE_DIRECTORY": str(root)},
                clear=False,
            ):
                os.environ.pop("TESTLOGS_DIR", None)
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                ])

        self.assertEqual(0, rc)

    def test_doctor_artifact_source_local_does_not_stage_bep_artifacts(self) -> None:
        """Validate local artifact source preserves local-only output discovery."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_output = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": source_output.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root)}, clear=False):
                os.environ.pop("TESTLOGS_DIR", None)
                with self.assertRaises(SystemExit):
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--bep-json",
                        str(bep),
                        "--freshness-source=bep",
                        "--freshness-mode=required",
                        "--artifact-source=local",
                    ])

    def test_doctor_auto_download_staged_output_wins_over_stale_local_same_key(self) -> None:
        """Validate auto staging does not trust stale local output keys."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            custom_testlogs = root / "custom-output-root"
            stale_local = self._write_doctor_output(custom_testlogs, "full_bundle_disabled", "//pkg:target")
            fresh_external = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": fresh_external.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(
                os.environ,
                {
                    "BUILD_WORKSPACE_DIRECTORY": str(root),
                    "TESTLOGS_DIR": str(custom_testlogs),
                },
                clear=False,
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=auto",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                ])

            self.assertEqual(0, rc)
            self.assertTrue((stale_local / "payloads" / "tests" / "span_events_1.json").is_file())
            runs_root = root / ".topt" / "bep-artifacts" / "__runs"
            self.assertEqual([], list(runs_root.iterdir()) if runs_root.exists() else [])

    def test_doctor_staged_freshness_uses_bep_label_over_payload_metadata(self) -> None:
        """Validate staged freshness is authorized by the BEP test label."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root / "bazel-testlogs", "module", "//pkg:stale")
            fresh_external = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:public")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:raw", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": fresh_external.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(
                os.environ,
                {
                    "BUILD_WORKSPACE_DIRECTORY": str(root),
                    "TESTLOGS_DIR": str(root / "bazel-testlogs"),
                },
                clear=False,
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                ])

            self.assertEqual(0, rc)

    def test_doctor_expected_target_validation_uses_staged_target_mapping(self) -> None:
        """Validate staged expected targets still enforce per-target payload selection."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_output = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["expected_payload_selection_by_target"] = {"//pkg:target": "module"}
            config_path.write_text(json.dumps(config), encoding="utf-8")
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": source_output.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root)}, clear=False):
                os.environ.pop("TESTLOGS_DIR", None)
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                ])

            self.assertEqual(0, rc)

    def test_doctor_expected_target_ignores_mixed_ordinary_bep_artifact(self) -> None:
        """Validate mixed ordinary outputs are not staged for expected-target validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            optimized = self._write_doctor_output(
                root / "optimized-artifact",
                "module",
                "//pkg:target.topt",
            )
            ordinary = root / "ordinary-artifact" / "test.outputs"
            ordinary.mkdir(parents=True)
            (ordinary / "passthrough.txt").write_text("ordinary\n", encoding="utf-8")
            config_path = self._write_doctor_config(root, ["//pkg:target.topt"])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {
                            "testResult": {
                                "label": "//pkg:target.topt",
                                "run": 1,
                                "shard": 1,
                                "attempt": 1,
                            },
                        },
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": optimized.as_uri(),
                                    "pathPrefix": [
                                        "bazel-out",
                                        "k8-fastbuild",
                                        "testlogs",
                                        "pkg",
                                        "target.topt",
                                    ],
                                },
                            ],
                        },
                    },
                    {
                        "id": {
                            "testResult": {
                                "label": "//tools:ordinary",
                                "run": 1,
                                "shard": 1,
                                "attempt": 1,
                            },
                        },
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": ordinary.as_uri(),
                                    "pathPrefix": [
                                        "bazel-out",
                                        "k8-fastbuild",
                                        "testlogs",
                                        "tools",
                                        "ordinary",
                                    ],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root)}, clear=False):
                os.environ.pop("TESTLOGS_DIR", None)
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                ])

            self.assertEqual(0, rc)

    def test_doctor_required_remote_disabled_fails_remote_only_freshness(self) -> None:
        """Validate disabling downloads does not authorize stale local fallback in required mode."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root / "bazel-testlogs", "module", "//pkg:remote_only")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(
                os.environ,
                {
                    "BUILD_WORKSPACE_DIRECTORY": str(root),
                    "TESTLOGS_DIR": str(root / "bazel-testlogs"),
                },
                clear=False,
            ):
                with self.assertRaises(SystemExit):
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--bep-json",
                        str(bep),
                        "--freshness-source=bep",
                        "--freshness-mode=required",
                        "--artifact-source=bep",
                        "--remote-artifacts=disabled",
                    ])

    def test_doctor_required_no_key_carrier_fails_before_local_fallback(self) -> None:
        """Validate hinted no-key carriers fail in required artifact mode."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "file:///tmp/copied/test.outputs",
                                },
                            ],
                        },
                    },
                ],
            )
            stderr = io.StringIO()

            with (
                mock.patch.dict(os.environ, {"BUILD_WORKSPACE_DIRECTORY": str(root)}, clear=False),
                mock.patch("sys.stderr", stderr),
            ):
                os.environ.pop("TESTLOGS_DIR", None)
                with self.assertRaises(SystemExit):
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--bep-json",
                        str(bep),
                        "--artifact-source=bep",
                        "--remote-artifacts=required",
                        "--freshness-source=bep",
                        "--freshness-mode=required",
                    ])

            self.assertIn("no mappable test.outputs key", stderr.getvalue())

    def test_doctor_download_no_key_carrier_blocks_stale_local_fallback(self) -> None:
        """Validate no-key BEP artifacts cannot authorize stale local payloads."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root / "bazel-testlogs", "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "file:///tmp/copied/test.outputs",
                                },
                            ],
                        },
                    },
                ],
            )
            stderr = io.StringIO()

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "BUILD_WORKSPACE_DIRECTORY": str(root),
                        "TESTLOGS_DIR": str(root / "bazel-testlogs"),
                    },
                    clear=False,
                ),
                mock.patch("sys.stderr", stderr),
            ):
                with self.assertRaises(SystemExit):
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--bep-json",
                        str(bep),
                        "--artifact-source=bep",
                        "--remote-artifacts=download",
                        "--freshness-source=bep",
                        "--freshness-mode=disabled",
                    ])

            self.assertIn("no mappable test.outputs key", stderr.getvalue())

    def test_doctor_remote_artifacts_disabled_preserves_local_only_fallback(self) -> None:
        """Validate disabled artifact staging keeps existing local discovery behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root / "bazel-testlogs", "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )

            with mock.patch.dict(
                os.environ,
                {
                    "BUILD_WORKSPACE_DIRECTORY": str(root),
                    "TESTLOGS_DIR": str(root / "bazel-testlogs"),
                },
                clear=False,
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--artifact-source=bep",
                    "--remote-artifacts=disabled",
                    "--freshness-source=bep",
                    "--freshness-mode=disabled",
                ])

            self.assertEqual(0, rc)

    def test_doctor_artifact_source_bep_requires_bep_json(self) -> None:
        """Validate explicit BEP artifact source cannot silently fall back to local mode."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root / "bazel-testlogs", "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            stderr = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"BUILD_WORKSPACE_DIRECTORY": str(root), "DD_TEST_OPTIMIZATION_BEP_JSON": ""},
                clear=False,
            ), mock.patch("sys.stderr", stderr):
                with self.assertRaises(SystemExit):
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--artifact-source=bep",
                    ])
            self.assertIn("--artifact-source=bep requires --bep-json or DD_TEST_OPTIMIZATION_BEP_JSON", stderr.getvalue())

    def test_doctor_optional_bep_without_configured_file_warns_and_continues(self) -> None:
        """Validate optional BEP source without a file preserves local doctor validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root, "module", "//pkg:target")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            stderr = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)}),
                mock.patch("sys.stderr", stderr),
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                ])

        self.assertEqual(0, rc)
        self.assertIn("BEP freshness source was selected but no BEP JSON file was configured", stderr.getvalue())

    def test_doctor_optional_missing_bep_file_warns_and_continues(self) -> None:
        """Validate optional configured missing BEP keeps historical local doctor behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root, "module", "//pkg:target")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            stderr = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)}),
                mock.patch("sys.stderr", stderr),
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(root / "missing.bep.json"),
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                ])

        self.assertEqual(0, rc)
        self.assertIn("warning: BEP JSON file not found", stderr.getvalue())

    def test_doctor_optional_malformed_bep_file_warns_and_continues(self) -> None:
        """Validate optional configured malformed BEP keeps historical local doctor behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root, "module", "//pkg:target")
            config_path = self._write_doctor_config(root, ["//pkg:target"])
            malformed_bep = root / "malformed.bep.json"
            malformed_bep.write_text("{not-json\n", encoding="utf-8")
            stderr = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)}),
                mock.patch("sys.stderr", stderr),
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(malformed_bep),
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                ])

        self.assertEqual(0, rc)
        self.assertIn("warning: invalid BEP JSON", stderr.getvalue())

    def test_bep_output_key_normalizes_file_uri_and_nested_outputs(self) -> None:
        """Validate BEP paths map to concrete bazel-testlogs test.outputs directories."""
        key = self.mod._bep_test_output_key(
            "file:///tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/"
            "shard_1_of_2/attempt_1/test.outputs/payloads/tests/span_events_1.json"
        )

        self.assertEqual("pkg/target/shard_1_of_2/attempt_1/test.outputs", key)

    def test_bep_output_key_maps_outputs_zip_to_containing_test_outputs(self) -> None:
        """Validate BEP outputs.zip references map to the containing test.outputs directory."""
        key = self.mod._bep_test_output_key(
            r"C:\tmp\execroot\main\bazel-out\x64_windows-fastbuild\testlogs\pkg\target\test.outputs\outputs.zip"
        )
        sibling_key = self.mod._bep_test_output_key(
            "file:///tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/outputs.zip"
        )
        windows_sibling_key = self.mod._bep_test_output_key(
            r"C:\tmp\execroot\main\bazel-out\x64_windows-fastbuild\testlogs\pkg\target\outputs.zip"
        )

        self.assertEqual("pkg/target/test.outputs", key)
        self.assertEqual("pkg/target/test.outputs", sibling_key)
        self.assertEqual("pkg/target/test.outputs", windows_sibling_key)

    def test_bep_output_key_maps_test_log_and_xml_to_sibling_outputs(self) -> None:
        """Validate real Bazel BEP test.log/test.xml references map to sibling test.outputs."""
        log_key = self.mod._bep_test_output_key(
            "file:///tmp/workspace/bazel-testlogs/pkg/target/test.log"
        )
        xml_key = self.mod._bep_test_output_key(
            "file:///tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.xml"
        )

        self.assertEqual("pkg/target/test.outputs", log_key)
        self.assertEqual("pkg/target/test.outputs", xml_key)

    def test_bep_file_reference_candidates_support_path_prefix(self) -> None:
        """Validate direct BEP File pathPrefix/name objects reconstruct a local path."""
        candidates = self.mod._bep_file_reference_candidates({
            "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
            "name": "test.log",
        })

        self.assertIn("bazel-out/k8-fastbuild/testlogs/pkg/target/test.log", candidates)
        self.assertEqual(
            "pkg/target/test.outputs",
            self.mod._bep_test_output_key(candidates[-1]),
        )

    def test_bep_output_key_parity_across_python_bash_and_powershell(self) -> None:
        """Validate all runtimes use the same canonical BEP output-key precedence."""
        _require_command(self, "jq", "jq is required for Bash BEP parser parity")
        _require_command(self, "pwsh", "pwsh is required for PowerShell BEP parser parity")

        cases: list[dict[str, object]] = [
            {
                "name": "pathPrefix beats external carrier uri",
                "output": {
                    "name": "test.outputs",
                    "uri": "file:///tmp/workspace/.topt/simulated-remote-artifacts/app/hello_test/test.outputs",
                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "app", "hello_test"],
                },
                "expected": "app/hello_test/test.outputs",
            },
            {
                "name": "path beats external carrier uri",
                "output": {
                    "name": "test.outputs",
                    "uri": "file:///tmp/workspace/.topt/simulated-remote-artifacts/pkg/path_target/test.outputs",
                    "path": "bazel-out/k8-fastbuild/testlogs/pkg/path_target/test.outputs",
                },
                "expected": "pkg/path_target/test.outputs",
            },
            {
                "name": "trusted uri can provide key",
                "output": {
                    "name": "test.outputs",
                    "uri": "file:///tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/from_uri/test.outputs",
                },
                "expected": "pkg/from_uri/test.outputs",
            },
            {
                "name": "remote carrier uses canonical pathPrefix",
                "output": {
                    "name": "test.outputs",
                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "remote"],
                },
                "expected": "pkg/remote/test.outputs",
            },
            {
                "name": "outputs zip maps to containing test outputs",
                "output": "file:///tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/zip/outputs.zip",
                "expected": "pkg/zip/test.outputs",
            },
            {
                "name": "test log maps to sibling test outputs",
                "output": "file:///tmp/workspace/bazel-testlogs/pkg/log_target/test.log",
                "expected": "pkg/log_target/test.outputs",
            },
            {
                "name": "arbitrary external carrier has no key",
                "output": {
                    "name": "test.outputs",
                    "uri": "file:///tmp/copied/test.outputs",
                },
                "expected": "",
            },
            {
                "name": "bare carrier name has no key",
                "output": {
                    "name": "test.outputs",
                },
                "expected": "",
            },
            {
                "name": "opaque remote carrier without metadata has no key",
                "output": {
                    "name": "test.outputs",
                    "uri": "bytestream://remote-cas/blobs/no-key/123",
                },
                "expected": "",
            },
        ]

        expected = {str(case["name"]): str(case["expected"]) for case in cases}
        python_keys = {
            str(case["name"]): self._python_canonical_bep_output_key(case["output"])
            for case in cases
        }
        self.assertEqual(expected, python_keys)
        self.assertEqual(expected, self._bash_jq_canonical_bep_output_keys(cases))
        self.assertEqual(expected, self._powershell_canonical_bep_output_keys(cases))

    def test_parse_bep_freshness_records_stageable_file_uri_reference(self) -> None:
        """Validate fresh file:// test.outputs refs are retained for artifact staging."""
        bep = _runfile("tools/tests/python/fixtures/bep_fresh_test_outputs_file_uri.ndjson")

        freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual([], freshness.remote_only_outputs)
        self.assertEqual(1, len(freshness.artifact_references))
        ref = freshness.artifact_references[0]
        self.assertEqual("//pkg:target", ref.label)
        self.assertEqual("file:///tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs", ref.fetch_value)
        self.assertEqual("pkg/target/test.outputs", ref.output_key)
        self.assertFalse(ref.cached)
        self.assertFalse(ref.remote_only)
        self.assertTrue(ref.is_test_outputs_hint)
        self.assertTrue(ref.fetch_is_stageable_carrier)

    def test_parse_bep_freshness_records_stageable_outputs_zip_reference(self) -> None:
        """Validate local outputs.zip refs stage as their containing test.outputs key."""
        bep = _runfile("tools/tests/python/fixtures/bep_fresh_outputs_zip_file_uri.ndjson")

        freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual(1, len(freshness.artifact_references))
        ref = freshness.artifact_references[0]
        self.assertEqual("pkg/target/test.outputs", ref.output_key)
        self.assertTrue(ref.fetch_value.endswith("/pkg/target/test.outputs/outputs.zip"))
        self.assertFalse(ref.remote_only)
        self.assertTrue(ref.is_test_outputs_hint)
        self.assertTrue(ref.fetch_is_stageable_carrier)

    def test_parse_bep_freshness_records_stageable_uri_only_file_reference(self) -> None:
        """Validate trusted file:// test.outputs URIs do not need duplicate name fields."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "execroot" / "bazel-out" / "k8-fastbuild" / "testlogs" / "pkg" / "uri_only" / "test.outputs"
            payload_dir = source / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:uri_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [{"uri": source.as_uri()}],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])
            ref = freshness.artifact_references[0]
            staged = self.mod._stage_bep_artifacts(
                freshness,
                workspace=root,
                staging_dir=root / ".topt" / "bep-artifacts",
                remote_artifacts="download",
            )

            self.assertEqual({("//pkg:uri_only", "pkg/uri_only/test.outputs")}, freshness.eligible_outputs)
            self.assertEqual("pkg/uri_only/test.outputs", ref.output_key)
            self.assertTrue(ref.is_test_outputs_hint)
            self.assertTrue(ref.fetch_is_stageable_carrier)
            self.assertEqual(1, len(staged))
            self.assertTrue((staged[0].output_dir / "payloads" / "tests" / "span_events_1.json").is_file())

    def test_parse_bep_freshness_records_stageable_uri_only_outputs_zip_reference(self) -> None:
        """Validate trusted file:// outputs.zip URIs do not need duplicate name fields."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = root / "execroot" / "bazel-out" / "k8-fastbuild" / "testlogs" / "pkg" / "zip_uri_only" / "test.outputs" / "outputs.zip"
            zip_path.parent.mkdir(parents=True)
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("payloads/tests/span_events_1.json", "{}")
                archive.writestr(
                    "bazel_target_metadata.json",
                    json.dumps({"bazel.target": "//pkg:zip_uri_only"}),
                )
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:zip_uri_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [{"uri": zip_path.as_uri()}],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])
            ref = freshness.artifact_references[0]
            staged = self.mod._stage_bep_artifacts(
                freshness,
                workspace=root,
                staging_dir=root / ".topt" / "bep-artifacts",
                remote_artifacts="download",
            )

            self.assertEqual({("//pkg:zip_uri_only", "pkg/zip_uri_only/test.outputs")}, freshness.eligible_outputs)
            self.assertEqual("pkg/zip_uri_only/test.outputs", ref.output_key)
            self.assertTrue(ref.is_test_outputs_hint)
            self.assertTrue(ref.fetch_is_stageable_carrier)
            self.assertEqual(1, len(staged))
            self.assertTrue((staged[0].output_dir / "bazel_target_metadata.json").is_file())

    def test_parse_bep_freshness_records_remote_stageable_reference_with_output_key(self) -> None:
        """Validate remote test.outputs refs carry stable output keys for staging clearance."""
        bep = _runfile("tools/tests/python/fixtures/bep_fresh_remote_bytestream.ndjson")

        freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual(set(), freshness.eligible_outputs)
        self.assertEqual(1, len(freshness.remote_only_outputs))
        remote = freshness.remote_only_outputs[0]
        self.assertEqual("//pkg:remote_only", remote.label)
        self.assertEqual("pkg/remote_only/test.outputs", remote.output_key)
        self.assertEqual("bytestream://remote-cas/blobs/deadbeef/123", remote.artifact)
        self.assertEqual(1, len(freshness.artifact_references))
        ref = freshness.artifact_references[0]
        self.assertEqual("pkg/remote_only/test.outputs", ref.output_key)
        self.assertTrue(ref.remote_only)
        self.assertTrue(ref.is_test_outputs_hint)
        self.assertTrue(ref.fetch_is_stageable_carrier)

    def test_parse_bep_freshness_records_path_prefix_reference(self) -> None:
        """Validate pathPrefix-only BEP File objects become stageable local references."""
        bep = _runfile("tools/tests/python/fixtures/bep_fresh_path_prefix.ndjson")

        freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:path_prefix", "pkg/path_prefix/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual(1, len(freshness.artifact_references))
        ref = freshness.artifact_references[0]
        self.assertEqual("pkg/path_prefix/test.outputs", ref.output_key)
        self.assertEqual("/tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/path_prefix/test.outputs", ref.fetch_value)
        self.assertFalse(ref.remote_only)
        self.assertTrue(ref.is_test_outputs_hint)
        self.assertTrue(ref.fetch_is_stageable_carrier)

    def test_parse_bep_freshness_preserves_external_carrier_and_canonical_output_key(self) -> None:
        """Validate carrier URI does not override the canonical BEP output key."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//app:hello_test", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "file:///tmp/workspace/.topt/simulated-remote-artifacts/app/hello_test/test.outputs",
                                    "pathPrefix": [
                                        "bazel-out",
                                        "k8-fastbuild",
                                        "testlogs",
                                        "app",
                                        "hello_test",
                                    ],
                                },
                            ],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//app:hello_test", "app/hello_test/test.outputs")}, freshness.eligible_outputs)
        ref = freshness.artifact_references[0]
        self.assertEqual(
            "file:///tmp/workspace/.topt/simulated-remote-artifacts/app/hello_test/test.outputs",
            ref.fetch_value,
        )
        self.assertEqual("app/hello_test/test.outputs", ref.output_key)

    def test_parse_bep_freshness_does_not_stage_individual_test_outputs_files(self) -> None:
        """Validate BEP files inside test.outputs are freshness refs, not staging carriers."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//app:hello_test", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs/payloads/tests/span_events_1.json",
                                    "uri": "file:///tmp/execroot/main/bazel-out/k8-fastbuild/testlogs/app/hello_test/test.outputs/payloads/tests/span_events_1.json",
                                },
                                {
                                    "name": "test.outputs",
                                    "uri": "file:///tmp/workspace/.topt/simulated-remote-artifacts/app/hello_test/test.outputs",
                                    "pathPrefix": [
                                        "bazel-out",
                                        "k8-fastbuild",
                                        "testlogs",
                                        "app",
                                        "hello_test",
                                    ],
                                },
                            ],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//app:hello_test", "app/hello_test/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual(2, len(freshness.artifact_references))
        stageable = [ref for ref in freshness.artifact_references if ref.fetch_is_stageable_carrier]
        self.assertEqual(1, len(stageable))
        self.assertEqual(
            "file:///tmp/workspace/.topt/simulated-remote-artifacts/app/hello_test/test.outputs",
            stageable[0].fetch_value,
        )

    def test_parse_bep_freshness_rejects_unmappable_carrier_output_keys(self) -> None:
        """Validate opaque or arbitrary carriers do not create stable output keys."""
        cases = [
            {"name": "test.outputs", "uri": "bytestream://remote/test.outputs"},
            {"name": "test.outputs", "uri": "file:///tmp/copied/test.outputs"},
            {"name": "test.outputs", "uri": ".topt/simulated-remote-artifacts/app/hello_test/test.outputs"},
            {"name": "test.outputs"},
        ]
        for output in cases:
            with self.subTest(output=output):
                with tempfile.TemporaryDirectory() as tmp:
                    bep = Path(tmp) / "freshness.bep.json"
                    self._write_bep(
                        bep,
                        [
                            {
                                "id": {
                                    "testResult": {
                                        "label": "//pkg:target",
                                        "run": 1,
                                        "shard": 1,
                                        "attempt": 1,
                                    }
                                },
                                "testResult": {
                                    "status": "PASSED",
                                    "testActionOutput": [output],
                                },
                            },
                        ],
                    )

                    freshness = self.mod._parse_bep_freshness([bep])

                self.assertEqual("", freshness.artifact_references[0].output_key)
                self.assertEqual(set(), freshness.eligible_outputs)

    def test_parse_bep_freshness_does_not_stage_diagnostic_log_xml_refs(self) -> None:
        """Validate diagnostic-only outputs authorize freshness but are not carriers."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.log",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.log",
                                },
                                {
                                    "name": "test.xml",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.xml",
                                },
                            ],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual([], freshness.remote_only_outputs)
        self.assertFalse(any(ref.fetch_is_stageable_carrier for ref in freshness.artifact_references))

    def test_parse_bep_freshness_ignores_remote_diagnostic_ref_when_uploadable_output_exists(self) -> None:
        """Validate remote diagnostics do not create required-mode staging failures."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                                },
                                {
                                    "name": "test.log",
                                    "uri": "bytestream://remote-cas/blobs/diagnostic/456",
                                },
                            ],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual([], freshness.remote_only_outputs)

    def test_stage_bep_artifacts_copies_local_test_outputs(self) -> None:
        """Validate local test.outputs directories stage into owned per-run roots."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "execroot" / "bazel-out" / "k8-fastbuild" / "testlogs" / "pkg" / "target" / "test.outputs"
            payload_dir = source / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "tests-1.json").write_text("{}", encoding="utf-8")
            freshness = self.mod.BepFreshness(
                eligible_outputs={("//pkg:target", "pkg/target/test.outputs")},
                cached_outputs=set(),
                remote_only_outputs=[],
                missing_output_mappings=set(),
                artifact_references=[
                    self.mod.BepArtifactReference(
                        label="//pkg:target",
                        uri=source.as_uri(),
                        name="test.outputs",
                        path="",
                        candidates=[source.as_uri(), "test.outputs"],
                        fetch_value=source.as_uri(),
                        output_key="pkg/target/test.outputs",
                        cached=False,
                        remote_only=False,
                        is_test_outputs_hint=True,
                        fetch_is_stageable_carrier=True,
                    ),
                ],
            )

            staged = self.mod._stage_bep_artifacts(
                freshness,
                workspace=root,
                staging_dir=root / ".topt" / "bep-artifacts",
                remote_artifacts="download",
            )

            self.assertEqual(1, len(staged))
            staged_output = staged[0].output_dir
            self.assertTrue((staged_output / "payloads" / "tests" / "tests-1.json").is_file())
            self.assertTrue((staged_output / self.mod.STAGING_MARKER).is_file())
            self.assertIn("__runs", staged[0].staging_root.parts)
            self.assertTrue((source / "payloads" / "tests" / "tests-1.json").is_file())

    def test_stage_bep_artifacts_extracts_local_outputs_zip(self) -> None:
        """Validate local outputs.zip artifacts stage as test.outputs contents."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = root / "execroot" / "bazel-out" / "k8-fastbuild" / "testlogs" / "pkg" / "target" / "test.outputs" / "outputs.zip"
            zip_path.parent.mkdir(parents=True)
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("payloads/tests/tests-1.json", "{}")
                archive.writestr("bazel_target_metadata.json", "{}")
            freshness = self.mod.BepFreshness(
                eligible_outputs={("//pkg:target", "pkg/target/test.outputs")},
                cached_outputs=set(),
                remote_only_outputs=[],
                missing_output_mappings=set(),
                artifact_references=[
                    self.mod.BepArtifactReference(
                        label="//pkg:target",
                        uri=zip_path.as_uri(),
                        name="outputs.zip",
                        path="",
                        candidates=[zip_path.as_uri(), "outputs.zip"],
                        fetch_value=zip_path.as_uri(),
                        output_key="pkg/target/test.outputs",
                        cached=False,
                        remote_only=False,
                        is_test_outputs_hint=True,
                        fetch_is_stageable_carrier=True,
                    ),
                ],
            )

            staged = self.mod._stage_bep_artifacts(
                freshness,
                workspace=root,
                staging_dir=root / ".topt" / "bep-artifacts",
                remote_artifacts="download",
            )

            self.assertEqual(1, len(staged))
            self.assertTrue((staged[0].output_dir / "payloads" / "tests" / "tests-1.json").is_file())
            self.assertTrue((staged[0].output_dir / "bazel_target_metadata.json").is_file())

    def test_stage_bep_artifacts_rejects_unsafe_outputs_zip_member(self) -> None:
        """Validate unsafe zip members fail before publishing staged output dirs."""
        unsafe_members = [
            "../escape.json",
            "/abs/path.json",
            "C:/abs/path.json",
            "foo/../payload.json",
        ]
        for member_name in unsafe_members:
            with self.subTest(member_name=member_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                zip_path = root / "source" / "outputs.zip"
                zip_path.parent.mkdir(parents=True)
                with zipfile.ZipFile(zip_path, "w") as archive:
                    archive.writestr(member_name, "{}")
                freshness = self.mod.BepFreshness(
                    eligible_outputs={("//pkg:target", "pkg/target/test.outputs")},
                    cached_outputs=set(),
                    remote_only_outputs=[],
                    missing_output_mappings=set(),
                    artifact_references=[
                        self.mod.BepArtifactReference(
                            label="//pkg:target",
                            uri=zip_path.as_uri(),
                            name="outputs.zip",
                            path="",
                            candidates=[zip_path.as_uri(), "outputs.zip"],
                            fetch_value=zip_path.as_uri(),
                            output_key="pkg/target/test.outputs",
                            cached=False,
                            remote_only=False,
                            is_test_outputs_hint=True,
                            fetch_is_stageable_carrier=True,
                        ),
                    ],
                )

                with self.assertRaises(SystemExit):
                    self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                    )

                runs_root = root / ".topt" / "bep-artifacts" / "__runs"
                self.assertEqual([], list(runs_root.iterdir()) if runs_root.exists() else [])

    def test_stage_bep_artifacts_rejects_dot_and_empty_outputs_zip_parts(self) -> None:
        """Validate zip extraction rejects empty and dot path components."""
        unsafe_members = [
            "payloads/./tests-1.json",
            "payloads//tests-1.json",
            "payloads/tests/.",
        ]
        for member_name in unsafe_members:
            with self.subTest(member_name=member_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                zip_path = root / "source" / "outputs.zip"
                zip_path.parent.mkdir(parents=True)
                with zipfile.ZipFile(zip_path, "w") as archive:
                    archive.writestr(member_name, "{}")
                freshness = self.mod.BepFreshness(
                    eligible_outputs={("//pkg:target", "pkg/target/test.outputs")},
                    cached_outputs=set(),
                    remote_only_outputs=[],
                    missing_output_mappings=set(),
                    artifact_references=[
                        self.mod.BepArtifactReference(
                            label="//pkg:target",
                            uri=zip_path.as_uri(),
                            name="outputs.zip",
                            path="",
                            candidates=[zip_path.as_uri(), "outputs.zip"],
                            fetch_value=zip_path.as_uri(),
                            output_key="pkg/target/test.outputs",
                            cached=False,
                            remote_only=False,
                            is_test_outputs_hint=True,
                            fetch_is_stageable_carrier=True,
                        ),
                    ],
                )

                with self.assertRaises(SystemExit):
                    self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                    )

    def test_extract_outputs_zip_wraps_unsupported_member_errors(self) -> None:
        """Validate unsupported zip members use the controlled staging error path."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = root / "outputs.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("payloads/tests/span_events_1.json", "{}")

            with mock.patch.object(
                self.mod.zipfile.ZipFile,
                "open",
                side_effect=NotImplementedError("unsupported compression method"),
            ):
                with self.assertRaises(self.mod.BepArtifactStageError) as raised:
                    self.mod._extract_outputs_zip(zip_path, root / "staged")

        self.assertIn("invalid BEP outputs.zip", str(raised.exception))

    def test_extract_outputs_zip_rejects_too_many_entries(self) -> None:
        """Validate outputs.zip entry limits include directory entries."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = root / "outputs.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                for index in range(self.mod.MAX_OUTPUTS_TREE_FILES + 1):
                    archive.writestr(f"dir-{index}/", "")

            with self.assertRaises(self.mod.BepArtifactStageError) as raised:
                self.mod._extract_outputs_zip(zip_path, root / "staged")

        self.assertIn("too many entries", str(raised.exception))

    def test_extract_outputs_zip_rejects_too_large_archive(self) -> None:
        """Validate outputs.zip decompressed byte limits fail before publish."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = root / "outputs.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("payloads/tests/tests-1.json", "1234567890")

            with (
                mock.patch.object(self.mod, "MAX_OUTPUTS_TREE_BYTES", 5),
                self.assertRaises(self.mod.BepArtifactStageError) as raised,
            ):
                self.mod._extract_outputs_zip(zip_path, root / "staged")

        self.assertIn("too large", str(raised.exception))

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink support is required")
    def test_stage_bep_artifacts_rejects_symlink_source_entries(self) -> None:
        """Validate local tree staging refuses symlink files and directories."""
        for entry_kind in ("file", "directory"):
            with self.subTest(entry_kind=entry_kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "source" / "pkg" / "target" / "test.outputs"
                payload_dir = source / "payloads" / "tests"
                payload_dir.mkdir(parents=True)
                if entry_kind == "file":
                    target = root / "target.json"
                    target.write_text("{}", encoding="utf-8")
                    os.symlink(target, payload_dir / "span_events_1.json")
                else:
                    target_dir = root / "target-dir"
                    target_dir.mkdir()
                    os.symlink(target_dir, source / "linked-dir")
                    (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")
                freshness = self.mod.BepFreshness(
                    eligible_outputs={("//pkg:target", "pkg/target/test.outputs")},
                    cached_outputs=set(),
                    remote_only_outputs=[],
                    missing_output_mappings=set(),
                    artifact_references=[
                        self.mod.BepArtifactReference(
                            label="//pkg:target",
                            uri=source.as_uri(),
                            name="test.outputs",
                            path="",
                            candidates=[source.as_uri(), "test.outputs"],
                            fetch_value=source.as_uri(),
                            output_key="pkg/target/test.outputs",
                            cached=False,
                            remote_only=False,
                            is_test_outputs_hint=True,
                            fetch_is_stageable_carrier=True,
                        ),
                    ],
                )

                with self.assertRaises(SystemExit):
                    self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                    )

    def test_stage_bep_artifacts_dedupes_same_physical_local_source(self) -> None:
        """Validate absolute, relative, and file URI carriers for one source dedupe."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            relative_source = source.relative_to(root)
            freshness = self.mod.BepFreshness(
                eligible_outputs={("//pkg:target", "pkg/target/test.outputs")},
                cached_outputs=set(),
                remote_only_outputs=[],
                missing_output_mappings=set(),
                artifact_references=[
                    self.mod.BepArtifactReference(
                        label="//pkg:target",
                        uri=source.as_uri(),
                        name="test.outputs",
                        path="",
                        candidates=[source.as_uri(), "test.outputs"],
                        fetch_value=source.as_uri(),
                        output_key="pkg/target/test.outputs",
                        cached=False,
                        remote_only=False,
                        is_test_outputs_hint=True,
                        fetch_is_stageable_carrier=True,
                    ),
                    self.mod.BepArtifactReference(
                        label="//pkg:target",
                        uri="",
                        name="test.outputs",
                        path=str(relative_source),
                        candidates=[str(relative_source), "test.outputs"],
                        fetch_value=str(relative_source),
                        output_key="pkg/target/test.outputs",
                        cached=False,
                        remote_only=False,
                        is_test_outputs_hint=True,
                        fetch_is_stageable_carrier=True,
                    ),
                ],
            )

            staged = self.mod._stage_bep_artifacts(
                freshness,
                workspace=root,
                staging_dir=root / ".topt" / "bep-artifacts",
                remote_artifacts="required",
            )

            self.assertEqual(1, len(staged))
            self.assertTrue((staged[0].output_dir / "payloads" / "tests" / "span_events_1.json").is_file())

    def test_stage_bep_artifacts_blocks_known_ambiguous_carriers_in_required_mode(self) -> None:
        """Validate duplicate BEP carriers for one output key fail closed in strict mode."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_a = self._write_doctor_output(root / "source-a", "module", "//pkg:target")
            source_b = self._write_doctor_output(root / "source-b", "module", "//pkg:target")
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": source_a.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                                {
                                    "name": "test.outputs",
                                    "uri": source_b.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            staged = self.mod._stage_bep_artifacts(
                freshness, workspace=root,
                staging_dir=root / ".topt" / "bep-artifacts",
                remote_artifacts="required",
            )
            self.assertEqual([], staged)
            self.assertIn("pkg/target/test.outputs", freshness.ambiguous_outputs)

    def test_stage_bep_artifacts_downloads_http_outputs_zip_without_downloader(self) -> None:
        """Validate native HTTP outputs.zip staging logs a redacted successful download."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            served_root = root / "http"
            source_zip = served_root / "outputs.zip"
            self._write_outputs_zip(source_zip)
            with _serve_directory(served_root) as base_url:
                url = f"{base_url}/outputs.zip?sig=secret-token#fragment"
                freshness = self._http_outputs_zip_freshness(root, url)
                stderr = io.StringIO()

                with mock.patch("sys.stderr", stderr):
                    staged = self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertEqual(1, len(staged))
            self.assertTrue(staged[0].downloaded)
            self.assertTrue(staged[0].remote_only)
            self.assertEqual("pkg/remote_only/test.outputs", staged[0].output_key)
            self.assertTrue((staged[0].output_dir / "payloads" / "tests" / "span_events_1.json").is_file())
            self.assertTrue((staged[0].output_dir / "bazel_target_metadata.json").is_file())
            self.assertIn("BEP HTTP artifact downloaded", stderr.getvalue())
            self.assertIn("/outputs.zip", stderr.getvalue())
            self.assertNotIn("secret-token", stderr.getvalue())
            self.assertNotIn("fragment", stderr.getvalue())

    def test_stage_bep_artifacts_http_failure_skips_in_download_mode(self) -> None:
        """Validate failed native HTTP staging skips in download mode without traceback."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            served_root = root / "http"
            served_root.mkdir()
            with _serve_directory(served_root) as base_url:
                freshness = self._http_outputs_zip_freshness(root, f"{base_url}/missing.zip")
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    staged = self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="download",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertEqual([], staged)
            self.assertIn("BEP HTTP artifact download failed", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())

    def test_stage_bep_artifacts_http_failure_fails_required_mode(self) -> None:
        """Validate failed native HTTP staging fails closed in required mode."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            served_root = root / "http"
            served_root.mkdir()
            with _serve_directory(served_root) as base_url:
                freshness = self._http_outputs_zip_freshness(root, f"{base_url}/missing.zip")
                stderr = io.StringIO()
                with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                    self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertIn("could not be materialized", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())

    def test_stage_bep_artifacts_http_retry_succeeds_after_transient_failure(self) -> None:
        """Validate native HTTP staging retries 5xx responses with exponential backoff."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_zip = root / "source" / "outputs.zip"
            self._write_outputs_zip(source_zip)
            zip_bytes = source_zip.read_bytes()

            class FlakyHandler(QuietBaseHTTPRequestHandler):
                attempts = 0

                def do_GET(self) -> None:
                    type(self).attempts += 1
                    if type(self).attempts < 3:
                        self.send_response(500)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(zip_bytes)))
                    self.end_headers()
                    self.wfile.write(zip_bytes)

            with _serve_handler(FlakyHandler) as base_url:
                freshness = self._http_outputs_zip_freshness(root, f"{base_url}/outputs.zip")
                sleeps: list[float] = []
                with mock.patch.object(self.mod.time, "sleep", side_effect=sleeps.append):
                    staged = self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertEqual(1, len(staged))
            self.assertEqual(3, FlakyHandler.attempts)
            self.assertEqual([0.25, 0.5], sleeps)

    def test_stage_bep_artifacts_http_retry_exhaustion_warns_once(self) -> None:
        """Validate native HTTP staging warns once when retries are exhausted."""
        class AlwaysFailHandler(QuietBaseHTTPRequestHandler):
            attempts = 0

            def do_GET(self) -> None:
                type(self).attempts += 1
                self.send_response(500)
                self.end_headers()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with _serve_handler(AlwaysFailHandler) as base_url:
                freshness = self._http_outputs_zip_freshness(root, f"{base_url}/outputs.zip")
                stderr = io.StringIO()
                with (
                    mock.patch.object(self.mod.time, "sleep"),
                    mock.patch("sys.stderr", stderr),
                ):
                    staged = self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="download",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertEqual([], staged)
            self.assertEqual(3, AlwaysFailHandler.attempts)
            self.assertEqual(1, stderr.getvalue().count("BEP HTTP artifact download failed"))
            self.assertNotIn("Traceback", stderr.getvalue())

    def test_stage_bep_artifacts_http_retry_succeeds_after_truncated_response(self) -> None:
        """Validate native HTTP staging retries truncated responses before zip extraction."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_zip = root / "source" / "outputs.zip"
            self._write_outputs_zip(source_zip)
            zip_bytes = source_zip.read_bytes()

            class TruncatedHandler(QuietBaseHTTPRequestHandler):
                attempts = 0

                def do_GET(self) -> None:
                    type(self).attempts += 1
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(zip_bytes)))
                    self.end_headers()
                    if type(self).attempts == 1:
                        self.wfile.write(zip_bytes[: max(1, len(zip_bytes) // 3)])
                        self.wfile.flush()
                        self.connection.close()
                        return
                    self.wfile.write(zip_bytes)

            with _serve_handler(TruncatedHandler) as base_url:
                freshness = self._http_outputs_zip_freshness(root, f"{base_url}/outputs.zip")
                sleeps: list[float] = []
                stderr = io.StringIO()
                with (
                    mock.patch.object(self.mod.time, "sleep", side_effect=sleeps.append),
                    mock.patch("sys.stderr", stderr),
                ):
                    staged = self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertEqual(1, len(staged))
            self.assertEqual(2, TruncatedHandler.attempts)
            self.assertEqual([0.25], sleeps)
            self.assertNotIn("invalid BEP outputs.zip", stderr.getvalue())

    def test_stage_bep_artifacts_explicit_downloader_overrides_http_builtin(self) -> None:
        """Validate explicit downloader wins even for HTTP BEP artifact references."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            served_root = root / "http"
            self._write_outputs_zip(served_root / "outputs.zip", payload_name="from_http.json")
            downloader_zip = root / "downloader" / "outputs.zip"
            self._write_outputs_zip(downloader_zip, payload_name="from_downloader.json")
            downloader = self._write_python_downloader(
                root / "downloader-script",
                """
import os
import shutil
import sys

out = ""
args = iter(sys.argv[1:])
for arg in args:
    if arg == "--output":
        out = next(args)
shutil.copyfile(os.environ["DOWNLOADER_ZIP"], out)
""",
            )
            with _serve_directory(served_root) as base_url:
                freshness = self._http_outputs_zip_freshness(root, f"{base_url}/outputs.zip")
                with mock.patch.dict(os.environ, {"DOWNLOADER_ZIP": str(downloader_zip)}):
                    staged = self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                        downloader=str(downloader),
                        downloader_timeout_sec=5,
                    )

            self.assertEqual(1, len(staged))
            self.assertTrue((staged[0].output_dir / "payloads" / "tests" / "from_downloader.json").is_file())
            self.assertFalse((staged[0].output_dir / "payloads" / "tests" / "from_http.json").exists())

    def test_stage_bep_artifacts_http_logs_redact_query_and_fragment(self) -> None:
        """Validate native HTTP staging diagnostics redact signed URL components."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            served_root = root / "http"
            served_root.mkdir()
            with _serve_directory(served_root) as base_url:
                url = f"{base_url}/missing.zip?sig=secret-token#fragment"
                freshness = self._http_outputs_zip_freshness(root, url)
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    staged = self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="download",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertEqual([], staged)
            self.assertNotIn("secret-token", stderr.getvalue())
            self.assertNotIn("fragment", stderr.getvalue())
            self.assertIn("/missing.zip", stderr.getvalue())

    def test_stage_bep_artifacts_http_content_length_limit_is_enforced(self) -> None:
        """Validate native HTTP staging enforces the compressed artifact byte limit."""
        class OversizedHandler(QuietBaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "9")
                self.end_headers()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with _serve_handler(OversizedHandler) as base_url:
                freshness = self._http_outputs_zip_freshness(root, f"{base_url}/outputs.zip")
                stderr = io.StringIO()
                with (
                    mock.patch.object(self.mod, "MAX_OUTPUTS_TREE_BYTES", 8),
                    mock.patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit),
                ):
                    self.mod._stage_bep_artifacts(
                        freshness,
                        workspace=root,
                        staging_dir=root / ".topt" / "bep-artifacts",
                        remote_artifacts="required",
                        downloader="",
                        downloader_timeout_sec=5,
                    )

            self.assertIn("too large", stderr.getvalue())
            self.assertEqual([], list((root / ".topt" / "bep-artifacts").rglob("outputs.zip")))

    def test_stage_bep_artifacts_downloads_remote_outputs_zip(self) -> None:
        """Validate remote-only BEP artifacts can be materialized by an external downloader."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_zip = root / "source" / "outputs.zip"
            source_zip.parent.mkdir(parents=True)
            with zipfile.ZipFile(source_zip, "w") as archive:
                archive.writestr("payloads/tests/span_events_1.json", "{}")
                archive.writestr(
                    "bazel_target_metadata.json",
                    json.dumps({
                        "bazel.target": "//pkg:remote_only",
                        "bazel.go.payload_selection": "module",
                    }),
                )
            downloader = self._write_python_downloader(
                root / "downloader with space",
                """
import os
import shutil
import sys

out = ""
args = iter(sys.argv[1:])
for arg in args:
    if arg == "--output":
        out = next(args)
shutil.copyfile(os.environ["SOURCE_ZIP"], out)
""",
            )
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                    "pathPrefix": [
                                        "bazel-out",
                                        "k8-fastbuild",
                                        "testlogs",
                                        "pkg",
                                        "remote_only",
                                    ],
                                },
                            ],
                        },
                    },
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            with mock.patch.dict(os.environ, {"SOURCE_ZIP": str(source_zip)}):
                staged = self.mod._stage_bep_artifacts(
                    freshness,
                    workspace=root,
                    staging_dir=root / ".topt" / "bep-artifacts",
                    remote_artifacts="required",
                    downloader=str(downloader),
                    downloader_timeout_sec=5,
                )
            self.mod._apply_staged_bep_artifacts_to_freshness(freshness, staged)

            self.assertEqual(1, len(staged))
            self.assertTrue(staged[0].downloaded)
            self.assertEqual("pkg/remote_only/test.outputs", staged[0].output_key)
            self.assertEqual([], freshness.remote_only_outputs)
            self.assertTrue((staged[0].output_dir / "payloads" / "tests" / "span_events_1.json").is_file())

    def test_stage_bep_artifacts_downloader_failure_does_not_reuse_stale_zip(self) -> None:
        """Validate downloader failures cannot authorize stale outputs.zip files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloader = self._write_python_downloader(root / "downloader", "import sys\nsys.exit(42)\n")
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "remote_only"],
                                },
                            ],
                        },
                    },
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])
            staging_dir = root / ".topt" / "bep-artifacts"
            stale_dst = (
                staging_dir
                / "__runs"
                / "preexisting"
                / "__downloads"
                / "_pkg_remote_only"
                / "pkg_remote_only_test.outputs"
                / "outputs.zip"
            )
            stale_dst.parent.mkdir(parents=True)
            stale_dst.write_text("not a real zip", encoding="utf-8")

            staged = self.mod._stage_bep_artifacts(
                freshness,
                workspace=root,
                staging_dir=staging_dir,
                remote_artifacts="download",
                downloader=str(downloader),
                downloader_timeout_sec=5,
            )

            self.assertEqual([], staged)

    def test_stage_bep_artifacts_downloader_failure_hides_output(self) -> None:
        """Validate downloader stdout/stderr is not copied into materialization warnings."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloader = self._write_python_downloader(
                root / "downloader",
                """
import sys

print("secret-token-on-stdout")
print("secret-token-on-stderr", file=sys.stderr)
sys.exit(7)
""",
            )
            freshness = self._remote_outputs_zip_freshness(root)
            stderr = io.StringIO()

            with mock.patch("sys.stderr", stderr):
                staged = self.mod._stage_bep_artifacts(
                    freshness,
                    workspace=root,
                    staging_dir=root / ".topt" / "bep-artifacts",
                    remote_artifacts="download",
                    downloader=str(downloader),
                    downloader_timeout_sec=5,
                )

            self.assertEqual([], staged)
            self.assertIn("exit code 7", stderr.getvalue())
            self.assertNotIn("secret-token", stderr.getvalue())

    def test_stage_bep_artifacts_missing_or_non_executable_downloader_fails_controlled(self) -> None:
        """Validate downloader startup failures use controlled errors without tracebacks."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            non_executable = root / "downloader"
            non_executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for downloader in [root / "missing-downloader", non_executable]:
                with self.subTest(downloader=downloader):
                    freshness = self._remote_outputs_zip_freshness(root)
                    stderr = io.StringIO()

                    with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                        self.mod._stage_bep_artifacts(
                            freshness,
                            workspace=root,
                            staging_dir=root / ".topt" / "bep-artifacts",
                            remote_artifacts="required",
                            downloader=str(downloader),
                            downloader_timeout_sec=5,
                        )

                    self.assertIn("BEP artifact downloader could not start", stderr.getvalue())
                    self.assertIn("could not be materialized", stderr.getvalue())
                    self.assertNotIn("Traceback", stderr.getvalue())

    def test_stage_bep_artifacts_downloader_timeout_hides_output(self) -> None:
        """Validate downloader timeout terminates quickly and does not leak output."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloader = self._write_python_downloader(
                root / "downloader",
                """
import sys
import time

print("timeout-secret", file=sys.stderr)
time.sleep(5)
""",
            )
            freshness = self._remote_outputs_zip_freshness(root)
            stderr = io.StringIO()

            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._stage_bep_artifacts(
                    freshness,
                    workspace=root,
                    staging_dir=root / ".topt" / "bep-artifacts",
                    remote_artifacts="required",
                    downloader=str(downloader),
                    downloader_timeout_sec=0.05,
                )

            self.assertIn("BEP artifact downloader timed out", stderr.getvalue())
            self.assertIn("could not be materialized", stderr.getvalue())
            self.assertNotIn("timeout-secret", stderr.getvalue())

    def test_stage_bep_artifacts_rejects_invalid_downloaded_zip(self) -> None:
        """Validate invalid downloader-produced outputs.zip does not authorize payloads."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloader = self._write_python_downloader(
                root / "downloader",
                """
from pathlib import Path
import sys

out = ""
args = iter(sys.argv[1:])
for arg in args:
    if arg == "--output":
        out = next(args)
Path(out).write_text("not-a-zip", encoding="utf-8")
""",
            )
            freshness = self._remote_outputs_zip_freshness(root)
            stderr = io.StringIO()

            with mock.patch("sys.stderr", stderr):
                staged = self.mod._stage_bep_artifacts(
                    freshness,
                    workspace=root,
                    staging_dir=root / ".topt" / "bep-artifacts",
                    remote_artifacts="download",
                    downloader=str(downloader),
                    downloader_timeout_sec=5,
                )

            self.assertEqual([], staged)
            self.assertIn("invalid BEP outputs.zip", stderr.getvalue())

    def test_stage_bep_artifacts_rejects_downloaded_outputs_zip_directory(self) -> None:
        """Validate a downloader cannot satisfy the contract with an outputs.zip directory."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloader = self._write_python_downloader(
                root / "downloader",
                """
from pathlib import Path
import sys

out = ""
args = iter(sys.argv[1:])
for arg in args:
    if arg == "--output":
        out = next(args)
Path(out).mkdir(parents=True)
""",
            )
            freshness = self._remote_outputs_zip_freshness(root)
            stderr = io.StringIO()

            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._stage_bep_artifacts(
                    freshness,
                    workspace=root,
                    staging_dir=root / ".topt" / "bep-artifacts",
                    remote_artifacts="required",
                    downloader=str(downloader),
                    downloader_timeout_sec=5,
                )

            self.assertIn("did not produce a file", stderr.getvalue())

    def test_bep_artifact_stage_helper_validates_tsv_before_stdout_and_cleans_up(self) -> None:
        """Validate helper rejects unsafe TSV fields without publishing partial stdout."""
        helper = _runfile("tools/core/bep_artifact_stage_helper.py")
        doctor_runtime = _runfile("tools/core/test_optimization_doctor.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_output = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            staging_base = root / ".topt" / "bep-artifacts"
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:bad\tlabel", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": source_output.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(helper),
                    "--doctor-runtime",
                    str(doctor_runtime),
                    "--staging-dir",
                    str(staging_base),
                    "--remote-artifacts=download",
                    "--artifact-source=bep",
                    str(bep),
                ],
                cwd=root,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

            runs_root = staging_base / "__runs"
            remaining_roots = list(runs_root.iterdir()) if runs_root.exists() else []

        self.assertNotEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertIn("cannot emit BEP artifact staging TSV field", result.stderr)
        self.assertEqual([], remaining_roots)

    def test_bep_artifact_stage_helper_emits_stable_tsv_protocol(self) -> None:
        """Validate helper stages local BEP artifacts and emits parseable TSV rows."""
        helper = _runfile("tools/core/bep_artifact_stage_helper.py")
        doctor_runtime = _runfile("tools/core/test_optimization_doctor.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_output = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": source_output.as_uri(),
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                                },
                            ],
                        },
                    },
                ],
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(helper),
                    "--doctor-runtime",
                    str(doctor_runtime),
                    "--staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                    "--remote-artifacts=download",
                    "--artifact-source=bep",
                    str(bep),
                ],
                cwd=root,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

        self.assertEqual(0, result.returncode, result.stderr)
        stdout_lines = result.stdout.splitlines()
        self.assertIn("selected\t//pkg:target\tpkg/target/test.outputs", stdout_lines)
        self.assertTrue(any(line.startswith("root\t") for line in stdout_lines))
        self.assertTrue(any(line.startswith("staged\t//pkg:target\tpkg/target/test.outputs\t") for line in stdout_lines))
        self.assertEqual("", result.stderr)

    def test_bep_artifact_stage_helper_skips_invalid_sibling_bep(self) -> None:
        """Validate one malformed BEP does not prevent staging a valid sibling."""
        helper = _runfile("tools/core/bep_artifact_stage_helper.py")
        doctor_runtime = _runfile("tools/core/test_optimization_doctor.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_output = self._write_doctor_output(root / "external-artifacts", "module", "//pkg:target")
            valid_bep = root / "valid.bep.json"
            self._write_bep(
                valid_bep,
                [{
                    "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "status": "PASSED",
                        "testActionOutput": [{
                            "name": "test.outputs",
                            "uri": source_output.as_uri(),
                            "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "target"],
                        }],
                    },
                }],
            )
            invalid_bep = root / "invalid.bep.json"
            invalid_bep.write_text("{not-json}\n", encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(helper),
                    "--doctor-runtime",
                    str(doctor_runtime),
                    "--staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                    "--remote-artifacts=download",
                    "--artifact-source=bep",
                    str(invalid_bep),
                    str(valid_bep),
                ],
                cwd=root,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("failed to parse BEP JSON", result.stderr)
        self.assertIn("selected\t//pkg:target\tpkg/target/test.outputs", result.stdout)

    def test_bep_artifact_stage_helper_selects_remote_without_downloader_in_download_mode(self) -> None:
        """Validate helper suppresses stale local fallback even when remote staging skips."""
        helper = _runfile("tools/core/bep_artifact_stage_helper.py")
        doctor_runtime = _runfile("tools/core/test_optimization_doctor.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                    "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "remote_only"],
                                },
                            ],
                        },
                    },
                ],
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(helper),
                    "--doctor-runtime",
                    str(doctor_runtime),
                    "--staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                    "--remote-artifacts=download",
                    "--artifact-source=bep",
                    str(bep),
                ],
                cwd=root,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("selected\t//pkg:remote_only\tpkg/remote_only/test.outputs", result.stdout)
        self.assertNotIn("staged\t//pkg:remote_only\tpkg/remote_only/test.outputs", result.stdout)
        self.assertIn("remote-only and no downloader is configured", result.stderr)

    def test_bep_artifact_stage_helper_blocks_no_key_local_fallback_in_download_mode(self) -> None:
        """Validate helper marks no-key BEP artifact labels as stale-local blockers."""
        helper = _runfile("tools/core/bep_artifact_stage_helper.py")
        doctor_runtime = _runfile("tools/core/test_optimization_doctor.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.outputs",
                                    "uri": "file:///tmp/copied/test.outputs",
                                },
                            ],
                        },
                    },
                ],
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(helper),
                    "--doctor-runtime",
                    str(doctor_runtime),
                    "--staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                    "--remote-artifacts=download",
                    "--artifact-source=bep",
                    str(bep),
                ],
                cwd=root,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("blocked_label\t//pkg:target", result.stdout.splitlines())
        self.assertNotIn("selected\t//pkg:target", result.stdout)
        self.assertNotIn("staged\t//pkg:target", result.stdout)
        self.assertIn("no mappable test.outputs key", result.stderr)

    @staticmethod
    def _freshness_view(freshness) -> dict:
        """Everything a BepFreshness holds, comparable."""
        return {
            "eligible": sorted(freshness.eligible_outputs),
            "cached": sorted(freshness.cached_outputs),
            "remote_only": [(r.label, r.output_key, r.artifact, r.reason) for r in freshness.remote_only_outputs],
            "missing": sorted(freshness.missing_output_mappings),
            "references": [(r.label, r.uri, r.name, r.path, tuple(r.candidates), r.fetch_value, r.output_key, r.cached,
                            r.remote_only, r.is_test_outputs_hint, r.fetch_is_stageable_carrier)
                           for r in freshness.artifact_references],
            "reference_count": freshness.artifact_reference_count,
            "reference_labels": sorted(freshness.artifact_reference_labels),
            "skipped": sorted(freshness.skipped_targets),
            "executions": [(e.identity, e.cached, e.status, sorted(e.output_keys), e.carriers) for e in freshness.executions],
            "errors": list(freshness.completeness_errors),
            "ambiguous_outputs": sorted(freshness.ambiguous_outputs),
            "ambiguous_labels": sorted(freshness.ambiguous_labels),
        }

    def test_ddtest_evaluates_bep_freshness_as_the_doctor_does(self) -> None:
        logical = os.environ.get("DDTEST_EXECUTABLE", "")
        if not logical:
            self.skipTest("DDTEST_EXECUTABLE is set only under Bazel")
        ddtest = _runfile(logical)
        testlogs = "file:///execroot/main/bazel-out/k8-fastbuild/testlogs"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            carrier = root / "bazel-out" / "k8-fastbuild" / "testlogs" / "pkg" / "carrier" / "test.outputs"
            carrier.mkdir(parents=True)
            sharded = [{"id": {"testResult": {"label": "//pkg:sharded", "run": 1, "shard": shard, "attempt": 1,
                                              "configuration": {"id": "c"}}},
                        "testResult": {"status": "PASSED", "testActionOutput": [
                            {"name": "test.outputs/payloads/tests/a.json",
                             "uri": f"{testlogs}/pkg/sharded/shard_{shard}_of_2/test.outputs/payloads/tests/a.json"}]}}
                       for shard in (1, 2)]
            events = [
                {"id": {"testResult": {"label": "//pkg:fresh", "run": 1, "shard": 1, "attempt": 1}},
                 "testResult": {"status": 1, "testActionOutput": [
                     {"name": "test.log", "uri": f"{testlogs}/pkg/fresh/test.log"},
                     {"name": "test.outputs/bazel_target_metadata.json",
                      "uri": f"{testlogs}/pkg/fresh/test.outputs/bazel_target_metadata.json",
                      "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "fresh"]}]}},
                {"id": {"testResult": {"label": "//pkg:cached", "run": 1, "shard": 1, "attempt": 1}},
                 "testResult": {"status": "PASSED", "cachedLocally": True,
                                "testActionOutput": [{"name": "test.log", "uri": f"{testlogs}/pkg/cached/test.log"}]}},
                {"id": {"test_result": {"label": "//pkg:retried", "run": 1, "shard": 1, "attempt": 2}},
                 "test_result": {"status": "FLAKY", "execution_info": {"cached_remotely": False},
                                 "test_action_output": [{"name": "test_attempts/attempt_1.log",
                                                         "uri": f"{testlogs}/pkg/retried/test_attempts/attempt_1.log"}]}},
                {"id": {"testResult": {"label": "//pkg:carrier", "run": 1, "shard": 1, "attempt": 1}},
                 "testResult": {"status": "PASSED", "testActionOutput": [
                     {"name": "test.outputs", "uri": carrier.as_uri()}]}},
                {"id": {"testResult": {"label": "//pkg:remote", "run": 1, "shard": 1, "attempt": 1}},
                 "testResult": {"status": "PASSED", "testActionOutput": [
                     {"name": "test.outputs", "uri": "bytestream://cache.example/blobs/abc/1"}]}},
                {"id": {"targetCompleted": {"label": "//pkg:skipped"}}, "aborted": {"reason": "SKIPPED"}},
                {"id": {"testResult": {"label": "//pkg:aborted", "run": 1, "shard": 1, "attempt": 1}}},
                {"id": {"testSummary": {"label": "//pkg:fresh"}},
                 "testSummary": {"totalRunCount": 1, "runCount": 1, "shardCount": 1, "attemptCount": 1}},
                *sharded,
            ]
            first, second, unnamed = root / "first.json", root / "second.json", root / "unnamed.json"
            self._write_bep(first, [{"id": {"started": {}}, "started": {"uuid": "build-1"}}, *events])
            shutil.copy(first, second)
            self._write_bep(unnamed, events[:2])
            files = [first, second, unnamed, first]
            expected = self.mod._parse_bep_freshness(files, workspace=root)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                native = self.mod._bep_freshness_with_ddtest(files, workspace=root, ddtest=ddtest, references=True)
                lean = self.mod._parse_bep_freshness(files, workspace=root, ddtest=ddtest, references=False)
            self.assertEqual("", stderr.getvalue())
            self.assertIsNotNone(native, "ddtest left the BEP to the doctor")
            self.assertEqual(self._freshness_view(expected), self._freshness_view(native))
            self.assertEqual(dict(self._freshness_view(expected), references=[]), self._freshness_view(lean))
            self.assertTrue(any(execution.carriers for execution in native.executions))
            self.assertTrue(native.completeness_errors)

    def test_a_fallback_freshness_report_leaves_the_bep_to_the_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "bep.json"
            self._write_bep(bep, [self._bep_test_result("//pkg:target", "file:///x/testlogs/pkg/target/test.outputs")])
            expected = self.mod._parse_bep_freshness([bep])
            fallback = json.dumps({"schema_version": 1, "status": "fallback", "reason": "unsupported BEP input"})
            stderr = io.StringIO()
            with mock.patch.object(self.mod.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, fallback, "")), \
                    contextlib.redirect_stderr(stderr):
                actual = self.mod._parse_bep_freshness([bep], ddtest=Path("ddtest"))
            self.assertEqual(self._freshness_view(expected), self._freshness_view(actual))
            self.assertEqual("", stderr.getvalue())

    def test_a_failed_freshness_evaluation_warns_and_parses_the_bep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "bep.json"
            self._write_bep(bep, [self._bep_test_result("//pkg:target", "file:///x/testlogs/pkg/target/test.outputs")])
            expected = self.mod._parse_bep_freshness([bep])
            stderr = io.StringIO()
            with mock.patch.object(self.mod.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 2, "", "unknown command freshness")), \
                    contextlib.redirect_stderr(stderr):
                actual = self.mod._parse_bep_freshness([bep], ddtest=Path("ddtest"))
            self.assertEqual(self._freshness_view(expected), self._freshness_view(actual))
            self.assertIn("ddtest could not evaluate the BEP (unknown command freshness)", stderr.getvalue())

    def test_parse_bep_eligible_outputs_skips_cached_results(self) -> None:
        """Validate BEP freshness keeps only non-cached concrete output mappings."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bep = tmp_path / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                    ),
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/cached_local/test.outputs",
                        cached_locally=True,
                    ),
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/cached_remote/test.outputs",
                        cached_remotely=True,
                    ),
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertIn(("//pkg:target", "pkg/cached_local/test.outputs"), freshness.cached_outputs)
        self.assertIn(("//pkg:target", "pkg/cached_remote/test.outputs"), freshness.cached_outputs)

    def test_parse_bep_eligible_outputs_accepts_real_test_log_outputs(self) -> None:
        """Validate real Bazel TestResult log outputs authorize their sibling payload directory."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bep = tmp_path / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "testActionOutput": [
                                {
                                    "name": "test.log",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.log",
                                },
                                {
                                    "name": "test.xml",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.xml",
                                },
                            ],
                            "status": "PASSED",
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual(set(), freshness.cached_outputs)

    def test_parse_bep_freshness_accepts_checked_in_real_log_xml_fixture(self) -> None:
        """Validate checked-in real-shaped BEP log/XML outputs stay parser-compatible."""
        bep = _runfile("tools/tests/python/fixtures/bep_fresh_log_xml.ndjson")

        freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual(set(), freshness.cached_outputs)
        self.assertEqual([], freshness.remote_only_outputs)

    def test_parse_bep_freshness_accepts_checked_in_cached_and_snake_case_fixtures(self) -> None:
        """Validate checked-in cached and snake_case BEP variants stay parser-compatible."""
        cached = _runfile("tools/tests/python/fixtures/bep_cached_local.ndjson")
        snake_case = _runfile("tools/tests/python/fixtures/bep_snake_case_remote_cached.ndjson")

        freshness = self.mod._parse_bep_freshness([cached, snake_case])

        self.assertEqual(set(), freshness.eligible_outputs)
        self.assertIn(("//pkg:target", "pkg/target/test.outputs"), freshness.cached_outputs)
        self.assertIn(("//pkg:target", "pkg/remote_cached/test.outputs"), freshness.cached_outputs)
        self.assertEqual(1, len(freshness.remote_only_outputs))
        self.assertEqual("//pkg:remote_only", freshness.remote_only_outputs[0].label)

    def test_parse_bep_freshness_accepts_sanitized_captured_bazel_fixtures(self) -> None:
        """Validate sanitized real Bazel BEP fixtures keep fresh and cached semantics."""
        fresh = _runfile("tools/tests/python/fixtures/bep_captured_bazelw_wrapper_fresh.ndjson")
        cached = _runfile("tools/tests/python/fixtures/bep_captured_bazelw_wrapper_cached.ndjson")

        fresh_state = self.mod._parse_bep_freshness([fresh])
        cached_state = self.mod._parse_bep_freshness([cached])

        output_key = "tools/tests/python/bazelw_wrapper_test/test.outputs"
        self.assertEqual(
            {("//tools/tests/python:bazelw_wrapper_test", output_key)},
            fresh_state.eligible_outputs,
        )
        self.assertEqual(set(), fresh_state.cached_outputs)
        self.assertEqual(set(), cached_state.eligible_outputs)
        self.assertEqual(
            {("//tools/tests/python:bazelw_wrapper_test", output_key)},
            cached_state.cached_outputs,
        )

    def test_checked_in_bep_fixtures_are_sanitized(self) -> None:
        """Validate checked-in BEP fixtures do not contain local secrets or raw host paths."""
        fixture_root = _runfile("tools/tests/python/fixtures")
        denied_patterns = [
            r"DD_API_KEY",
            r"OPENAI_API_KEY",
            r"(?i)api[_-]?key",
            r"(?i)secret",
            r"(?i)token",
            r"/Users/",
            r"/private/",
            r"/var/folders/",
            r"dd-source",
        ]

        for fixture in sorted(fixture_root.glob("bep_*.ndjson")):
            text = fixture.read_text(encoding="utf-8")
            for pattern in denied_patterns:
                self.assertIsNone(
                    re.search(pattern, text),
                    f"{fixture} contains unsanitized BEP content matching {pattern!r}",
                )

    def test_parse_bep_freshness_marks_conflicting_output_state(self) -> None:
        """Keep conflicting keys blocked while other output evidence remains usable."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fresh_bep = tmp_path / "fresh.bep.json"
            cached_bep = tmp_path / "cached.bep.json"
            output = "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.log"
            self._write_bep(fresh_bep, [self._bep_test_result("//pkg:target", output)])
            self._write_bep(cached_bep, [self._bep_test_result("//pkg:target", output, cached_locally=True)])

            freshness = self.mod._parse_bep_freshness([fresh_bep, cached_bep])
            self.assertEqual(frozenset({"pkg/target/test.outputs"}), freshness.ambiguous_outputs)

    def test_parse_bep_freshness_records_remote_only_outputs(self) -> None:
        """Validate required mode can fail before local scanning for remote-only outputs."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "bytestream://remote-cas/blobs/deadbeef/123",
                    ),
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual([], sorted(freshness.eligible_outputs))
        self.assertEqual(1, len(freshness.remote_only_outputs))
        self.assertEqual("//pkg:target", freshness.remote_only_outputs[0].label)

    def test_parse_bep_freshness_records_remote_only_outputs_with_local_log(self) -> None:
        """Validate local logs do not hide remote-only undeclared outputs."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.log",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.log",
                                },
                                {
                                    "name": "test.outputs",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                },
                            ],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual(set(), freshness.eligible_outputs)
        self.assertEqual(1, len(freshness.remote_only_outputs))
        self.assertEqual("//pkg:target", freshness.remote_only_outputs[0].label)

    def test_parse_bep_freshness_ignores_diagnostic_remote_uri_with_local_output(self) -> None:
        """Validate unrelated remote diagnostic artifacts do not block a mapped local output."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.log",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.log",
                                },
                                {
                                    "name": "diagnostic.remote",
                                    "uri": "bytestream://remote-cas/blobs/deadbeef/123",
                                },
                            ],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual({("//pkg:target", "pkg/target/test.outputs")}, freshness.eligible_outputs)
        self.assertEqual([], freshness.remote_only_outputs)

    def test_parse_bep_freshness_records_remote_outputs_zip_with_local_log(self) -> None:
        """Validate remote outputs.zip overrides a local log/xml sibling mapping."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {
                            "status": "PASSED",
                            "testActionOutput": [
                                {
                                    "name": "test.log",
                                    "uri": "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.log",
                                },
                                {
                                    "name": "outputs.zip",
                                    "uri": "bytestream://remote-cas/blobs/feedface/456",
                                },
                            ],
                        },
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual(set(), freshness.eligible_outputs)
        self.assertEqual(1, len(freshness.remote_only_outputs))
        self.assertEqual("//pkg:target", freshness.remote_only_outputs[0].label)

    def test_parse_bep_freshness_records_missing_output_mappings(self) -> None:
        """Validate strict freshness can reject fresh BEP results without output paths."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    {
                        "id": {"testResult": {"label": "//pkg:target", "run": 1, "shard": 1, "attempt": 1}},
                        "testResult": {"status": "PASSED", "testActionOutput": []},
                    },
                ],
            )

            freshness = self.mod._parse_bep_freshness([bep])

        self.assertEqual(set(), freshness.eligible_outputs)
        self.assertEqual({"//pkg:target"}, freshness.missing_output_mappings)

    def test_expected_target_requires_fresh_bep_match(self) -> None:
        """Validate strict doctor freshness rejects expected targets missing from BEP."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module", "//pkg:target")
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/other/test.outputs",
                    ),
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            with self.assertRaises(SystemExit):
                self.mod._validate_expected_target_bep_freshness(
                    [output],
                    {"//pkg:target"},
                    freshness,
                    required=True,
                )

    def test_expected_target_accepts_cached_bep_match_without_payload_validation(self) -> None:
        """Validate strict doctor freshness accepts cache hits without selecting stale outputs."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module", "//pkg:target")
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                        cached_locally=True,
                    ),
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            selected_outputs = self.mod._validate_expected_target_bep_freshness(
                [output],
                {"//pkg:target"},
                freshness,
                required=True,
            )

            self.assertEqual([], selected_outputs)

    def test_cached_result_does_not_mask_unmatched_fresh_output(self) -> None:
        """Validate a cached shard cannot authorize an unmatched fresh shard."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module", "//pkg:target")
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                        cached_locally=True,
                    ),
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/other/test.outputs",
                    ),
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            with self.assertRaises(SystemExit):
                self.mod._validate_expected_target_bep_freshness(
                    [output],
                    {"//pkg:target"},
                    freshness,
                    required=True,
                )

    def test_expected_target_accepts_fresh_bep_match(self) -> None:
        """Validate strict doctor freshness accepts expected targets with fresh BEP outputs."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module", "//pkg:target")
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                    ),
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            self.mod._validate_expected_target_bep_freshness(
                [output],
                {"//pkg:target"},
                freshness,
                required=True,
            )

    def test_expected_targets_accept_mixed_fresh_and_cached_bep_results(self) -> None:
        """Validate only fresh outputs are selected from a mixed current invocation."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module", "//pkg:fresh")
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:fresh",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                    ),
                    self._bep_test_result(
                        "//pkg:cached",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/cached/test.outputs",
                        cached_locally=True,
                    ),
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            selected_outputs = self.mod._validate_expected_target_bep_freshness(
                [output],
                {"//pkg:fresh", "//pkg:cached"},
                freshness,
                required=True,
            )

            self.assertEqual([output], selected_outputs)

    def test_expected_target_rejects_missing_metadata_in_bep_required_mode(self) -> None:
        """Validate BEP required mode does not authorize outputs without metadata."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module", "//pkg:target")
            (output / "bazel_target_metadata.json").unlink()
            bep = Path(tmp) / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                    ),
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            with self.assertRaises(SystemExit):
                self.mod._validate_expected_target_bep_freshness(
                    [output],
                    {"//pkg:target"},
                    freshness,
                    required=True,
                )

    def test_expected_target_filters_stale_extra_outputs_before_payload_validation(self) -> None:
        """Validate strict BEP doctor checks only outputs from the current invocation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fresh_output = self._write_doctor_output(root, "module", "//pkg:target")
            stale_output = root / "pkg" / "target" / "attempt_2" / "test.outputs"
            stale_output.mkdir(parents=True)
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                    ),
                ],
            )
            freshness = self.mod._parse_bep_freshness([bep])

            selected_outputs = self.mod._validate_expected_target_bep_freshness(
                [fresh_output, stale_output],
                {"//pkg:target"},
                freshness,
                required=True,
            )

            self.assertEqual([fresh_output], selected_outputs)
            self.mod._validate_outputs(selected_outputs, True, True, True, True)

    def test_doctor_required_bep_discovery_rejects_cached_only_output(self) -> None:
        """Validate BEP required mode is strict even without configured expected targets."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root, "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                        cached_locally=True,
                    ),
                ],
            )
            stderr = io.StringIO()

            with (
                mock.patch.dict(os.environ, {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)}),
                mock.patch("sys.stderr", stderr),
            ):
                with self.assertRaises(SystemExit) as raised:
                    self.mod.main([
                        "--config",
                        str(config_path),
                        "--bep-json",
                        str(bep),
                        "--freshness-source=bep",
                        "--freshness-mode=required",
                    ])

        self.assertEqual(1, raised.exception.code)
        self.assertIn("BEP required freshness did not authorize", stderr.getvalue())

    def test_doctor_required_bep_discovery_accepts_fresh_output(self) -> None:
        """Validate documented BEP required doctor flow works without expected targets."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_doctor_output(root, "module", "//pkg:target")
            config_path = self._write_doctor_config(root, [])
            bep = root / "freshness.bep.json"
            self._write_bep(
                bep,
                [
                    self._bep_test_result(
                        "//pkg:target",
                        "file:///execroot/main/bazel-out/k8-fastbuild/testlogs/pkg/target/test.outputs",
                    ),
                ],
            )

            with mock.patch.dict(
                os.environ,
                {"TESTLOGS_DIR": str(root), "BUILD_WORKSPACE_DIRECTORY": str(root)},
            ):
                rc = self.mod.main([
                    "--config",
                    str(config_path),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                ])

        self.assertEqual(0, rc)

    def test_expected_target_output_mapping(self) -> None:
        """Validate local Bazel labels map to bazel-testlogs output dirs."""
        root = Path("/tmp/bazel-testlogs")
        self.assertEqual(
            root / "target",
            self.mod._expected_target_root(root, "//:target"),
        )
        self.assertEqual(
            root / "pkg" / "sub" / "target",
            self.mod._expected_target_root(root, "//pkg/sub:target"),
        )

    def test_expected_target_rejects_external_label(self) -> None:
        """Validate external labels are rejected before path mapping."""
        with self.assertRaises(SystemExit):
            self.mod._expected_target_root(Path("/tmp/bazel-testlogs"), "@repo//pkg:test")

    def test_bep_test_output_sources_reads_roots_and_strategies(self) -> None:
        """Each test's testlogs root, and the strategy of each attempt that ran."""
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first.json", Path(tmp) / "second.json"
            first.write_text("\n".join([
                '{"id": {"started": {}}, "started": {"uuid": "u"}}',
                '{"id": {"testResult": {"label": "//pkg:race", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.log", "uri": "file:///out/bazel-out/k8-fastbuild-ST-1a2b/testlogs/pkg/race/test.log"}, {"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild-ST-1a2b/testlogs/pkg/race/test.outputs"}], "executionInfo": {"strategy": "remote"}}}',
                'not json "testResult"',
                '{"id": "testResult", "testResult": {}}',
                '{"id": {"testResult": {"label": "//pkg:cached", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "cachedLocally": true, "testActionOutput": [{"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild/testlogs/pkg/cached/test.outputs"}], "executionInfo": {"strategy": "remote"}}}',
                '{"id": {"testResult": {"label": "//pkg:remote_cache", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild/testlogs/pkg/remote_cache/test.outputs"}], "executionInfo": {"strategy": "remote", "cachedRemotely": true}}}',
                '{"id": {"testResult": {"label": "//pkg:bytestream", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.outputs", "uri": "bytestream://remote/blobs/abc/1"}]}}',
                '{"id": {"testResult": {"label": "//pkg:windows", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.outputs", "uri": "file:///C:/out/bazel-out/x64_windows-fastbuild-ST-1a2b/testlogs/pkg/windows/test.outputs"}]}}',
                '{"id": {"testResult": {"label": "//pkg/testlogs:target", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild/testlogs/pkg/testlogs/target/test.outputs"}]}}',
                '{"id": {"testResult": {"label": "//pkg:elsewhere", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.outputs", "uri": "file:///elsewhere/testlogs/pkg/elsewhere/test.outputs"}]}}',
            ]) + "\n", encoding="utf-8")
            # Snake case, and a retried test whose attempts each keep their strategy.
            second.write_text("\n".join([
                '{"id": {"test_result": {"label": "//pkg:sharded", "run": 1, "shard": 2, "attempt": 1}}, "test_result": {"status": "FAILED", "test_action_output": [{"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild/testlogs/pkg/sharded/shard_2_of_2/test_attempts/attempt_1.outputs"}], "execution_info": {"strategy": "remote"}}}',
                '{"id": {"test_result": {"label": "//pkg:sharded", "run": 1, "shard": 2, "attempt": 2}}, "test_result": {"status": "PASSED", "test_action_output": [{"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild/testlogs/pkg/sharded/shard_2_of_2/test.outputs"}], "execution_info": {"strategy": "linux-sandbox"}}}',
            ]) + "\n", encoding="utf-8")

            sources = self.mod._bep_test_output_sources([first, Path(tmp) / "missing.json", second])

        top = Path("/out/bazel-out/k8-fastbuild/testlogs")
        transitioned = Path("/out/bazel-out/k8-fastbuild-ST-1a2b/testlogs")
        windows = Path("C:/out/bazel-out/x64_windows-fastbuild-ST-1a2b/testlogs")
        # Cached results add nothing, and the root is the bazel-out one even
        # under a package named testlogs.
        self.assertEqual({
            "//pkg:race": (transitioned,),
            "//pkg:sharded": (top,),
            "//pkg:windows": (windows,),
            "//pkg/testlogs:target": (top,),
        }, sources.roots_by_label)
        # The key of an attempt's outputs is the freshness evaluation's.
        self.assertEqual({
            "pkg/race/test.outputs": transitioned,
            "pkg/sharded/shard_2_of_2/test_attempts/attempt_1.outputs/test.outputs": top,
            "pkg/sharded/shard_2_of_2/test.outputs": top,
            "pkg/windows/test.outputs": windows,
            # The key keeps a package named testlogs, as discovery does.
            "pkg/testlogs/target/test.outputs": top,
        }, sources.roots_by_key)
        self.assertEqual({
            "pkg/race/test.outputs": "remote",
            "pkg/sharded/shard_2_of_2/test_attempts/attempt_1.outputs/test.outputs": "remote",
            "pkg/sharded/shard_2_of_2/test.outputs": "linux-sandbox",
        }, sources.strategies)

    def test_bep_test_output_sources_bind_each_key_to_its_own_run(self) -> None:
        """Two runs of a label in different roots keep their own roots."""
        with tempfile.TemporaryDirectory() as tmp:
            bep = Path(tmp) / "bep.json"
            bep.write_text("\n".join([
                '{"id": {"testResult": {"label": "//pkg:t", "run": 1, "shard": 1, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild-ST-1a2b/testlogs/pkg/t/shard_1_of_2/test.outputs"}]}}',
                '{"id": {"testResult": {"label": "//pkg:t", "run": 1, "shard": 0, "attempt": 1}}, "testResult": {"status": "PASSED", "testActionOutput": [{"name": "test.outputs", "uri": "file:///out/bazel-out/k8-fastbuild/testlogs/pkg/t/test.outputs"}]}}',
            ]) + "\n", encoding="utf-8")

            sources = self.mod._bep_test_output_sources([bep])

        top = Path("/out/bazel-out/k8-fastbuild/testlogs")
        transitioned = Path("/out/bazel-out/k8-fastbuild-ST-1a2b/testlogs")
        self.assertEqual({"//pkg:t": (transitioned, top)}, sources.roots_by_label)
        self.assertEqual({"pkg/t/shard_1_of_2/test.outputs": transitioned, "pkg/t/test.outputs": top},
                         sources.roots_by_key)

    def test_discovery_mode_finds_outputs_under_the_bep_roots(self) -> None:
        """Without expected targets, outputs come from bazel-testlogs and the roots the BEP binds them to."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            testlogs = base / "bazel-testlogs"
            transitioned = base / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            outputs = {
                "plain": testlogs / "pkg" / "plain" / "test.outputs",
                "stale": testlogs / "pkg" / "race" / "test.outputs",
                "race": transitioned / "pkg" / "race" / "test.outputs",
                "old": transitioned / "pkg" / "old" / "test.outputs",
            }
            for output in outputs.values():
                (output / "payloads" / "tests").mkdir(parents=True)
                (output / "payloads" / "tests" / "events.json").write_text("{}", encoding="utf-8")
            sources = self.mod.BepTestOutputSources(
                {"//pkg:race": (transitioned,)}, {"pkg/race/test.outputs": transitioned}, {})

            found = self.mod._candidate_output_dirs_with_bep_roots(testlogs, sources)
            empty_top = self.mod._candidate_output_dirs_with_bep_roots(
                testlogs, self.mod.BepTestOutputSources({}, {}, {}))

        self.assertEqual([outputs["plain"], outputs["race"]], found)
        self.assertEqual(sorted([outputs["plain"], outputs["stale"]]), sorted(empty_top))

    def test_expected_target_outputs_come_from_each_targets_bep_root(self) -> None:
        """A test with its own configuration is found under its BEP root, not bazel-testlogs."""
        with tempfile.TemporaryDirectory() as tmp:
            testlogs = Path(tmp) / "bazel-testlogs"
            transitioned = Path(tmp) / "bazel-out" / "k8-fastbuild-ST-1a2b" / "testlogs"
            plain = testlogs / "pkg" / "plain" / "test.outputs"
            race = transitioned / "pkg" / "race" / "test.outputs"
            for output in (plain, race):
                output.mkdir(parents=True)

            sharded = testlogs / "pkg" / "race" / "shard_1_of_2" / "test.outputs"
            sharded.mkdir(parents=True)

            found = self.mod._expected_targets_outputs(
                testlogs, ["//pkg:plain", "//pkg:race"], testlogs_dirs_by_label={"//pkg:race": (transitioned,)})
            without_roots = self.mod._expected_targets_outputs(
                testlogs.parent / "empty", ["//pkg:race"], allow_missing=True)
            only_roots = self.mod._expected_targets_outputs(
                None, ["//pkg:race"], testlogs_dirs_by_label={"//pkg:race": (transitioned,)})
            both_roots = self.mod._expected_targets_outputs(
                None, ["//pkg:race"], testlogs_dirs_by_label={"//pkg:race": (transitioned, testlogs)})

        self.assertEqual([("//pkg:plain", [plain]), ("//pkg:race", [race])], found)
        self.assertEqual([("//pkg:race", [])], without_roots)
        self.assertEqual([("//pkg:race", [race])], only_roots)
        self.assertEqual([("//pkg:race", [race, sharded])], both_roots)

    def test_expected_target_outputs_discovers_nested_runs(self) -> None:
        """Validate expected targets accept retry and shard output layouts."""
        with tempfile.TemporaryDirectory() as tmp:
            testlogs = Path(tmp) / "bazel-testlogs"
            nested = testlogs / "pkg" / "target" / "shard_1_of_2" / "attempt_1" / "test.outputs"
            nested.mkdir(parents=True)

            self.assertEqual([nested], self.mod._expected_target_outputs(testlogs, "//pkg:target"))

    def test_expected_target_outputs_explains_missing_remote_outputs(self) -> None:
        """Validate expected target failures explain test execution and remote output download requirements."""
        with tempfile.TemporaryDirectory() as tmp:
            testlogs = Path(tmp) / "bazel-testlogs"
            testlogs.mkdir()

            stderr = io.StringIO()
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", stderr):
                self.mod._expected_target_outputs(testlogs, "//pkg:target")
            self.assertIn("Run this exact instrumented test target before running the doctor", stderr.getvalue())
            self.assertIn("build-only", stderr.getvalue())
            self.assertIn("wrapper-only", stderr.getvalue())
            self.assertIn("--remote_download_minimal", stderr.getvalue())
            self.assertIn("--remote_download_regex=.*test[.]outputs.*", stderr.getvalue())
            self.assertIn("--artifact-source=bep", stderr.getvalue())

    def test_validate_git_metadata_requires_core_tags(self) -> None:
        """Validate context.json must contain git metadata used by enrichment."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            context = tmp_path / "context.json"
            manifest = tmp_path / "manifest.txt"
            context.write_text(
                json.dumps({
                    "git.repository_url": "https://github.com/acme/repo.git",
                    "git.commit.sha": "abc123",
                    "git.branch": "main",
                }),
                encoding="utf-8",
            )
            manifest.write_text(f"test_optimization_data\tctx\t{context}\n", encoding="utf-8")
            self.mod._validate_git_metadata(manifest)

    def test_validate_outputs_rejects_full_bundle_no_match(self) -> None:
        """Validate invalid Go payload selection fails before upload."""
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pkg" / "target" / "test.outputs"
            payload_dir = output / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")
            (output / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.go.payload_selection": "full_bundle_no_match"}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit):
                self.mod._validate_outputs([output], True, True, True, True)

    def test_validate_outputs_accepts_full_bundle_no_match_when_allowed(self) -> None:
        """Validate full_bundle_no_match is a real doctor opt-out for known fallback scenarios."""
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pkg" / "target" / "test.outputs"
            payload_dir = output / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")
            (output / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.go.payload_selection": "full_bundle_no_match"}),
                encoding="utf-8",
            )
            self.mod._validate_outputs([output], True, True, False, True)

    def test_validate_outputs_rejects_unknown_payload_selection(self) -> None:
        """Validate Go payload selection is limited to known safe states."""
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pkg" / "target" / "test.outputs"
            payload_dir = output / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")
            (output / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.go.payload_selection": "unexpected"}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit):
                self.mod._validate_outputs([output], True, True, True, True)

    def test_validate_outputs_accepts_known_payload_selection(self) -> None:
        """Validate known Go payload selection values pass the doctor."""
        for selection in ["module", "module_override", "full_bundle_disabled", "full_bundle_importpath_miss"]:
            with self.subTest(selection=selection):
                with tempfile.TemporaryDirectory() as tmp:
                    output = Path(tmp) / "pkg" / "target" / "test.outputs"
                    payload_dir = output / "payloads" / "tests"
                    payload_dir.mkdir(parents=True)
                    (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")
                    (output / "bazel_target_metadata.json").write_text(
                        json.dumps({"bazel.go.payload_selection": selection, "bazel.go.importpath": "example.com/app/new", "bazel.go.runtime_module_path": "example.com/app"}),
                        encoding="utf-8",
                    )
                    self.mod._validate_outputs([output], True, True, True, True)

    def test_validate_outputs_returns_payload_selection_summary(self) -> None:
        """Validate the doctor reports payload-selection counts for operator diagnostics."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module_override")

            summary = self.mod._validate_outputs([output], True, True, True, True)

            self.assertEqual({"module_override": 1}, summary)
            self.assertEqual("module_override=1", self.mod._format_selection_summary(summary))

    def test_validate_outputs_rejects_selection_outside_allowlist(self) -> None:
        """Validate explicit allowed_payload_selections narrows accepted states."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "full_bundle_disabled")

            with self.assertRaises(SystemExit):
                self.mod._validate_outputs(
                    [output],
                    True,
                    True,
                    True,
                    True,
                    allowed_payload_selections={"module"},
                )

    def test_validate_outputs_checks_expected_selection_by_target(self) -> None:
        """Validate target-specific payload-selection expectations catch onboarding drift."""
        with tempfile.TemporaryDirectory() as tmp:
            output = self._write_doctor_output(Path(tmp), "module_override", "//pkg:target")

            self.mod._validate_outputs(
                [output],
                True,
                True,
                True,
                True,
                expected_payload_selection_by_target={"//pkg:target": "module_override"},
            )
            with self.assertRaises(SystemExit):
                self.mod._validate_outputs(
                    [output],
                    True,
                    True,
                    True,
                    True,
                    expected_payload_selection_by_target={"//pkg:target": "module"},
                )

    def test_validate_outputs_rejects_msgpack_payloads(self) -> None:
        """Validate raw msgpack payload files fail the doctor by default."""
        for filename in ["span_events_1.msgpack", "span_events_1.msgpack.gz"]:
            with self.subTest(filename=filename):
                with tempfile.TemporaryDirectory() as tmp:
                    output = Path(tmp) / "pkg" / "target" / "test.outputs"
                    payload_dir = output / "payloads" / "tests"
                    payload_dir.mkdir(parents=True)
                    (payload_dir / filename).write_bytes(b"msgpack")
                    (output / "bazel_target_metadata.json").write_text("{}", encoding="utf-8")
                    with self.assertRaises(SystemExit):
                        self.mod._validate_outputs([output], False, True, True, True)

    def test_validate_outputs_rejects_msgpack_payloads_when_json_exists(self) -> None:
        """Validate raw msgpack files fail even when a test also emitted JSON payloads."""
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pkg" / "target" / "test.outputs"
            payload_dir = output / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")
            (payload_dir / "span_events_1.msgpack").write_bytes(b"msgpack")
            (output / "bazel_target_metadata.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit):
                self.mod._validate_outputs([output], True, True, True, True)

    def test_validate_outputs_keeps_rejecting_invalid_json(self) -> None:
        """Validate malformed JSON payloads remain a doctor failure."""
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pkg" / "target" / "test.outputs"
            payload_dir = output / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.json").write_text("{", encoding="utf-8")
            (output / "bazel_target_metadata.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit):
                self.mod._validate_outputs([output], True, True, True, True)

    def test_global_discovery_ignores_plain_bazel_tests(self) -> None:
        """Validate discovery skips non-instrumented control test outputs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "plain" / "go_default_test" / "test.outputs"
            plain.mkdir(parents=True)

            instrumented = root / "svc" / "go_default_test" / "test.outputs"
            payload_dir = instrumented / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.json").write_text("{}", encoding="utf-8")

            self.assertEqual([instrumented], self.mod._discover_candidate_output_dirs(root))

    def test_global_discovery_includes_msgpack_only_outputs(self) -> None:
        """Validate msgpack-only outputs are still discovered so the doctor can reject them."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "svc" / "go_default_test" / "test.outputs"
            payload_dir = output / "payloads" / "tests"
            payload_dir.mkdir(parents=True)
            (payload_dir / "span_events_1.msgpack").write_bytes(b"msgpack")

            self.assertEqual([output], self.mod._discover_candidate_output_dirs(root))

    def test_bazelrc_validation_ignores_comments(self) -> None:
        """Validate commented DD_GIT test_env examples are not active config."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / ".bazelrc").write_text(
                "# test --test_env=DD_" "GIT_BRANCH=main\n"
                "test --test_env=TZ=UTC # --test_env=DD_" "GIT_COMMIT_SHA=abc\n",
                encoding="utf-8",
            )
            self.mod._validate_bazelrc(workspace)

    def test_bazelrc_validation_rejects_upload_credentials_in_test_env(self) -> None:
        """Validate upload credentials and endpoints are not forwarded to tests."""
        forbidden = [
            "DD_GIT_BRANCH",
            "DD_API_KEY",
            "DD_SITE",
            "DD_TEST_OPTIMIZATION_AGENT_URL",
            "DD_TEST_OPTIMIZATION_AGENTLESS_URL",
        ]
        for env_name in forbidden:
            with self.subTest(env_name=env_name):
                with tempfile.TemporaryDirectory() as tmp:
                    workspace = Path(tmp)
                    (workspace / ".bazelrc").write_text(
                        f"test:test-optimization --test_env={env_name}\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(SystemExit):
                        self.mod._validate_bazelrc(workspace)


class TestOptimizationDoctorLauncherTests(unittest.TestCase):
    """Test case group covering generated doctor launchers."""

    def test_launchers_forward_doctor_cli_args(self) -> None:
        """Validate generated launchers pass BEP freshness CLI args through to the runtime."""
        doctor_rule = _runfile("tools/core/test_optimization_doctor.bzl").read_text(encoding="utf-8")

        self.assertIn('exec "$PYTHON_BIN" "$RUNTIME_PATH" --config "$CONFIG_PATH" "$@"', doctor_rule)
        self.assertIn("& $PythonBin $RuntimePath --config $ConfigPath @args", doctor_rule)
        self.assertIn('-File "%%SCRIPT_DIR%%%s" %%*', doctor_rule)

    def test_windows_launcher_resolves_powershell_next_to_batch(self) -> None:
        """Validate the Windows launcher resolves the generated PowerShell script next to the batch file."""
        doctor_rule = _runfile("tools/core/test_optimization_doctor.bzl").read_text(encoding="utf-8")

        self.assertIn('set "SCRIPT_DIR=%%~dp0"', doctor_rule)
        self.assertIn('-File "%%SCRIPT_DIR%%%s"', doctor_rule)
        self.assertIn("% ps_file.basename", doctor_rule)
        self.assertIn('$candidates.Add("_main/$stripped")', doctor_rule)
        self.assertIn(".EndsWith(\"/$candidate\", [System.StringComparison]::Ordinal)", doctor_rule)
        self.assertIn("$scriptBase.bat.runfiles_manifest", doctor_rule)
        self.assertIn('Join-Path $runfilesDir "MANIFEST"', doctor_rule)
        self.assertNotIn("RUNFILES_MANIFEST_FILE -and (Test-Path", doctor_rule)
        self.assertNotIn("% ps_file.path,\n    )\n\n    is_windows", doctor_rule)

    def test_launchers_expose_support_bundle_collector_runfiles(self) -> None:
        """Validate doctor launchers make the bundled collector available to the runtime."""
        doctor_rule = _runfile("tools/core/test_optimization_doctor.bzl").read_text(encoding="utf-8")

        self.assertIn("_support_bundle_collector", doctor_rule)
        self.assertIn("_support_bundle_renderer", doctor_rule)
        self.assertIn("create_support_bundle.py", doctor_rule)
        self.assertIn("render_report_summary.py", doctor_rule)
        self.assertIn("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_COLLECTOR", doctor_rule)
        self.assertIn("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_RENDERER", doctor_rule)


class TestOptimizationDoctorRuntimeTests(unittest.TestCase):
    """Test case group covering the doctor Python runtime."""

    @classmethod
    def setUpClass(cls) -> None:
        """Load the doctor runtime once for runtime helper tests."""
        cls.mod = _load_module(
            "test_optimization_doctor_runtime_mod",
            "tools/core/test_optimization_doctor.py",
        )

    def test_context_manifest_falls_back_to_config_sibling(self) -> None:
        """Validate context manifest resolution when Windows omits runfiles env vars."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "dd_test_optimization_doctor.config.json"
            manifest_path = Path(tmp) / "dd_test_optimization_doctor.context_manifest"
            manifest_path.write_text(
                "test_optimization_data\tcontext.json\texternal/repo/context.json\n",
                encoding="utf-8",
            )
            config = {
                "context_manifest_path": "bazel-out/x64_windows-fastbuild/bin/dd_test_optimization_doctor.context_manifest",
                "context_manifest_short_path": "dd_test_optimization_doctor.context_manifest",
            }

            resolved = self.mod._resolve_configured_context_manifest(config, config_path)

            self.assertEqual(manifest_path.resolve(), resolved)

    def test_runfile_candidates_normalize_windows_artifact_paths(self) -> None:
        """Validate Windows-style artifact paths resolve to Bazel runfile variants."""
        candidates = self.mod._runfile_candidate_strings(r"external\repo\.testoptimization\context.json")

        self.assertIn("external/repo/.testoptimization/context.json", candidates)
        self.assertIn("repo/.testoptimization/context.json", candidates)

    def test_runfile_resolution_uses_execroot_for_external_artifacts(self) -> None:
        """Validate execroot-relative context paths resolve without runfiles env vars."""
        with tempfile.TemporaryDirectory() as tmp:
            execroot = Path(tmp) / "execroot" / "_main"
            context_path = execroot / "external" / "repo" / ".testoptimization" / "context.json"
            context_path.parent.mkdir(parents=True)
            context_path.write_text("{}", encoding="utf-8")

            with mock.patch.dict(os.environ, {self.mod.DOCTOR_EXECROOT_ENV: str(execroot)}, clear=False):
                resolved = self.mod._resolve_runfile_path(
                    [r"external\repo\.testoptimization\context.json"],
                )

            self.assertEqual(context_path.resolve(), resolved)

    def test_runfile_resolution_uses_execroot_for_short_external_artifacts(self) -> None:
        """Validate short external context paths resolve through the execroot external directory."""
        with tempfile.TemporaryDirectory() as tmp:
            execroot = Path(tmp) / "execroot" / "_main"
            context_path = execroot / "external" / "repo" / ".testoptimization" / "context.json"
            context_path.parent.mkdir(parents=True)
            context_path.write_text("{}", encoding="utf-8")

            with mock.patch.dict(os.environ, {self.mod.DOCTOR_EXECROOT_ENV: str(execroot)}, clear=False):
                resolved = self.mod._resolve_runfile_path(
                    [r"..\repo\.testoptimization\context.json"],
                )

            self.assertEqual(context_path.resolve(), resolved)

    def test_infer_bazel_execroot_from_generated_config(self) -> None:
        """Validate execroot inference from a generated Bazel config path."""
        with tempfile.TemporaryDirectory() as tmp:
            execroot = Path(tmp) / "execroot" / "_main"
            (execroot / "external").mkdir(parents=True)
            config_path = execroot / "bazel-out" / "x64_windows-fastbuild" / "bin" / "doctor.config.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text("{}", encoding="utf-8")

            self.assertEqual(execroot.resolve(), self.mod._infer_bazel_execroot(config_path))


class CheckSchemaParserParityTests(unittest.TestCase):
    """Test case group covering CheckSchemaParserParityTests behaviors."""
    @classmethod
    def setUpClass(cls) -> None:
        """Execute setUpClass lifecycle behavior."""
        cls.mod = _load_module(
            "check_schema_parser_parity_mod",
            "tools/core/schemas/check_schema_parser_parity.py",
        )

    def test_main_success_when_parsers_match(self) -> None:
        """Validate main success when parsers match behavior."""
        yaml_path = Path("/tmp/fake-agentless-schema.yaml")
        with mock.patch.object(self.mod, "_default_yaml_path", return_value=yaml_path), mock.patch.object(
            self.mod,
            "_load_yaml_with_pyyaml",
            return_value={"ok": True},
        ), mock.patch.object(
            self.mod,
            "_load_yaml_with_ruby",
            return_value={"ok": True},
        ):
            rc = self.mod.main()
        self.assertEqual(0, rc)

    def test_main_returns_mismatch_error(self) -> None:
        """Validate main returns mismatch error behavior."""
        yaml_path = Path("/tmp/fake-agentless-schema.yaml")
        with mock.patch.object(self.mod, "_default_yaml_path", return_value=yaml_path), mock.patch.object(
            self.mod,
            "_load_yaml_with_pyyaml",
            return_value={"ok": True},
        ), mock.patch.object(
            self.mod,
            "_load_yaml_with_ruby",
            return_value={"ok": False},
        ):
            rc = self.mod.main()
        self.assertEqual(1, rc)

    def test_main_returns_runtime_error_when_pyyaml_fails(self) -> None:
        """Validate main returns runtime error when pyyaml fails behavior."""
        yaml_path = Path("/tmp/fake-agentless-schema.yaml")
        with mock.patch.object(self.mod, "_default_yaml_path", return_value=yaml_path), mock.patch.object(
            self.mod,
            "_load_yaml_with_pyyaml",
            side_effect=RuntimeError("missing pyyaml"),
        ):
            rc = self.mod.main()
        self.assertEqual(2, rc)


class SyncAgentlessSchemaTests(unittest.TestCase):
    """Test case group covering SyncAgentlessSchemaTests behaviors."""
    @classmethod
    def setUpClass(cls) -> None:
        """Execute setUpClass lifecycle behavior."""
        cls.mod = _load_module(
            "sync_agentless_schema_mod",
            "tools/core/schemas/sync_agentless_schema.py",
        )

    def test_render_json_trailing_newline(self) -> None:
        """Validate render json trailing newline behavior."""
        out = self.mod.render_json({"a": 1})
        self.assertTrue(out.endswith("\n"))
        self.assertIn('"a": 1', out)
        self.assertEqual({"a": 1}, json.loads(out))

    def test_load_yaml_prefers_pyyaml_and_falls_back_to_ruby(self) -> None:
        """Validate load yaml prefers pyyaml and falls back to ruby behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            yaml_path = Path(tmp) / "schema.yaml"
            yaml_path.write_text("a: 1\n", encoding="utf-8")

            with mock.patch.object(
                self.mod,
                "_load_yaml_with_pyyaml",
                side_effect=RuntimeError("no pyyaml"),
            ), mock.patch.object(
                self.mod,
                "_load_yaml_with_ruby",
                return_value={"a": 1},
            ) as ruby_loader:
                out = self.mod.load_yaml(yaml_path)
                self.assertEqual({"a": 1}, out)
                ruby_loader.assert_called_once_with(yaml_path)

    def test_load_yaml_raises_when_both_backends_fail(self) -> None:
        """Validate load yaml raises when both backends fail behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            yaml_path = Path(tmp) / "schema.yaml"
            yaml_path.write_text("a: 1\n", encoding="utf-8")

            with mock.patch.object(
                self.mod,
                "_load_yaml_with_pyyaml",
                side_effect=RuntimeError("no pyyaml"),
            ), mock.patch.object(
                self.mod,
                "_load_yaml_with_ruby",
                side_effect=RuntimeError("no ruby"),
            ):
                with self.assertRaises(RuntimeError):
                    self.mod.load_yaml(yaml_path)

    def test_load_yaml_falls_back_when_pyyaml_raises_non_runtime_error(self) -> None:
        """Validate load yaml falls back when pyyaml raises non runtime error behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            yaml_path = Path(tmp) / "schema.yaml"
            yaml_path.write_text("a: 1\n", encoding="utf-8")

            with mock.patch.object(
                self.mod,
                "_load_yaml_with_pyyaml",
                side_effect=ValueError("bad yaml"),
            ), mock.patch.object(
                self.mod,
                "_load_yaml_with_ruby",
                return_value={"a": 1},
            ) as ruby_loader:
                out = self.mod.load_yaml(yaml_path)
                self.assertEqual({"a": 1}, out)
                ruby_loader.assert_called_once_with(yaml_path)

    def test_main_check_and_update_paths(self) -> None:
        """Validate main check and update paths behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            yaml_path = Path(tmp) / "agentless-schema.yaml"
            json_path = Path(tmp) / "agentless-schema.json"
            yaml_path.write_text("placeholder", encoding="utf-8")

            with mock.patch.object(self.mod, "load_yaml", return_value={"v": 1}):
                args_update = types.SimpleNamespace(
                    yaml_path=yaml_path,
                    json_path=json_path,
                    check=False,
                )
                with mock.patch.object(self.mod, "parse_args", return_value=args_update):
                    rc_update = self.mod.main()
                self.assertEqual(0, rc_update)
                self.assertEqual({"v": 1}, json.loads(json_path.read_text(encoding="utf-8")))

                args_check_ok = types.SimpleNamespace(
                    yaml_path=yaml_path,
                    json_path=json_path,
                    check=True,
                )
                with mock.patch.object(self.mod, "parse_args", return_value=args_check_ok):
                    rc_check_ok = self.mod.main()
                self.assertEqual(0, rc_check_ok)

                json_path.write_text(json.dumps({"v": 2}), encoding="utf-8")
                args_check_bad = types.SimpleNamespace(
                    yaml_path=yaml_path,
                    json_path=json_path,
                    check=True,
                )
                with mock.patch.object(self.mod, "parse_args", return_value=args_check_bad):
                    rc_check_bad = self.mod.main()
                self.assertEqual(1, rc_check_bad)

    def test_load_json_accepts_utf8_bom(self) -> None:
        """Validate load json accepts utf8 bom behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "schema.json"
            # UTF-8 BOM + valid JSON payload.
            json_path.write_bytes(b"\xef\xbb\xbf{\"ok\": true}")
            loaded = self.mod.load_json(json_path)
            self.assertEqual({"ok": True}, loaded)


class CheckModuleVersionsTests(unittest.TestCase):
    """Test case group covering CheckModuleVersionsTests behaviors."""
    @classmethod
    def setUpClass(cls) -> None:
        """Execute setUpClass lifecycle behavior."""
        cls.mod = _load_module(
            "check_module_versions_mod",
            "tools/dev/check_module_versions.py",
        )

    def setUp(self) -> None:
        # Synthetic module versions must not depend on the runner's release tag.
        github_ref = mock.patch.dict(os.environ, {"GITHUB_REF": ""})
        github_ref.start()
        self.addCleanup(github_ref.stop)

    def test_main_checks_release_tag_against_aligned_versions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "MODULE.bazel").write_text(
                'module(name = "datadog-rules-test-optimization", version = "1.2.3")\n',
                encoding="utf-8",
            )
            for language in ("go", "python", "java", "nodejs", "dotnet", "ruby"):
                module_dir = root / "modules" / language
                module_dir.mkdir(parents=True)
                (module_dir / "MODULE.bazel").write_text(
                    f'module(name = "datadog-rules-test-optimization-{language}", version = "1.2.3")\n'
                    'bazel_dep(name = "datadog-rules-test-optimization", version = "1.2.3")\n',
                    encoding="utf-8",
                )
            common_dir = root / "tools" / "core"
            common_dir.mkdir(parents=True)
            (common_dir / "common_utils.bzl").write_text(
                'RULES_VERSION = "1.2.3"\nUPLOADER_VERSION = "1.2.3"\n',
                encoding="utf-8",
            )
            for example in ("single_service", "multi_service"):
                example_dir = root / "examples" / example
                example_dir.mkdir(parents=True)
                (example_dir / "MODULE.bazel").write_text(
                    'bazel_dep(name = "datadog-rules-test-optimization", version = "1.2.3")\n',
                    encoding="utf-8",
                )

            cases = (
                ("", 0),
                ("refs/heads/main", 0),
                ("refs/heads/v1.2.4", 0),
                ("refs/pull/123/merge", 0),
                ("refs/tags/v1.2.3", 0),
                ("refs/tags/v1.2.4", 1),
                ("refs/tags/v2.0.0", 1),
                ("refs/tags/1.2.3", 1),
                ("refs/tags/v1.2", 1),
                ("refs/tags/v1.2.3-rc.1", 1),
                ("refs/tags/", 1),
            )
            for ref, expected_status in cases:
                with (
                    self.subTest(ref=ref),
                    mock.patch.object(self.mod, "_repo_root", return_value=root),
                    mock.patch.dict(os.environ, {"GITHUB_REF": ref}),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    self.assertEqual(expected_status, self.mod.main())
                    if expected_status:
                        self.assertIn("release tag mismatch", stderr.getvalue())
                        self.assertIn(ref, stderr.getvalue())
                        self.assertIn("refs/tags/v1.2.3", stderr.getvalue())

    def test_extract_module_version(self) -> None:
        """Validate extract module version behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            module_file = Path(tmp) / "MODULE.bazel"
            module_file.write_text(
                'module(\n    name = "demo",\n    version = "1.2.3",\n)\n',
                encoding="utf-8",
            )
            self.assertEqual("1.2.3", self.mod._extract_module_version(module_file))

    def test_extract_module_version_inline(self) -> None:
        """Validate extract module version inline behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            module_file = Path(tmp) / "MODULE.bazel"
            module_file.write_text(
                'module(name = "demo", compatibility_level = 1, version = "2.0.1")\n',
                encoding="utf-8",
            )
            self.assertEqual("2.0.1", self.mod._extract_module_version(module_file))

    def test_extract_module_version_with_comments_and_nested_parentheses(self) -> None:
        """Validate extract module version with comments and nested parentheses behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            module_file = Path(tmp) / "MODULE.bazel"
            module_file.write_text(
                "\n".join(
                    [
                        "module(",
                        '    name = "demo",  # comment with ) should be ignored',
                        '    repo_name = "demo(with-paren)",',
                        '    version = "3.4.5",',
                        ")",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual("3.4.5", self.mod._extract_module_version(module_file))

    def test_extract_bazel_dep_version(self) -> None:
        """Validate extract bazel dep version behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            module_file = Path(tmp) / "MODULE.bazel"
            module_file.write_text(
                "\n".join(
                    [
                        'module(name = "demo-go", version = "1.2.3")',
                        'bazel_dep(name = "datadog-rules-test-optimization", version = "1.2.3")',
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                "1.2.3",
                self.mod._extract_bazel_dep_version(
                    module_file,
                    "datadog-rules-test-optimization",
                ),
            )

    def test_extract_bazel_dep_version_multiline_with_comments(self) -> None:
        """Validate extract bazel dep version multiline with comments behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            module_file = Path(tmp) / "MODULE.bazel"
            module_file.write_text(
                "\n".join(
                    [
                        'module(name = "demo-go", version = "1.2.3")',
                        "bazel_dep(",
                        '    name = "datadog-rules-test-optimization",',
                        '    # comment with ) should not end the call',
                        '    version = "9.9.9",',
                        ")",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                "9.9.9",
                self.mod._extract_bazel_dep_version(
                    module_file,
                    "datadog-rules-test-optimization",
                ),
            )

    def test_extract_starlark_string_constant(self) -> None:
        """Validate extract starlark string constant behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            bzl_file = Path(tmp) / "common_utils.bzl"
            bzl_file.write_text(
                'RULES_VERSION = "1.2.3"\nUPLOADER_VERSION = "2.0.0"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                "1.2.3",
                self.mod._extract_starlark_string_constant(bzl_file, "RULES_VERSION"),
            )
            self.assertEqual(
                "2.0.0",
                self.mod._extract_starlark_string_constant(bzl_file, "UPLOADER_VERSION"),
            )

    def test_extract_starlark_string_constant_missing_raises(self) -> None:
        """Validate extract starlark string constant missing raises behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            bzl_file = Path(tmp) / "common_utils.bzl"
            bzl_file.write_text("RULES_VERSION = 123\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.mod._extract_starlark_string_constant(bzl_file, "RULES_VERSION")

    def test_extract_module_version_missing_raises(self) -> None:
        """Validate extract module version missing raises behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            module_file = Path(tmp) / "MODULE.bazel"
            module_file.write_text('module(name = "demo")\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                self.mod._extract_module_version(module_file)

    def test_extract_core_dep_missing_raises(self) -> None:
        """Validate extract core dep missing raises behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            module_file = Path(tmp) / "MODULE.bazel"
            module_file.write_text(
                'module(name = "demo-go", version = "1.2.3")\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                self.mod._extract_bazel_dep_version(
                    module_file,
                    "datadog-rules-test-optimization",
                )

    def test_main_reports_version_mismatch(self) -> None:
        """Validate main reports version mismatch behavior."""
        with mock.patch.object(
            self.mod,
            "_extract_module_version",
            side_effect=["1.2.3", "1.2.4", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3"],
        ), mock.patch.object(
            self.mod,
            "_extract_bazel_dep_version",
            side_effect=["1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3"],
        ):
            self.assertEqual(1, self.mod.main())

    def test_main_reports_parse_errors(self) -> None:
        """Validate main reports parse errors behavior."""
        with mock.patch.object(
            self.mod,
            "_extract_module_version",
            side_effect=ValueError("bad module"),
        ):
            self.assertEqual(2, self.mod.main())

    def test_extract_call_args_blocks_handles_triple_quoted_strings(self) -> None:
        """Validate extract call args blocks handles triple quoted strings behavior."""
        text = "\n".join(
            [
                "module(",
                '    name = "demo",',
                '    doc = """',
                "line with ) and # should be ignored",
                '""",',
                '    version = "1.2.3",',
                ")",
            ]
        )
        blocks = self.mod._extract_call_args_blocks(text, "module")
        self.assertEqual(1, len(blocks))
        self.assertIn('version = "1.2.3"', blocks[0])

    def test_main_reports_semver_errors(self) -> None:
        """Validate main reports semver errors behavior."""
        with mock.patch.object(
            self.mod,
            "_extract_module_version",
            side_effect=["1.2", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3"],
        ), mock.patch.object(
            self.mod,
            "_extract_bazel_dep_version",
            side_effect=["1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3", "1.2.3"],
        ), mock.patch.object(
            self.mod,
            "_extract_starlark_string_constant",
            side_effect=["1.2.3", "2.0"],
        ):
            self.assertEqual(1, self.mod.main())


class CheckBazelversionSyncTests(unittest.TestCase):
    """Test case group covering CheckBazelversionSyncTests behaviors."""

    @classmethod
    def setUpClass(cls) -> None:
        """Execute setUpClass lifecycle behavior."""
        cls.mod = _load_module(
            "check_bazelversion_sync_mod",
            "tools/dev/check_bazelversion_sync.py",
        )

    def _write_bazelversion_tree(
        self,
        repo_root: Path,
        root_version: str = "8.5.1",
        overrides: Optional[dict[str, str]] = None,
    ) -> None:
        """Create a synthetic repo layout for bazelversion parity checks."""
        overrides = overrides or {}
        (repo_root / ".bazelversion").write_text(root_version, encoding="utf-8")
        for language in self.mod._COMPANION_LANGUAGES:
            module_dir = repo_root / "modules" / language
            module_dir.mkdir(parents=True, exist_ok=True)
            version = overrides.get(language, root_version)
            (module_dir / ".bazelversion").write_text(version, encoding="utf-8")

    def test_main_accepts_matching_versions(self) -> None:
        """Validate main accepts matching versions behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            self._write_bazelversion_tree(repo_root)
            with mock.patch.object(self.mod, "_repo_root", return_value=repo_root):
                self.assertEqual(0, self.mod.main())

    def test_main_reports_mismatch(self) -> None:
        """Validate main reports mismatch behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            self._write_bazelversion_tree(
                repo_root,
                overrides={"ruby": "8.4.1"},
            )
            with mock.patch.object(self.mod, "_repo_root", return_value=repo_root):
                self.assertEqual(1, self.mod.main())


class LintUploaderTemplatesTests(unittest.TestCase):
    """Test case group covering LintUploaderTemplatesTests behaviors."""
    @classmethod
    def setUpClass(cls) -> None:
        """Execute setUpClass lifecycle behavior."""
        cls.mod = _load_module(
            "lint_uploader_templates_mod",
            "tools/dev/lint_uploader_templates.py",
        )

    def test_normalize_bash_replaces_tokens(self) -> None:
        """Validate normalize bash replaces tokens behavior."""
        normalized = self.mod._normalize_bash_template_for_lint(
            "A=__DDTPL_ALPHA__\nB=__DDTPL_BETA__\n"
        )
        self.assertNotIn("__DDTPL_ALPHA__", normalized)
        self.assertNotIn("__DDTPL_BETA__", normalized)
        self.assertIn("A=0", normalized)

    def test_lint_batch_template_checks_required_marker(self) -> None:
        """Validate lint batch template checks required marker behavior."""
        with self.assertRaises(RuntimeError):
            self.mod._lint_batch_template("@echo off\n")

    def test_lint_batch_template_accepts_expected_shape(self) -> None:
        """Validate lint batch template accepts expected shape behavior."""
        self.mod._lint_batch_template(
            "@echo off\n"
            "powershell.exe -File \"%SCRIPT_DIR%__DDTPL_PS_NAME__\" %*\n"
            "exit /b %ERRORLEVEL%\n"
        )

    def test_lint_batch_template_requires_argument_forwarding(self) -> None:
        """Validate Windows launcher keeps Bazel-run CLI args for the PowerShell uploader."""
        with self.assertRaises(RuntimeError):
            self.mod._lint_batch_template(
                "@echo off\n"
                "powershell.exe -File \"%SCRIPT_DIR%__DDTPL_PS_NAME__\"\n"
                "exit /b %ERRORLEVEL%\n"
            )

    def test_main_lints_legacy_runtimes_and_python_launchers(self) -> None:
        """Keep both rollout implementations covered by the lint entrypoint."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            core = repo / "tools" / "core"
            core.mkdir(parents=True)
            for name in (
                "uploader_bash_runtime.sh.tpl",
                "uploader_python_launcher.sh.tpl",
            ):
                (core / name).write_text(
                    "#!/usr/bin/env bash\necho __DDTPL_VALUE__\n",
                    encoding="utf-8",
                )
            for name in (
                "uploader_powershell_runtime.ps1.tpl",
                "uploader_python_launcher.ps1.tpl",
            ):
                (core / name).write_text(
                    "Write-Output __DDTPL_VALUE__\n",
                    encoding="utf-8",
                )
            (core / "uploader_batch_runtime.bat.tpl").write_text(
                "@echo off\n"
                "powershell.exe -File \"%SCRIPT_DIR%__DDTPL_PS_NAME__\" %*\n"
                "exit /b %ERRORLEVEL%\n",
                encoding="utf-8",
            )

            with mock.patch.object(
                self.mod,
                "_repo_root",
                return_value=repo,
            ), mock.patch.object(self.mod, "_run") as run, mock.patch.object(
                sys,
                "argv",
                ["lint_uploader_templates.py"],
            ):
                self.assertEqual(0, self.mod.main())

            shellcheck_calls = [
                call
                for call in run.call_args_list
                if call.args[0][0] == "shellcheck"
            ]
            powershell_calls = [
                call
                for call in run.call_args_list
                if call.args[0][0] == "pwsh"
            ]
            self.assertEqual(2, len(shellcheck_calls))
            self.assertEqual(2, len(powershell_calls))


class RuntimeTemplateParityTests(unittest.TestCase):
    """Test case group covering RuntimeTemplateParityTests behaviors."""
    @staticmethod
    def _extract_text_block(text: str, start: str, end: str) -> str:
        """Extract a contiguous text block by marker strings."""
        start_index = text.index(start)
        end_index = text.index(end, start_index)
        return text[start_index:end_index]

    @staticmethod
    def _extract_starlark_fingerprint_alphabet(sync_text: str) -> str:
        """Internal helper for extract starlark fingerprint alphabet behavior."""
        match = re.search(
            r'_FINGERPRINT_ALPHABET\s*=\s*("(?:[^"\\]|\\.)*")',
            sync_text,
        )
        if match is None:
            raise AssertionError("unable to locate _FINGERPRINT_ALPHABET in sync file")
        return ast.literal_eval(match.group(1))

    @staticmethod
    def _extract_bash_fingerprint_alphabet(bash_text: str) -> str:
        """Internal helper for extract bash fingerprint alphabet behavior."""
        marker = "local alphabet=$'"
        start = bash_text.find(marker)
        if start < 0:
            raise AssertionError("unable to locate bash fingerprint alphabet")

        i = start + len(marker)
        encoded_chars: list[str] = []
        while i < len(bash_text):
            ch = bash_text[i]
            if ch == "\\" and i + 1 < len(bash_text):
                encoded_chars.append(ch)
                encoded_chars.append(bash_text[i + 1])
                i += 2
                continue
            if ch == "'":
                encoded = "".join(encoded_chars)
                return bytes(encoded, "utf-8").decode("unicode_escape")
            encoded_chars.append(ch)
            i += 1
        raise AssertionError("unterminated bash fingerprint alphabet")

    @staticmethod
    def _extract_powershell_fingerprint_alphabet(powershell_text: str) -> str:
        """Internal helper for extract powershell fingerprint alphabet behavior."""
        match = re.search(r"\$alphabet\s*=\s*'([^\n]*)'", powershell_text)
        if match is None:
            raise AssertionError("unable to locate PowerShell fingerprint alphabet")
        return match.group(1).replace("''", "'")

    @staticmethod
    def _extract_python_fingerprint_alphabet(python_text: str) -> str:
        """Extract the Python runtime alphabet without importing uploader code."""
        tree = ast.parse(python_text)
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if any(
                isinstance(target, ast.Name)
                and target.id == "FINGERPRINT_ALPHABET"
                for target in node.targets
            ):
                value = ast.literal_eval(node.value)
                if isinstance(value, str):
                    return value
        raise AssertionError("unable to locate Python fingerprint alphabet")

    @staticmethod
    def _write_bep_staging_smoke_fixture(root: Path) -> Path:
        """Create a BEP + outputs.zip fixture for generated uploader smoke tests."""
        source_zip = root / "remote" / "outputs.zip"
        source_zip.parent.mkdir()
        test_payload = {
            "events": [
                {
                    "type": "test",
                    "content": {
                        "resource": "pkg.generated",
                        "meta": {},
                        "metrics": {},
                    },
                },
            ],
        }
        with zipfile.ZipFile(source_zip, "w") as archive:
            archive.writestr(
                "payloads/tests/span_events_generated_remote.json",
                json.dumps(test_payload) + "\n",
            )
            archive.writestr(
                "bazel_target_metadata.json",
                json.dumps({
                    "bazel.target": "//pkg:generated",
                    "bazel.go.payload_selection": "module",
                }),
            )

        bep = root / "freshness.bep.json"
        TestOptimizationDoctorTests._write_bep(
            bep,
            [
                {
                    "id": {"testResult": {"label": "//pkg:generated", "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "status": "PASSED",
                        "testActionOutput": [
                            {
                                "name": "outputs.zip",
                                "uri": source_zip.as_uri(),
                                "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "generated"],
                            },
                        ],
                    },
                },
            ],
        )
        return bep

    @staticmethod
    def _write_mixed_fresh_output_fixture(root: Path) -> tuple[Path, Path]:
        """Create valid, empty, and locally stale unmappable expected outputs."""
        unmappable_output = root / "bazel-testlogs" / "pkg" / "a_unmappable" / "test.outputs"
        valid_output = root / "bazel-testlogs" / "pkg" / "valid" / "test.outputs"
        empty_output = root / "bazel-testlogs" / "pkg" / "empty" / "test.outputs"
        unmappable_output.mkdir(parents=True)
        valid_output.mkdir(parents=True)
        empty_output.mkdir(parents=True)
        for output_dir, label in (
            (unmappable_output, "//pkg:a_unmappable"),
            (valid_output, "//pkg:valid"),
            (empty_output, "//pkg:empty"),
        ):
            (output_dir / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.target": label}),
                encoding="utf-8",
            )
        unmappable_payload_dir = unmappable_output / "payloads" / "tests"
        unmappable_payload_dir.mkdir(parents=True)
        (unmappable_payload_dir / "span_events_stale.json").write_text(
            json.dumps({
                "events": [{
                    "type": "test",
                    "content": {"resource": "pkg.stale", "meta": {}, "metrics": {}},
                }],
            }),
            encoding="utf-8",
        )
        payload_dir = valid_output / "payloads" / "tests"
        payload_dir.mkdir(parents=True)
        (payload_dir / "span_events_valid.json").write_text(
            json.dumps({
                "events": [{
                    "type": "test",
                    "content": {"resource": "pkg.valid", "meta": {}, "metrics": {}},
                }],
            }),
            encoding="utf-8",
        )
        bep = root / "freshness.bep.json"
        TestOptimizationDoctorTests._write_bep(
            bep,
            [
                {
                    "id": {
                        "testResult": {
                            "label": "//pkg:a_unmappable",
                            "run": 1,
                            "shard": 1,
                            "attempt": 1,
                        },
                    },
                    "testResult": {
                        "status": "PASSED",
                        "testActionOutput": [{"name": "test.log", "uri": "file:///tmp/test.log"}],
                    },
                },
                TestOptimizationDoctorTests._bep_test_result(
                    "//pkg:empty",
                    empty_output.as_uri(),
                ),
                TestOptimizationDoctorTests._bep_test_result(
                    "//pkg:valid",
                    valid_output.as_uri(),
                ),
            ],
        )
        expected_targets = root / "expected_targets.json"
        expected_targets.write_text(
            json.dumps({
                "schema_version": 1,
                "targets": ["//pkg:a_unmappable", "//pkg:empty", "//pkg:missing", "//pkg:valid"],
            }),
            encoding="utf-8",
        )
        return bep, expected_targets

    @staticmethod
    def _write_signed_http_remote_only_bep(root: Path) -> Path:
        """Create a BEP fixture whose remote-only artifact URL contains secrets."""
        bep = root / "signed-http-remote-only.bep.json"
        TestOptimizationDoctorTests._write_bep(
            bep,
            [
                {
                    "id": {"testResult": {"label": "//pkg:remote_only", "run": 1, "shard": 1, "attempt": 1}},
                    "testResult": {
                        "status": "PASSED",
                        "testActionOutput": [
                            {
                                "name": "test.outputs",
                                "uri": "https://user:supersecret@example.test/outputs.zip?sig=secret-token#fragment",
                                "pathPrefix": ["bazel-out", "k8-fastbuild", "testlogs", "pkg", "remote_only"],
                            },
                        ],
                    },
                },
            ],
        )
        return bep

    @staticmethod
    def _write_non_sibling_runtime_runfiles(root: Path) -> Path:
        """Create runfiles with helper and doctor runtime at independent rlocs."""
        runfiles_dir = root / "runtime.runfiles"
        for rloc, source_rloc in [
            (_BEP_ARTIFACT_STAGE_HELPER_RLOC, _BEP_ARTIFACT_STAGE_HELPER_RLOC),
            (_NON_SIBLING_DOCTOR_RUNTIME_RLOC, _DOCTOR_RUNTIME_RLOC),
            ("tools/core/topt_runtime/__init__.py", "tools/core/topt_runtime/__init__.py"),
            ("tools/core/topt_runtime/log_levels.py", "tools/core/topt_runtime/log_levels.py"),
            ("tools/core/topt_runtime/bep_execution.py", "tools/core/topt_runtime/bep_execution.py"),
        ]:
            dest = runfiles_dir / rloc
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_runfile(source_rloc).read_bytes())
        return runfiles_dir

    @staticmethod
    def _generated_uploader_smoke_env(root: Path, runfiles_dir: Path) -> dict[str, str]:
        """Build a clean environment for generated uploader smoke tests."""
        env = os.environ.copy()
        env.update({
            "BUILD_WORKSPACE_DIRECTORY": str(root),
            "DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE": "bep",
            "DD_TEST_OPTIMIZATION_DEBUG": "1",
            "DD_TEST_OPTIMIZATION_MAX_WAIT_SEC": "0",
            "DD_TEST_OPTIMIZATION_QUIESCENT_SEC": "0",
            "DD_TEST_OPTIMIZATION_REMOTE_ARTIFACTS": "download",
            "PYTHON": sys.executable,
            "RUNFILES_DIR": str(runfiles_dir),
            "TESTLOGS_DIR": str(root / "bazel-testlogs"),
        })
        env.pop("RUNFILES_MANIFEST_FILE", None)
        return env

    def _run_local_test_upload(
        self,
        runtime: str,
        payload: dict[str, object],
        responder,
        *,
        extra_args: tuple[str, ...] = (),
        debug: bool = False,
        gzip_enabled: bool,
        keep_payloads: bool = True,
        read_only_parent: bool = False,
        read_only_source: bool = False,
    ) -> tuple[
        subprocess.CompletedProcess[str],
        list[dict[str, object]],
        Optional[dict[str, object]],
    ]:
        """Run one generated uploader against a recording local test intake."""
        bash = _require_functional_bash(self)
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated uploader parity")
        _require_command(self, "jq", "jq is required for oversized Bash payload splitting")

        root = Path(tempfile.mkdtemp())
        payload_dir = root / "bazel-testlogs" / "pkg" / "test" / "test.outputs" / "payloads" / "tests"
        source = payload_dir / "span_events_generated.json"
        try:
            payload_dir.mkdir(parents=True)
            source.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            if read_only_source:
                source.chmod(0o444)
            if read_only_parent:
                payload_dir.chmod(0o555)
            runfiles_dir = root / "empty.runfiles"
            runfiles_dir.mkdir()

            if runtime == "Bash":
                generated = root / "generated_uploader.sh"
                generated.write_text(
                    _render_uploader_runtime_template(
                        "tools/core/uploader_bash_runtime.sh.tpl",
                        fail_on_error=True,
                        curl_retry_flags="--retry 1 --retry-delay 0 --retry-connrefused",
                    ),
                    encoding="utf-8",
                )
                generated.chmod(0o755)
                command = [bash, str(generated), "--allow-cached-payload-uploads", *extra_args]
            elif runtime == "PowerShell":
                generated = root / "generated_uploader.ps1"
                generated.write_text(
                    _render_uploader_runtime_template(
                        "tools/core/uploader_powershell_runtime.ps1.tpl",
                        fail_on_error=True,
                    ),
                    encoding="utf-8",
                )
                command = [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-File",
                    str(generated),
                    "--allow-cached-payload-uploads",
                    *extra_args,
                ]
            else:
                raise AssertionError(f"unknown uploader runtime: {runtime}")

            env = os.environ.copy()
            env.update({
                "BUILD_WORKSPACE_DIRECTORY": str(root),
                "DD_TEST_OPTIMIZATION_DEBUG": "1" if debug else "0",
                "DD_TEST_OPTIMIZATION_GZIP": "1" if gzip_enabled else "0",
                "DD_TEST_OPTIMIZATION_KEEP_PAYLOADS": "1" if keep_payloads else "0",
                "DD_TEST_OPTIMIZATION_MAX_WAIT_SEC": "0",
                "DD_TEST_OPTIMIZATION_QUIESCENT_SEC": "0",
                "RUNFILES_DIR": str(runfiles_dir),
                "TESTLOGS_DIR": str(root / "bazel-testlogs"),
            })
            env.pop("DD_API_KEY", None)
            env.pop("RUNFILES_MANIFEST_FILE", None)

            with _serve_test_uploads(responder) as (base_url, records):
                env["DD_TEST_OPTIMIZATION_AGENT_URL"] = base_url
                result = subprocess.run(
                    command,
                    cwd=root,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=45,
                    check=False,
                )
                retained_payload = None
                if source.is_file():
                    retained_payload = json.loads(source.read_text(encoding="utf-8"))
                return result, list(records), retained_payload
        finally:
            if read_only_parent and payload_dir.exists():
                payload_dir.chmod(0o755)
            if read_only_source and source.exists():
                source.chmod(0o600)
            _cleanup_tempdir_with_windows_retry(root)

    @staticmethod
    def _large_test_payload(*, event_count: int, blob_bytes: int) -> dict[str, object]:
        """Build an oversized payload without checking a large fixture into the repo."""
        return {
            "custom_envelope": {"preserved": True},
            "events": [
                {
                    "content": {
                        "meta": {"blob": "x" * blob_bytes, "event.id": f"event-{index}"},
                        "metrics": {},
                        "resource": f"pkg.test.{index}",
                    },
                    "type": "test",
                }
                for index in range(event_count)
            ],
            "metadata": {"*": {"language": "python", "library_version": "test"}},
            "version": 1,
        }

    def test_generated_uploaders_log_failed_test_upload_details(self) -> None:
        """Expose bounded response bodies and wire sizes without debug mode."""
        payload = self._large_test_payload(event_count=1, blob_bytes=64)

        def reject(_payload, _records):
            return 413, {"error": "payload too large"}

        for runtime in ("Bash", "PowerShell"):
            for gzip_enabled in (False, True):
                with self.subTest(runtime=runtime, gzip=gzip_enabled):
                    result, records, retained_payload = self._run_local_test_upload(
                        runtime,
                        payload,
                        reject,
                        gzip_enabled=gzip_enabled,
                    )
                    output = result.stdout + result.stderr
                    self.assertNotEqual(0, result.returncode, output)
                    self.assertIsNotNone(retained_payload)
                    self.assertGreaterEqual(len(records), 1)
                    self.assertIn("http=413", output)
                    self.assertIn("uncompressed_bytes=", output)
                    self.assertIn("transmitted_bytes=", output)
                    self.assertIn("response_body='{\"error\":\"payload too large\"}'", output)
                    self.assertIn(
                        "encoding=gzip" if gzip_enabled else "encoding=identity",
                        output,
                    )
                    self.assertIn(
                        "compressed_bytes=" if gzip_enabled else "compressed_bytes=none",
                        output,
                    )

    def test_generated_uploaders_split_large_test_payloads_and_retry_parts(self) -> None:
        """Split before transport while preserving order, envelope, gzip, and retry isolation."""
        payload = self._large_test_payload(event_count=4, blob_bytes=1_300_000)

        def retry_second_part(candidate, records):
            event_ids = [event["content"]["meta"]["event.id"] for event in candidate["events"]]
            prior_attempts = sum(
                1
                for record in records
                if [event["content"]["meta"]["event.id"] for event in record["payload"]["events"]]
                == event_ids
            )
            if event_ids == ["event-2", "event-3"] and prior_attempts == 0:
                return 503, {"error": "retry this part"}
            return 200, {}

        for runtime in ("Bash", "PowerShell"):
            for gzip_enabled in (False, True):
                with self.subTest(runtime=runtime, gzip=gzip_enabled):
                    result, records, retained_payload = self._run_local_test_upload(
                        runtime,
                        payload,
                        retry_second_part,
                        gzip_enabled=gzip_enabled,
                        keep_payloads=False,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(0, result.returncode, output)
                    self.assertIsNone(retained_payload)
                    self.assertIn("parts=2", output)
                    successful = [record for record in records if record["status"] == 200]
                    self.assertEqual(2, len(successful), records)
                    event_ids = [
                        event["content"]["meta"]["event.id"]
                        for record in successful
                        for event in record["payload"]["events"]
                    ]
                    self.assertEqual([f"event-{index}" for index in range(4)], event_ids)
                    for record in records:
                        self.assertLessEqual(record["decoded_bytes"], 4_500_000)
                        self.assertEqual({"preserved": True}, record["payload"]["custom_envelope"])
                        self.assertEqual(1, record["payload"]["version"])
                        self.assertEqual("gzip" if gzip_enabled else "", record["encoding"])
                    first_part_attempts = [
                        record
                        for record in records
                        if record["payload"]["events"][0]["content"]["meta"]["event.id"] == "event-0"
                    ]
                    self.assertEqual(1, len(first_part_attempts), records)

    def test_generated_uploaders_dry_run_validates_split_without_uploading(self) -> None:
        """Use the real split preparation during dry-run without sending data."""
        payload = self._large_test_payload(event_count=4, blob_bytes=1_300_000)

        def accept(_payload, _records):
            return 200, {}

        for runtime in ("Bash", "PowerShell"):
            with self.subTest(runtime=runtime):
                result, records, retained_payload = self._run_local_test_upload(
                    runtime,
                    payload,
                    accept,
                    extra_args=("--dry-run",),
                    gzip_enabled=True,
                )
                output = result.stdout + result.stderr
                self.assertEqual(0, result.returncode, output)
                self.assertIsNotNone(retained_payload)
                self.assertEqual([], records)
                self.assertIn("dry-run would split test payload", output)
                self.assertIn("into 2 parts", output)

    def test_generated_uploaders_validate_enrichment_during_upload(self) -> None:
        """Validate the enriched outbound body without a separate dry-run pass."""
        payload = self._large_test_payload(event_count=1, blob_bytes=64)

        def accept(_payload, _records):
            return 200, {}

        for runtime in ("Bash", "PowerShell"):
            with self.subTest(runtime=runtime, result="valid-default-logging"):
                result, records, retained_payload = self._run_local_test_upload(
                    runtime,
                    payload,
                    accept,
                    extra_args=("--validate-enrichment", "--expected-enriched-tag=event.id"),
                    gzip_enabled=True,
                    keep_payloads=False,
                    read_only_parent=True,
                )
                output = result.stdout + result.stderr
                self.assertEqual(0, result.returncode, output)
                self.assertIsNone(retained_payload)
                self.assertEqual(1, len(records), records)
                self.assertNotIn("validated enriched test payload", output)

            with self.subTest(runtime=runtime, result="valid-debug-logging"):
                result, records, retained_payload = self._run_local_test_upload(
                    runtime,
                    payload,
                    accept,
                    extra_args=("--validate-enrichment", "--expected-enriched-tag=event.id"),
                    debug=True,
                    gzip_enabled=True,
                    keep_payloads=False,
                    read_only_parent=True,
                )
                output = result.stdout + result.stderr
                self.assertEqual(0, result.returncode, output)
                self.assertIsNone(retained_payload)
                self.assertEqual(1, len(records), records)
                self.assertIn("validated enriched test payload", output)
                self.assertNotIn("dry-run validated enriched test payload", output)

            with self.subTest(runtime=runtime, result="missing-tag"):
                result, records, retained_payload = self._run_local_test_upload(
                    runtime,
                    payload,
                    accept,
                    extra_args=("--validate-enrichment", "--expected-enriched-tag=missing.tag"),
                    gzip_enabled=True,
                    keep_payloads=False,
                )
                output = result.stdout + result.stderr
                self.assertNotEqual(0, result.returncode, output)
                self.assertIsNotNone(retained_payload)
                self.assertEqual([], records)
                self.assertIn("missing expected tag(s): missing.tag", output)

    def test_generated_uploaders_retry_only_failed_split_parts(self) -> None:
        """Persist and retry only rejected parts after reporting aggregate failure."""
        payload = self._large_test_payload(event_count=4, blob_bytes=1_300_000)

        def reject_second_part(candidate, _records):
            first_id = candidate["events"][0]["content"]["meta"]["event.id"]
            if first_id == "event-2":
                return 503, {"error": "persistent part failure"}
            return 200, {}

        for runtime in ("Bash", "PowerShell"):
            with self.subTest(runtime=runtime):
                result, records, retained_payload = self._run_local_test_upload(
                    runtime,
                    payload,
                    reject_second_part,
                    gzip_enabled=True,
                    keep_payloads=False,
                    read_only_parent=True,
                    read_only_source=True,
                )
                output = result.stdout + result.stderr
                self.assertNotEqual(0, result.returncode, output)
                self.assertIsNotNone(retained_payload)
                first_part = [
                    record
                    for record in records
                    if record["payload"]["events"][0]["content"]["meta"]["event.id"] == "event-0"
                ]
                failed_part = [
                    record
                    for record in records
                    if record["payload"]["events"][0]["content"]["meta"]["event.id"] == "event-2"
                ]
                self.assertEqual(1, len(first_part), records)
                self.assertEqual(200, first_part[0]["status"])
                self.assertGreaterEqual(len(failed_part), 2, records)
                self.assertTrue(all(record["status"] == 503 for record in failed_part))
                self.assertIn("part=2/2", output)
                self.assertIn("persistent part failure", output)
                self.assertIn("retained 1 failed split payload part(s) for retry", output)
                assert retained_payload is not None
                retained_ids = [
                    event["content"]["meta"]["event.id"]
                    for event in retained_payload["events"]
                ]
                self.assertEqual(["event-2", "event-3"], retained_ids)

                retry_result, retry_records, retry_payload = self._run_local_test_upload(
                    runtime,
                    retained_payload,
                    lambda _candidate, _records: (200, {}),
                    gzip_enabled=True,
                    keep_payloads=False,
                )
                retry_output = retry_result.stdout + retry_result.stderr
                self.assertEqual(0, retry_result.returncode, retry_output)
                self.assertIsNone(retry_payload)
                retried_ids = [
                    event["content"]["meta"]["event.id"]
                    for record in retry_records
                    for event in record["payload"]["events"]
                ]
                self.assertEqual(["event-2", "event-3"], retried_ids)

    def test_generated_uploaders_reject_unsplittable_single_event(self) -> None:
        """Reject one event above the hard intake limit without making a request."""
        payload = self._large_test_payload(event_count=1, blob_bytes=5_100_000)

        def accept(_payload, _records):
            return 200, {}

        for runtime in ("Bash", "PowerShell"):
            with self.subTest(runtime=runtime):
                result, records, retained_payload = self._run_local_test_upload(
                    runtime,
                    payload,
                    accept,
                    gzip_enabled=False,
                )
                output = result.stdout + result.stderr
                self.assertNotEqual(0, result.returncode, output)
                self.assertIsNotNone(retained_payload)
                self.assertEqual([], records)
                self.assertIn("single_event_too_large", output)

    def _assert_uploader_report_success(self, report_path: Path, bep_path: Path, staging_dir: Path) -> None:
        """Validate a successful generated uploader machine-readable report."""
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(1, report["schema_version"])
        self.assertEqual("dd-test-optimization-uploader", report["tool"])
        self.assertEqual("ok", report["status"])
        self.assertEqual(0, report["exit_code"])
        self.assertEqual("ok", report["result"]["status"])
        self.assertEqual("upload_skipped_dry_run", report["result"]["reason_code"])
        self.assertFalse(report["upload"]["attempted"])
        self.assertTrue(report["upload"]["dry_run"])
        self.assertTrue(report["config"]["dry_run"])
        self.assertEqual("bep", report["config"]["artifact_source"])
        self.assertEqual("download", report["config"]["remote_artifacts"])
        self.assertEqual("bep", report["config"]["freshness_source"])
        self.assertEqual("required", report["config"]["freshness_mode"])
        self.assertEqual([str(bep_path)], report["bep"]["files"])
        self.assertEqual("bep", report["bep"]["freshness_selected_source"])
        self.assertEqual(1, report["bep"]["eligible_outputs"])
        self.assertEqual(str(staging_dir), report["artifacts"]["staging_dir"])
        self.assertEqual(1, report["artifacts"]["selected_remote_artifacts"])
        self.assertEqual(1, report["artifacts"]["staged_remote_artifacts"])
        self.assertEqual(1, report["artifacts"]["staged_testlogs_dirs"])
        self.assertEqual(1, report["payloads"]["test_outputs_dirs"])
        self.assertEqual(1, report["payloads"]["discovered"]["tests"])
        self.assertEqual(1, report["payloads"]["tests"]["processed"])
        self.assertEqual(0, report["payloads"]["tests"]["failed"])
        self.assertEqual(0, report["payloads"]["tests"]["skipped"])
        self.assertEqual(0, report["payloads"]["coverage"]["processed"])
        self.assertEqual(0, report["payloads"]["telemetry"]["processed"])
        self.assertEqual(0, report["upload_failures"])

    def test_generated_uploaders_process_valid_payloads_before_reporting_partial_outputs(self) -> None:
        """Validate missing or empty outputs do not hide another valid expected output."""
        _require_command(self, "jq", "jq is required for Bash BEP freshness parsing")
        bash = _require_functional_bash(self)
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell execution")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bep, expected_targets = self._write_mixed_fresh_output_fixture(root)
            runfiles_dir = self._write_non_sibling_runtime_runfiles(root)
            env = self._generated_uploader_smoke_env(root, runfiles_dir)

            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_bash_runtime.sh.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                    expected_targets_file_path=str(expected_targets),
                    fail_on_error=True,
                ),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)

            generated_powershell = root / "generated_uploader.ps1"
            generated_powershell.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_powershell_runtime.ps1.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                    expected_targets_file_path=str(expected_targets),
                    fail_on_error=True,
                ),
                encoding="utf-8",
            )

            invocations = [
                (
                    "Bash",
                    [
                        bash,
                        str(generated_bash),
                    ],
                ),
                (
                    "PowerShell",
                    [
                        pwsh,
                        "-NoLogo",
                        "-NoProfile",
                        "-File",
                        str(generated_powershell),
                    ],
                ),
            ]
            for name, command in invocations:
                with self.subTest(runtime=name):
                    expected_targets.write_text(
                        json.dumps({
                            "schema_version": 1,
                            "targets": ["//pkg:a_unmappable", "//pkg:empty", "//pkg:missing", "//pkg:valid"],
                        }),
                        encoding="utf-8",
                    )
                    report = root / f"{name.lower()}-report.json"
                    result = subprocess.run(
                        [
                            *command,
                            "--bep-json",
                            str(bep),
                            "--freshness-source=bep",
                            "--freshness-mode=required",
                            "--report-json",
                            str(report),
                            "--dry-run",
                        ],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    output = result.stdout + result.stderr
                    self.assertNotEqual(0, result.returncode, output)
                    self.assertIn(
                        "no TestResult matched this target); continuing with other fresh outputs",
                        output,
                    )
                    self.assertIn("BEP required freshness skipped", output)
                    self.assertIn("fresh expected test output produced no uploadable payloads", output)
                    self.assertIn("//pkg:empty", output)
                    report_doc = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual("fail", report_doc["status"])
                    self.assertEqual("upload_failed_unknown", report_doc["result"]["reason_code"])
                    self.assertEqual(1, report_doc["payloads"]["tests"]["processed"])

                    expected_targets.write_text(
                        json.dumps({
                            "schema_version": 1,
                            "targets": ["//pkg:a_unmappable", "//pkg:missing", "//pkg:valid"],
                        }),
                        encoding="utf-8",
                    )
                    partial_report = root / f"{name.lower()}-missing-report.json"
                    partial_result = subprocess.run(
                        [
                            *command,
                            "--bep-json",
                            str(bep),
                            "--freshness-source=bep",
                            "--freshness-mode=required",
                            "--report-json",
                            str(partial_report),
                            "--dry-run",
                        ],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    partial_output = partial_result.stdout + partial_result.stderr
                    self.assertNotEqual(0, partial_result.returncode, partial_output)
                    self.assertIn("continuing with other fresh outputs", partial_output)
                    self.assertIn("BEP required freshness skipped", partial_output)
                    partial_report_doc = json.loads(partial_report.read_text(encoding="utf-8"))
                    self.assertEqual("fail", partial_report_doc["status"])
                    self.assertEqual(1, partial_report_doc["payloads"]["tests"]["processed"])

    def test_generated_uploaders_process_valid_bep_siblings_before_reporting_missing_or_invalid_bep(self) -> None:
        """Validate bad BEP inputs fail the result only after valid siblings are processed."""
        _require_command(self, "jq", "jq is required for Bash BEP freshness parsing")
        bash = _require_functional_bash(self)
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell execution")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_bep, expected_targets = self._write_mixed_fresh_output_fixture(root)
            expected_targets.write_text(
                json.dumps({"schema_version": 1, "targets": ["//pkg:valid"]}),
                encoding="utf-8",
            )
            missing_bep = root / "missing.bep.json"
            invalid_bep = root / "invalid.bep.json"
            invalid_bep.write_text("{not-json}\n", encoding="utf-8")
            execution_log = root / "execution-log.json"
            execution_log.write_text(
                json.dumps({
                    "mnemonic": "TestRunner",
                    "runner": "processwrapper-sandbox",
                    "cacheHit": False,
                    "targetLabel": "//pkg:valid",
                    "listedOutputs": [
                        "bazel-out/k8-fastbuild/testlogs/pkg/valid/test.outputs",
                    ],
                }),
                encoding="utf-8",
            )
            runfiles_dir = self._write_non_sibling_runtime_runfiles(root)
            env = self._generated_uploader_smoke_env(root, runfiles_dir)

            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_bash_runtime.sh.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                    expected_targets_file_path=str(expected_targets),
                    fail_on_error=True,
                ),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)
            generated_powershell = root / "generated_uploader.ps1"
            generated_powershell.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_powershell_runtime.ps1.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                    expected_targets_file_path=str(expected_targets),
                    fail_on_error=True,
                ),
                encoding="utf-8",
            )

            for name, command in (
                ("Bash", [bash, str(generated_bash)]),
                ("PowerShell", [pwsh, "-NoLogo", "-NoProfile", "-File", str(generated_powershell)]),
            ):
                with self.subTest(runtime=name):
                    report = root / f"{name.lower()}-bad-bep-report.json"
                    result = subprocess.run(
                        [
                            *command,
                            "--bep-json", str(missing_bep),
                            "--bep-json", str(invalid_bep),
                            "--bep-json", str(valid_bep),
                            "--freshness-source=bep",
                            "--freshness-mode=required",
                            "--artifact-source=bep",
                            "--report-json", str(report),
                            "--dry-run",
                        ],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(1, result.returncode, output)
                    self.assertIn("BEP JSON not found", output)
                    self.assertIn("failed to parse BEP JSON", output)
                    report_doc = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(1, report_doc["payloads"]["tests"]["processed"])
                    self.assertGreaterEqual(report_doc["upload_failures"], 2)

                    for scenario, expected_processed, freshness_args in (
                        ("disabled", 2, ["--allow-cached-payload-uploads"]),
                        (
                            "execution-log",
                            1,
                            [
                                "--execution-log-json", str(execution_log),
                                "--freshness-source=execution_log",
                                "--freshness-mode=required",
                            ],
                        ),
                    ):
                        with self.subTest(runtime=name, freshness=scenario):
                            partial_report = root / f"{name.lower()}-{scenario}-missing-bep-report.json"
                            partial_result = subprocess.run(
                                [
                                    *command,
                                    "--bep-json", str(missing_bep),
                                    "--bep-json", str(valid_bep),
                                    "--artifact-source=bep",
                                    "--report-json", str(partial_report),
                                    "--dry-run",
                                    *freshness_args,
                                ],
                                cwd=root,
                                env=env,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                                timeout=30,
                                check=False,
                            )
                            partial_output = partial_result.stdout + partial_result.stderr
                            self.assertEqual(1, partial_result.returncode, partial_output)
                            partial_report_doc = json.loads(
                                partial_report.read_text(encoding="utf-8")
                            )
                            self.assertEqual(
                                expected_processed,
                                partial_report_doc["payloads"]["tests"]["processed"],
                            )
                            self.assertEqual(1, partial_report_doc["upload_failures"])

    def test_generated_uploaders_accept_empty_or_platform_skipped_targets(self) -> None:
        """Validate expected targets that legitimately produce no payload."""
        _require_command(self, "jq", "jq is required for Bash BEP freshness parsing")
        bash = _require_functional_bash(self)
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell execution")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bazel-testlogs").mkdir()
            bep = self._write_bep_staging_smoke_fixture(root)
            unrelated_bep = bep.read_text(encoding="utf-8")
            expected_targets = root / "expected_targets.json"
            runfiles_dir = self._write_non_sibling_runtime_runfiles(root)
            env = self._generated_uploader_smoke_env(root, runfiles_dir)

            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_bash_runtime.sh.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                    expected_targets_file_path=str(expected_targets),
                    fail_on_error=True,
                ),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)

            generated_powershell = root / "generated_uploader.ps1"
            generated_powershell.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_powershell_runtime.ps1.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                    expected_targets_file_path=str(expected_targets),
                    fail_on_error=True,
                ),
                encoding="utf-8",
            )

            for name, command in [
                ("Bash", [bash, str(generated_bash)]),
                (
                    "PowerShell",
                    [
                        pwsh,
                        "-NoLogo",
                        "-NoProfile",
                        "-File",
                        str(generated_powershell),
                    ],
                ),
            ]:
                with self.subTest(runtime=name):
                    expected_targets.write_text(
                        json.dumps({
                            "schema_version": 1,
                            "targets": [],
                        }),
                        encoding="utf-8",
                    )
                    bep.write_text(complete_bep_json(unrelated_bep, invocation=str(bep)), encoding="utf-8")
                    report = root / f"{name.lower()}-empty-report.json"
                    result = subprocess.run(
                        [
                            *command,
                            "--bep-json",
                            str(bep),
                            "--freshness-source=bep",
                            "--freshness-mode=required",
                            "--report-json",
                            str(report),
                            "--dry-run",
                        ],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(0, result.returncode, output)
                    report_doc = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual("ok", report_doc["status"])
                    self.assertEqual(0, report_doc["bep"]["eligible_outputs"])
                    self.assertEqual(0, report_doc["payloads"]["tests"]["processed"])

                    expected_targets.write_text(
                        json.dumps({
                            "schema_version": 1,
                            "targets": ["//pkg:skipped"],
                        }),
                        encoding="utf-8",
                    )
                    TestOptimizationDoctorTests._write_bep(
                        bep,
                        [TestOptimizationDoctorTests._bep_skipped_target("//pkg:skipped")],
                    )
                    skipped_report = root / f"{name.lower()}-skipped-report.json"
                    skipped_result = subprocess.run(
                        [
                            *command,
                            "--bep-json",
                            str(bep),
                            "--freshness-source=bep",
                            "--freshness-mode=required",
                            "--report-json",
                            str(skipped_report),
                            "--dry-run",
                        ],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    skipped_output = skipped_result.stdout + skipped_result.stderr
                    self.assertEqual(0, skipped_result.returncode, skipped_output)
                    skipped_report_doc = json.loads(skipped_report.read_text(encoding="utf-8"))
                    self.assertEqual("ok", skipped_report_doc["status"])
                    self.assertEqual(1, skipped_report_doc["bep"]["skipped_targets"])
                    self.assertEqual(0, skipped_report_doc["upload_failures"])

                    TestOptimizationDoctorTests._write_bep(
                        bep,
                        [
                            TestOptimizationDoctorTests._bep_skipped_target("//pkg:skipped"),
                            TestOptimizationDoctorTests._bep_test_result(
                                "//pkg:skipped",
                                None,
                                cached_locally=True,
                            ),
                        ],
                    )
                    conflict_result = subprocess.run(
                        [
                            *command,
                            "--bep-json",
                            str(bep),
                            "--freshness-source=bep",
                            "--freshness-mode=required",
                            "--artifact-source=local",
                            "--dry-run",
                        ],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    conflict_output = conflict_result.stdout + conflict_result.stderr
                    self.assertEqual(2, conflict_result.returncode, conflict_output)
                    self.assertIn(
                        "both platform-skipped and executed",
                        conflict_output,
                    )

    def test_generated_uploaders_validate_runtime_selection_before_discovery(self) -> None:
        """Validate Bash and PowerShell accept only complete keyed runtime selections."""
        bash = _require_functional_bash(self)
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell execution")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            context_args = []
            context_paths = []
            for repo_name, service_name in (("repo-b", "service-b"), ("repo-a", "service-a")):
                repo_dir = root / repo_name
                repo_dir.mkdir()
                context_path = repo_dir / "context.json"
                context_path.write_text(
                    json.dumps({
                        "topt.sync.repository_name": repo_name,
                        "service.name": service_name,
                        "runtime.name": "go",
                    }),
                    encoding="utf-8",
                )
                (repo_dir / "telemetry_facts.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "service_name": service_name,
                        "runtime_name": "go",
                        "counts": [],
                        "distributions": [],
                    }),
                    encoding="utf-8",
                )
                context_args.extend(["--context-entry", f"{repo_name}={context_path}"])
                context_paths.append(context_path)

            bash_script = root / "generated_uploader.sh"
            bash_script.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_bash_runtime.sh.tpl",
                    runtime_selection=True,
                ),
                encoding="utf-8",
            )
            bash_script.chmod(0o755)
            powershell_script = root / "generated_uploader.ps1"
            powershell_script.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_powershell_runtime.ps1.tpl",
                    runtime_selection=True,
                ),
                encoding="utf-8",
            )

            for runtime, command in (
                ("Bash", [bash, str(bash_script)]),
                ("PowerShell", [pwsh, "-NoLogo", "-NoProfile", "-File", str(powershell_script)]),
            ):
                with self.subTest(runtime=runtime, case="missing"):
                    result = subprocess.run(
                        [*command, "--help"],
                        cwd=root,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(2, result.returncode, result.stdout + result.stderr)
                    self.assertIn("requires at least one --expected-target", result.stdout + result.stderr)

                with self.subTest(runtime=runtime, case="valid-multi-service"):
                    debug_env = os.environ.copy()
                    debug_env["DD_TEST_OPTIMIZATION_DEBUG"] = "1"
                    result = subprocess.run(
                        [*command, "--expected-target", "//pkg:test.topt", *context_args, "--help"],
                        cwd=root,
                        env=debug_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(0, result.returncode, output)
                    for context_path in context_paths:
                        self.assertNotIn(str(context_path), output)

                with self.subTest(runtime=runtime, case="duplicate-path-redacted"):
                    duplicate_args = [
                        "--context-entry",
                        f"repo-b={context_paths[0]}",
                        "--context-entry",
                        f"repo-c={context_paths[0]}",
                    ]
                    result = subprocess.run(
                        [*command, "--expected-target", "//pkg:test.topt", *duplicate_args, "--help"],
                        cwd=root,
                        env=debug_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(2, result.returncode, output)
                    self.assertIn("duplicate --context-entry path for repository 'repo-c'", output)
                    self.assertNotIn(str(context_paths[0]), output)

                with self.subTest(runtime=runtime, case="identity-mismatch"):
                    result = subprocess.run(
                        [
                            *command,
                            "--expected-target",
                            "//pkg:test.topt",
                            "--context-entry",
                            f"wrong-repo={context_paths[0]}",
                            "--help",
                        ],
                        cwd=root,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(2, result.returncode, result.stdout + result.stderr)
                    self.assertIn("identity or schema mismatch", result.stdout + result.stderr)

    def _assert_uploader_report_failure(self, report_path: Path, bep_path: Path) -> None:
        """Validate a failed generated uploader machine-readable report."""
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(1, report["schema_version"])
        self.assertEqual("dd-test-optimization-uploader", report["tool"])
        self.assertEqual("fail", report["status"])
        self.assertEqual(1, report["exit_code"])
        self.assertEqual("fail", report["result"]["status"])
        self.assertEqual("payload_enrichment_failed", report["result"]["reason_code"])
        self.assertFalse(report["upload"]["attempted"])
        self.assertFalse(report["upload"]["dry_run"])
        self.assertFalse(report["config"]["dry_run"])
        self.assertTrue(report["config"]["validate_enrichment"])
        self.assertEqual([str(bep_path)], report["bep"]["files"])
        self.assertEqual(1, report["payloads"]["test_outputs_dirs"])
        self.assertEqual(0, report["payloads"]["tests"]["processed"])
        self.assertGreaterEqual(report["payloads"]["tests"]["failed"], 1)
        self.assertEqual(1, report["upload_failures"])

    def test_runtime_fingerprint_alphabet_matches_sync(self) -> None:
        """Validate runtime fingerprint alphabet matches sync behavior."""
        sync_text = _runfile("tools/core/test_optimization_sync.bzl").read_text(encoding="utf-8")
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        python_text = _runfile("tools/core/uploader_py/credentials.py").read_text(
            encoding="utf-8"
        )

        expected = self._extract_starlark_fingerprint_alphabet(sync_text)
        self.assertEqual(expected, self._extract_bash_fingerprint_alphabet(bash_text))
        self.assertEqual(expected, self._extract_powershell_fingerprint_alphabet(powershell_text))
        self.assertEqual(expected, self._extract_python_fingerprint_alphabet(python_text))

    def test_runtime_unknown_char_bucketing_matches_sync(self) -> None:
        """Validate runtime unknown char bucketing matches sync behavior."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        python_text = _runfile("tools/core/uploader_py/credentials.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("idx=$((alpha_len + (i % 7)))", bash_text)
        self.assertIn("$idx = $alphabet.Length + ($i % 7)", powershell_text)
        self.assertIn("alphabet_length + (index % 7)", python_text)

    def test_bash_jq_avoids_reserved_label_variable(self) -> None:
        """Validate jq programs remain compatible with versions reserving `label`."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        self.assertNotIn("as $label", bash_text)

    def test_sync_windows_mkdir_command_uses_path(self) -> None:
        """Validate sync windows mkdir command uses path behavior."""
        sync_text = _runfile("tools/core/test_optimization_sync.bzl").read_text(encoding="utf-8")
        self.assertIn("New-Item -ItemType Directory -Force -Path", sync_text)
        self.assertNotIn("New-Item -ItemType Directory -Force -LiteralPath", sync_text)

    def test_bash_runtime_has_no_windows_delegation(self) -> None:
        """Validate bash runtime has no windows delegation behavior."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8").lower()
        self.assertNotIn("mingw", bash_text)
        self.assertNotIn("msys", bash_text)
        self.assertNotIn("cygwin", bash_text)
        self.assertNotIn("exec powershell.exe", bash_text)

    def test_partial_retry_uses_windows_powershell_51_compatible_apis(self) -> None:
        """Keep partial retry persistence compatible with Windows PowerShell 5.1."""
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        retry_block = self._extract_text_block(
            powershell_text,
            "function Save-FailedTestPayloadParts",
            "function Get-TelemetryHeaders",
        )

        self.assertIn("[System.Environment]::OSVersion.Platform", retry_block)
        self.assertIn("[System.PlatformID]::Win32NT", retry_block)
        self.assertNotIn("$IsWindows", retry_block)
        self.assertIn("[System.IO.File]::Replace($retryPath, $SourcePath, $backupPath)", retry_block)
        self.assertNotIn("[System.IO.File]::Move(", retry_block)

    def test_payload_cleanup_uses_windows_powershell_51_compatible_platform_detection(self) -> None:
        """Keep successful-upload cleanup compatible with Windows PowerShell 5.1."""
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        cleanup_block = self._extract_text_block(
            powershell_text,
            "function Remove-PayloadFile",
            "# Track per-payload upload report counters.",
        )

        self.assertIn("[System.Environment]::OSVersion.Platform", cleanup_block)
        self.assertIn("[System.PlatformID]::Win32NT", cleanup_block)
        self.assertNotIn("$IsWindows", cleanup_block)

    def test_bash_runtime_guards_context_enrichment_failures(self) -> None:
        """Reject unenriched uploads when structural context enrichment fails."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        enrichment = self._extract_text_block(bash_text, "enrich_with_context()", "# Emit basic startTime")
        self.assertIn("if ! jq --slurpfile ctx", enrichment)
        self.assertIn('log "error: context enrichment failed for payload:', enrichment)
        self.assertIn("return 1", enrichment)
        self.assertNotIn('cp "$infile" "$tmpfile"', enrichment)

    def test_uploader_rejects_raw_msgpack_test_payloads(self) -> None:
        """Validate test uploads keep the Bazel JSON enrichment contract."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        self.assertIn("list_sorted_test_payload_files()", bash_text)
        self.assertIn("list_sorted_raw_test_msgpack_files()", bash_text)
        self.assertIn("raw msgpack test payload is not supported in Bazel file mode", bash_text)
        self.assertNotIn("upload_single_test_msgpack", bash_text)

        self.assertIn("function Get-SortedTestPayloadFiles", powershell_text)
        self.assertIn("function Get-SortedRawTestMsgpackFiles", powershell_text)
        self.assertIn("raw msgpack test payload is not supported in Bazel file mode", powershell_text)
        self.assertNotIn("Send-PostMsgpack", powershell_text)
        self.assertNotIn("Upload-SingleTest: posting raw msgpack", powershell_text)

    def test_uploader_supports_enrichment_dry_run_without_uploading(self) -> None:
        """Validate dry-run reuses enrichment while avoiding network upload and cleanup."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        self.assertIn("--dry-run", bash_text)
        self.assertIn("--validate-enrichment", bash_text)
        self.assertIn("--expected-enriched-tag", bash_text)
        self.assertIn("dry_run_single_test()", bash_text)
        self.assertIn('enrich_with_context "$file" "$body"', bash_text)
        self.assertIn("validate_enriched_payload_tags", bash_text)
        self.assertIn("dry-run kept test payload", bash_text)
        self.assertIn("if (( AGENTLESS == 1 && DRY_RUN == 0 ))", bash_text)

        self.assertIn("--dry-run", powershell_text)
        self.assertIn("--validate-enrichment", powershell_text)
        self.assertIn("--expected-enriched-tag", powershell_text)
        self.assertIn("function DryRun-SingleTest", powershell_text)
        self.assertIn("Merge-With-Context $FilePath $body", powershell_text)
        self.assertIn("Test-EnrichedPayloadTags", powershell_text)
        self.assertIn("Test-EnrichedPayloadTags logs through the success stream", powershell_text)
        self.assertIn("DryRun-SingleTest may emit validation diagnostics", powershell_text)
        self.assertIn("dry-run kept test payload", powershell_text)
        self.assertIn("if ($Agentless -and -not $script:DryRun)", powershell_text)

    def test_uploader_exposes_source_neutral_bep_freshness_flags(self) -> None:
        """Validate uploader runtimes expose source-neutral BEP freshness controls."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        for token in [
            "--freshness-source",
            "--freshness-mode",
            "--bep-json",
            "DD_TEST_OPTIMIZATION_FRESHNESS_SOURCE",
            "DD_TEST_OPTIMIZATION_FRESHNESS_MODE",
            "DD_TEST_OPTIMIZATION_BEP_JSON",
            "FRESHNESS_REMOTE_ONLY_OUTPUTS_FILE",
            "FRESHNESS_MISSING_OUTPUT_LABELS_FILE",
            "FRESHNESS_SKIPPED_TARGETS_FILE",
            "prepare_bep_eligibility",
            "test_output_dir_is_freshness_eligible",
        ]:
            self.assertIn(token, bash_text)

        for token in [
            "--freshness-source",
            "--freshness-mode",
            "--bep-json",
            "DD_TEST_OPTIMIZATION_FRESHNESS_SOURCE",
            "DD_TEST_OPTIMIZATION_FRESHNESS_MODE",
            "DD_TEST_OPTIMIZATION_BEP_JSON",
            "FreshnessRemoteOnlyOutputs",
            "FreshnessMissingOutputLabels",
            "FreshnessSkippedTargets",
            "Initialize-BepEligibility",
            "Test-OutputDirFreshnessEligible",
        ]:
            self.assertIn(token, powershell_text)

        self.assertIn("test_outputs_artifact_hint", bash_text)
        self.assertIn("event_has_mappable_output", bash_text)
        self.assertIn("Test-BepTestOutputsArtifactHint", powershell_text)
        self.assertIn("$eventRemoteOnlyAny", powershell_text)
        self.assertIn('elif endswith("/test.log") or endswith("/test.xml")', bash_text)
        self.assertIn('elif endswith("/outputs.zip")', bash_text)
        self.assertIn('/bazel-testlogs/', bash_text)
        self.assertNotIn("Resolve-DefaultBepIfAvailable", powershell_text)
        self.assertNotIn("resolve_default_bep_if_available", bash_text)
        self.assertIn('EndsWith("/test.log"', powershell_text)
        self.assertIn('EndsWith("/outputs.zip"', powershell_text)
        self.assertIn("reported as both fresh and cached", bash_text)
        self.assertIn("reported as both fresh and cached", powershell_text)
        self.assertIn("both platform-skipped and executed", bash_text)
        self.assertIn("both platform-skipped and executed", powershell_text)
        self.assertIn("FreshnessRemoteOnlyOutputs.ToArray()", powershell_text)
        self.assertNotIn("@($script:FreshnessRemoteOnlyOutputs)", powershell_text)
        self.assertLess(bash_text.index("--bep-json"), bash_text.index("--execution-log-json"))
        self.assertLess(
            powershell_text.index("--bep-json"),
            powershell_text.index("--execution-log-json"),
        )

    def test_uploader_checks_required_bep_before_no_payload_noop(self) -> None:
        """Validate configured BEP freshness is evaluated before no-payload early exits."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        expected_log = "BEP freshness is configured; checking BEP before treating missing local payloads as no-op"
        self.assertIn(expected_log, bash_text)
        self.assertIn(expected_log, powershell_text)
        bash_no_payload = bash_text.index("if (( total_files == 0 )); then")
        powershell_no_payload = powershell_text.index("if ($totalFiles -eq 0) {")
        self.assertLess(
            bash_text.index(expected_log, bash_no_payload),
            bash_text.index("if tests_executed; then", bash_no_payload),
        )
        self.assertLess(
            powershell_text.index(expected_log, powershell_no_payload),
            powershell_text.index("if (Test-ExecutedTests) {", powershell_no_payload),
        )
        self.assertLess(
            bash_text.index(expected_log),
            bash_text.index("prepare_freshness_eligibility"),
        )
        self.assertLess(
            powershell_text.index(expected_log),
            powershell_text.index("Initialize-FreshnessEligibility"),
        )
        self.assertIn(
            "prepare_freshness_eligibility\nmerge_staged_bep_freshness\nvalidate_bep_remote_only_outputs",
            bash_text,
        )
        self.assertIn(
            "Initialize-FreshnessEligibility\n    Merge-StagedBepFreshness\n    Assert-NoRequiredRemoteOnlyBepOutputs",
            powershell_text,
        )

    def test_uploader_remote_only_logs_redact_http_artifact_references(self) -> None:
        """Validate uploader remote-only warnings render redacted HTTP artifact references."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        self.assertIn("display_artifact_reference()", bash_text)
        self.assertIn('display_artifact_reference "$first_artifact"', bash_text)
        self.assertNotIn(": ${first_artifact:-<unknown>}; skipping", bash_text)
        self.assertNotIn(": ${first_artifact:-<unknown>}. Rerun", bash_text)
        self.assertNotIn(": ${first_artifact:-<unknown>}; remote artifact", bash_text)

        self.assertIn("function Format-ArtifactReferenceForLog", powershell_text)
        self.assertIn("Format-ArtifactReferenceForLog $first.Artifact", powershell_text)
        self.assertNotIn(": $($first.Artifact); skipping", powershell_text)
        self.assertNotIn(": $($first.Artifact). Rerun", powershell_text)
        self.assertNotIn(": $($first.Artifact); remote artifact", powershell_text)

    def test_generated_bash_uploader_redacts_http_remote_only_warning(self) -> None:
        """Validate generated Bash uploader logs/report redact signed HTTP artifacts."""
        _require_command(self, "jq", "jq is required for Bash BEP freshness parsing")
        bash = _require_functional_bash(self)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bazel-testlogs").mkdir()
            bep = self._write_signed_http_remote_only_bep(root)
            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template("tools/core/uploader_bash_runtime.sh.tpl"),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)
            report = root / "uploader-report.json"
            env = os.environ.copy()
            env.update({
                "BUILD_WORKSPACE_DIRECTORY": str(root),
                "DD_TEST_OPTIMIZATION_MAX_WAIT_SEC": "0",
                "DD_TEST_OPTIMIZATION_QUIESCENT_SEC": "0",
                "RUNFILES_DIR": str(root / "empty.runfiles"),
                "TESTLOGS_DIR": str(root / "bazel-testlogs"),
            })
            (root / "empty.runfiles").mkdir()

            result = subprocess.run(
                [
                    bash,
                    str(generated_bash),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                    "--remote-artifacts=disabled",
                    "--report-json",
                    str(report),
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )

            output = result.stdout + result.stderr
            self.assertTrue(report.is_file(), output)
            report_text = report.read_text(encoding="utf-8")
            report_doc = json.loads(report_text)

        self.assertEqual(0, result.returncode, output)
        self.assertIn("https://example.test/outputs.zip", output)
        for sensitive in ("secret-token", "fragment", "user:supersecret", "sig=secret-token"):
            self.assertNotIn(sensitive, output)
            self.assertNotIn(sensitive, report_text)
        self.assertEqual(1, report_doc["bep"]["remote_only_outputs"])
        self.assertNotIn("artifact", report_doc["bep"])

    def test_generated_powershell_uploader_redacts_http_remote_only_warning(self) -> None:
        """Validate generated PowerShell uploader logs/report redact signed HTTP artifacts."""
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell uploader execution")

        root = Path(tempfile.mkdtemp())
        try:
            (root / "bazel-testlogs").mkdir()
            bep = self._write_signed_http_remote_only_bep(root)
            generated_ps = root / "generated_uploader.ps1"
            generated_ps.write_text(
                _render_uploader_runtime_template("tools/core/uploader_powershell_runtime.ps1.tpl"),
                encoding="utf-8",
            )
            report = root / "uploader-report.json"
            env = os.environ.copy()
            env.update({
                "BUILD_WORKSPACE_DIRECTORY": str(root),
                "DD_TEST_OPTIMIZATION_MAX_WAIT_SEC": "0",
                "DD_TEST_OPTIMIZATION_QUIESCENT_SEC": "0",
                "RUNFILES_DIR": str(root / "empty.runfiles"),
                "TESTLOGS_DIR": str(root / "bazel-testlogs"),
            })
            (root / "empty.runfiles").mkdir()

            result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-File",
                    str(generated_ps),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                    "--remote-artifacts=disabled",
                    "--report-json",
                    str(report),
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )

            output = result.stdout + result.stderr
            self.assertTrue(report.is_file(), output)
            report_text = report.read_text(encoding="utf-8")
            report_doc = json.loads(report_text)
        finally:
            _cleanup_tempdir_with_windows_retry(root)

        self.assertEqual(0, result.returncode, output)
        self.assertIn("https://example.test/outputs.zip", output)
        for sensitive in ("secret-token", "fragment", "user:supersecret", "sig=secret-token"):
            self.assertNotIn(sensitive, output)
            self.assertNotIn(sensitive, report_text)
        self.assertEqual(1, report_doc["bep"]["remote_only_outputs"])
        self.assertNotIn("artifact", report_doc["bep"])

    def test_generated_uploaders_require_configured_remote_artifacts(self) -> None:
        """Validate required remote artifact mode fails when BEP outputs are not materialized."""
        _require_command(self, "jq", "jq is required for Bash BEP freshness parsing")
        bash = _require_functional_bash(self)
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell uploader execution")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bazel-testlogs").mkdir()
            bep = self._write_signed_http_remote_only_bep(root)
            runfiles_dir = root / "empty.runfiles"
            runfiles_dir.mkdir()
            env = os.environ.copy()
            env.update({
                "BUILD_WORKSPACE_DIRECTORY": str(root),
                "DD_TEST_OPTIMIZATION_MAX_WAIT_SEC": "0",
                "DD_TEST_OPTIMIZATION_QUIESCENT_SEC": "0",
                "RUNFILES_DIR": str(runfiles_dir),
                "TESTLOGS_DIR": str(root / "bazel-testlogs"),
            })

            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template("tools/core/uploader_bash_runtime.sh.tpl"),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)
            bash_result = subprocess.run(
                [
                    bash,
                    str(generated_bash),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                    "--remote-artifacts=required",
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )

            generated_ps = root / "generated_uploader.ps1"
            generated_ps.write_text(
                _render_uploader_runtime_template("tools/core/uploader_powershell_runtime.ps1.tpl"),
                encoding="utf-8",
            )
            powershell_result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-File",
                    str(generated_ps),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=optional",
                    "--remote-artifacts=required",
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )

        for runtime, result in (("Bash", bash_result), ("PowerShell", powershell_result)):
            output = result.stdout + result.stderr
            self.assertEqual(1, result.returncode, f"{runtime} output:\n{output}")
            self.assertIn("BEP references remote-only test outputs", output)
            self.assertIn("local test.outputs was not found", output)

    def test_uploader_templates_declare_bep_artifact_helper_runfiles(self) -> None:
        """Validate generated runtimes receive explicit helper and doctor runtime labels."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        rule_text = _runfile("tools/core/test_optimization_uploader.bzl").read_text(encoding="utf-8")

        self.assertIn('BEP_ARTIFACT_STAGE_HELPER_RLOC="__DDTPL_BEP_ARTIFACT_STAGE_HELPER_RLOC__"', bash_text)
        self.assertIn('DOCTOR_RUNTIME_RLOC="__DDTPL_DOCTOR_RUNTIME_RLOC__"', bash_text)
        self.assertIn('$script:BepArtifactStageHelperRloc = "__DDTPL_BEP_ARTIFACT_STAGE_HELPER_RLOC__"', powershell_text)
        self.assertIn('$script:DoctorRuntimeRloc = "__DDTPL_DOCTOR_RUNTIME_RLOC__"', powershell_text)
        self.assertIn("bep_artifact_stage_helper_rloc", rule_text)
        self.assertIn("doctor_runtime_rloc", rule_text)
        self.assertIn("_bep_artifact_stage_helper", rule_text)
        self.assertIn("_doctor_runtime", rule_text)
        self.assertIn("bep_artifact_stage_helper.py", rule_text)
        self.assertIn("test_optimization_doctor.py", rule_text)
        self.assertIn("files = depset([", rule_text)
        for output_name in (
            "bash_file",
            "ps_file",
            "bat_file",
            "python_bash_file",
            "python_ps_file",
            "python_bat_file",
        ):
            self.assertIn(output_name, rule_text)
        self.assertIn("--artifact-source=local|bep|auto", rule_text)
        self.assertIn("DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE", rule_text)
        self.assertIn("--remote-artifacts=disabled|download|required", rule_text)
        self.assertIn("DD_TEST_OPTIMIZATION_BEP_ARTIFACT_DOWNLOADER", rule_text)
        self.assertIn("Artifact staging requires Python at uploader runtime", rule_text)

    def test_generated_uploader_runtime_outputs_are_inspectable(self) -> None:
        """Validate generated uploader files render helper runfiles without placeholders."""
        if os.environ.get("TEST_SRCDIR"):
            base = "tools/tests/python/fixtures/generated_uploader"
            generated_bash = _runfile(f"{base}/generated_uploader.sh").read_text(encoding="utf-8")
            generated_ps = _runfile(f"{base}/generated_uploader.ps1").read_text(encoding="utf-8")
            generated_bat = _runfile(f"{base}/generated_uploader.bat").read_text(encoding="utf-8")
        else:
            generated_bash = _render_uploader_runtime_template("tools/core/uploader_bash_runtime.sh.tpl")
            generated_ps = _render_uploader_runtime_template("tools/core/uploader_powershell_runtime.ps1.tpl")
            generated_bat = _render_uploader_runtime_template("tools/core/uploader_batch_runtime.bat.tpl")

        for text in (generated_bash, generated_ps, generated_bat):
            self.assertNotIn("__DDTPL_", text)
        self.assertIn('BEP_ARTIFACT_STAGE_HELPER_RLOC="tools/core/bep_artifact_stage_helper.py"', generated_bash)
        self.assertIn('DOCTOR_RUNTIME_RLOC="tools/core/test_optimization_doctor.py"', generated_bash)
        self.assertIn('$script:BepArtifactStageHelperRloc = "tools/core/bep_artifact_stage_helper.py"', generated_ps)
        self.assertIn('$script:DoctorRuntimeRloc = "tools/core/test_optimization_doctor.py"', generated_ps)
        self.assertIn("generated_uploader.ps1", generated_bat)

    def test_bash_uploader_artifact_staging_uses_helper_and_multi_root_cache(self) -> None:
        """Validate Bash staging delegates to Python helper and dedupes discovery by key."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")

        for token in [
            "--artifact-source",
            "--remote-artifacts",
            "--artifact-staging-dir",
            "--bep-artifact-downloader",
            "--bep-artifact-downloader-timeout-sec",
            "DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE",
            "DD_TEST_OPTIMIZATION_REMOTE_ARTIFACTS",
            "DD_TEST_OPTIMIZATION_ARTIFACT_STAGING_DIR",
            "stage_bep_artifacts()",
            "parse_bep_artifact_helper_output()",
            "TESTLOGS_SCAN_DIRS",
            "SELECTED_BEP_ARTIFACT_OUTPUT_KEYS_FILE",
            "BLOCKED_BEP_ARTIFACT_LABELS_FILE",
            "STAGED_REMOTE_CLEARANCES_FILE",
        ]:
            self.assertIn(token, bash_text)
        self.assertIn('bep_artifact_staging_python()', bash_text)
        self.assertIn('"$python_bin" "$BEP_ARTIFACT_STAGE_HELPER"', bash_text)
        self.assertIn('--doctor-runtime "$DOCTOR_RUNTIME"', bash_text)
        self.assertIn('elif ! is_absolute_path "$ARTIFACT_STAGING_DIR"', bash_text)
        self.assertIn('[A-Za-z]:/*|[A-Za-z]:\\\\*|\\\\\\\\*) return 0', bash_text)
        self.assertIn('ARTIFACT_STAGING_DIR="$BUILD_WORKSPACE_DIRECTORY/$ARTIFACT_STAGING_DIR"', bash_text)
        self.assertIn('outputs_dir="${outputs_dir//\\\\//}"', bash_text)
        self.assertIn('scan_root="${scan_root//\\\\//}"', bash_text)
        self.assertIn('resolved_bep_json="$(resolve_runtime_file_path "$bep_json")"', bash_text)
        self.assertIn('"${resolved_bep_files[@]}"', bash_text)
        self.assertNotIn('"${helper_args[@]}" "${BEP_JSON_FILES[@]}"', bash_text)
        self.assertIn("selected)", bash_text)
        self.assertIn("blocked_label)", bash_text)
        self.assertIn("staged)", bash_text)
        self.assertIn("root)", bash_text)
        self.assertNotIn("mapfile", bash_text)
        self.assertNotIn("readarray", bash_text)

    def test_powershell_uploader_artifact_staging_uses_helper_and_multi_root_cache(self) -> None:
        """Validate PowerShell staging delegates to Python helper and dedupes discovery by key."""
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        for token in [
            "--artifact-source",
            "--remote-artifacts",
            "--artifact-staging-dir",
            "--bep-artifact-downloader",
            "--bep-artifact-downloader-timeout-sec",
            "DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE",
            "DD_TEST_OPTIMIZATION_REMOTE_ARTIFACTS",
            "DD_TEST_OPTIMIZATION_ARTIFACT_STAGING_DIR",
            "function Stage-BepArtifacts",
            "function Parse-BepArtifactHelperOutput",
            "$script:TestlogsScanDirs",
            "$script:SelectedBepArtifactOutputKeys",
            "$script:BlockedBepArtifactLabels",
            "$script:StagedRemoteClearances",
        ]:
            self.assertIn(token, powershell_text)
        self.assertIn("& $PythonBin $script:BepArtifactStageHelper", powershell_text)
        self.assertIn("$previousErrorActionPreference = $ErrorActionPreference", powershell_text)
        self.assertIn("$ErrorActionPreference = 'Continue'", powershell_text)
        self.assertIn("$ErrorActionPreference = $previousErrorActionPreference", powershell_text)
        self.assertIn('2> $helperStderr', powershell_text)
        self.assertIn("Get-Content -LiteralPath $helperStderr", powershell_text)
        self.assertNotIn("$script:BepArtifactStageHelper @cmd 2>&1", powershell_text)
        self.assertIn("if ($null -eq $LASTEXITCODE) { 0 } else { [int]$LASTEXITCODE }", powershell_text)
        self.assertIn('"--doctor-runtime", $script:DoctorRuntime', powershell_text)
        self.assertIn("-not [System.IO.Path]::IsPathRooted($ArtifactStagingDir)", powershell_text)
        self.assertIn("Join-Path $env:BUILD_WORKSPACE_DIRECTORY $ArtifactStagingDir", powershell_text)
        self.assertIn("$resolvedBepJson = Resolve-RuntimeFilePath $bepJson", powershell_text)
        self.assertIn("$cmd += @($resolvedBepJsonFiles.ToArray())", powershell_text)
        self.assertNotIn("$cmd += @($script:BepJsonFiles.ToArray())", powershell_text)
        self.assertIn('"selected"', powershell_text)
        self.assertIn('"blocked_label"', powershell_text)
        self.assertIn('"staged"', powershell_text)
        self.assertIn('"root"', powershell_text)
        self.assertIn("$parts = $line.Split([char]9)", powershell_text)
        self.assertNotIn('$line -split "`t", -1', powershell_text)

    def test_bash_blocked_bep_artifact_labels_work_without_jq_freshness(self) -> None:
        """Validate no-key BEP artifacts block stale local fallback even without jq."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        function_blocks = "\n".join([
            self._extract_text_block(
                bash_text,
                "test_output_target_label()",
                "log_execution_skip_once()",
            ),
            self._extract_text_block(
                bash_text,
                "test_output_dir_is_freshness_eligible()",
                "test_output_dir_is_execution_eligible()",
            ),
        ])
        script = f"""
set -euo pipefail
log() {{ printf '%s\\n' "$*" >&2; }}
log_freshness_skip_once() {{ return 0; }}
validate_bep_remote_only_outputs() {{ return 0; }}
test_output_dir_key() {{ printf 'pkg/target/test.outputs\\n'; }}
BAZEL_TARGET_METADATA_OUTPUT=bazel_target_metadata.json
JQ_AVAILABLE=0
FRESHNESS_ELIGIBILITY_ENABLED=0
FRESHNESS_SELECTED_SOURCE=bep
FRESHNESS_MODE=disabled
FRESHNESS_CACHED_OUTPUTS_FILE=
FRESHNESS_MISSING_OUTPUT_LABELS_FILE=
FRESHNESS_ELIGIBLE_OUTPUTS_FILE=/dev/null
BLOCKED_BEP_ARTIFACT_LABELS_FILE="$1"
{function_blocks}
if test_output_dir_is_freshness_eligible "$2"; then
  echo eligible
  exit 1
fi
echo blocked
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outputs_dir = root / "bazel-testlogs" / "pkg" / "target" / "test.outputs"
            outputs_dir.mkdir(parents=True)
            (outputs_dir / "bazel_target_metadata.json").write_text(
                json.dumps({"bazel.target": "//pkg:target"}),
                encoding="utf-8",
            )
            blocked_labels = root / "blocked-labels.txt"
            blocked_labels.write_text("//pkg:target\n", encoding="utf-8")
            bash = _require_functional_bash(self)

            result = subprocess.run(
                [bash, "-c", script, "bash-test", str(blocked_labels), str(outputs_dir)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

        self.assertEqual(0, result.returncode, result.stderr + result.stdout)
        self.assertIn("blocked", result.stdout)

    def test_generated_bash_uploader_executes_bep_staging_runfiles(self) -> None:
        """Validate generated Bash uploader resolves non-sibling helper runfiles."""
        _require_command(self, "jq", "jq is required for Bash BEP freshness parsing")
        bash = _require_functional_bash(self)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_testlogs = root / "bazel-testlogs"
            empty_testlogs.mkdir()
            bep = self._write_bep_staging_smoke_fixture(root)
            runfiles_dir = self._write_non_sibling_runtime_runfiles(root)
            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_bash_runtime.sh.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                ),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)
            env = self._generated_uploader_smoke_env(root, runfiles_dir)
            env["DD_TEST_OPTIMIZATION_BEP_JSON"] = str(bep)
            report = root / "uploader-report.json"
            staging_dir = root / ".topt" / "bep-artifacts"
            result = subprocess.run(
                [
                    bash,
                    str(generated_bash),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(staging_dir),
                    "--report-json",
                    str(report),
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

            output = result.stdout + result.stderr
            self.assertEqual(0, result.returncode, output)
            self.assertIn("BEP artifact staging selected output key", output)
            self.assertIn("dry-run kept test payload", output)
            self.assertIn("dry-run done", output)
            self.assertNotIn("BEP artifact stage helper not found in runfiles", output)
            self.assertNotIn("BEP artifact staging doctor runtime not found in runfiles", output)
            self._assert_uploader_report_success(report, bep, staging_dir)

    def test_generated_bash_uploader_writes_failure_report(self) -> None:
        """Validate generated Bash uploader writes a report for controlled upload failures."""
        _require_command(self, "jq", "jq is required for Bash enrichment validation")
        bash = _require_functional_bash(self)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_testlogs = root / "bazel-testlogs"
            empty_testlogs.mkdir()
            bep = self._write_bep_staging_smoke_fixture(root)
            runfiles_dir = self._write_non_sibling_runtime_runfiles(root)
            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_bash_runtime.sh.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                ),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)
            env = self._generated_uploader_smoke_env(root, runfiles_dir)
            env["DD_TEST_OPTIMIZATION_BEP_JSON"] = str(bep)
            env["DD_API_KEY"] = "test-api-key"
            env["DD_TEST_OPTIMIZATION_AGENTLESS_URL"] = "http://127.0.0.1:9"
            report = root / "uploader-report.json"
            env["DD_TEST_OPTIMIZATION_UPLOADER_REPORT_JSON"] = str(report)
            result = subprocess.run(
                [
                    bash,
                    str(generated_bash),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                    "--validate-enrichment",
                    "--expected-enriched-tag=missing.required.tag",
                ],
                cwd=root,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

            output = result.stdout + result.stderr
            self.assertEqual(1, result.returncode, output)
            self.assertIn("missing expected tag", output)
            self._assert_uploader_report_failure(report, bep)

    def test_generated_bash_uploader_report_classifies_missing_bep_json(self) -> None:
        """Validate Bash uploader report explains missing BEP configuration."""
        bash = _require_functional_bash(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bazel-testlogs").mkdir()
            generated_bash = root / "generated_uploader.sh"
            generated_bash.write_text(
                _render_uploader_runtime_template("tools/core/uploader_bash_runtime.sh.tpl"),
                encoding="utf-8",
            )
            generated_bash.chmod(0o755)
            report = root / "uploader-report.json"
            env = os.environ.copy()
            env.update({
                "BUILD_WORKSPACE_DIRECTORY": str(root),
                "RUNFILES_DIR": str(root / "empty.runfiles"),
                "TESTLOGS_DIR": str(root / "bazel-testlogs"),
            })
            env.pop("DD_TEST_OPTIMIZATION_BEP_JSON", None)
            (root / "empty.runfiles").mkdir()

            result = subprocess.run(
                [
                    bash,
                    str(generated_bash),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--report-json",
                    str(report),
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )

            self.assertNotEqual(0, result.returncode)
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual("missing_bep_json", body["result"]["reason_code"])
            self.assertFalse(body["upload"]["attempted"])

    def test_generated_powershell_uploader_executes_bep_staging_runfiles(self) -> None:
        """Validate generated PowerShell uploader resolves non-sibling helper runfiles."""
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell uploader execution")

        root = Path(tempfile.mkdtemp())
        try:
            empty_testlogs = root / "bazel-testlogs"
            empty_testlogs.mkdir()
            bep = self._write_bep_staging_smoke_fixture(root)
            runfiles_dir = self._write_non_sibling_runtime_runfiles(root)
            generated_ps = root / "generated_uploader.ps1"
            generated_ps.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_powershell_runtime.ps1.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                ),
                encoding="utf-8",
            )
            env = self._generated_uploader_smoke_env(root, runfiles_dir)
            env["DD_TEST_OPTIMIZATION_BEP_JSON"] = str(bep)
            report = root / "uploader-report.json"
            staging_dir = root / ".topt" / "bep-artifacts"
            result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-File",
                    str(generated_ps),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(staging_dir),
                    "--report-json",
                    str(report),
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            output = result.stdout + result.stderr
            self.assertEqual(0, result.returncode, output)
            self.assertIn("BEP artifact staging selected output key", output)
            self.assertIn("dry-run kept test payload", output)
            self.assertIn("dry-run done", output)
            self.assertNotIn("BEP artifact stage helper not found in runfiles", output)
            self.assertNotIn("BEP artifact staging doctor runtime not found in runfiles", output)
            self._assert_uploader_report_success(report, bep, staging_dir)
        finally:
            _cleanup_tempdir_with_windows_retry(root)

    def test_generated_powershell_uploader_writes_failure_report(self) -> None:
        """Validate generated PowerShell uploader writes a report for controlled upload failures."""
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell uploader execution")

        root = Path(tempfile.mkdtemp())
        try:
            empty_testlogs = root / "bazel-testlogs"
            empty_testlogs.mkdir()
            bep = self._write_bep_staging_smoke_fixture(root)
            runfiles_dir = self._write_non_sibling_runtime_runfiles(root)
            generated_ps = root / "generated_uploader.ps1"
            generated_ps.write_text(
                _render_uploader_runtime_template(
                    "tools/core/uploader_powershell_runtime.ps1.tpl",
                    doctor_runtime_rloc=_NON_SIBLING_DOCTOR_RUNTIME_RLOC,
                ),
                encoding="utf-8",
            )
            env = self._generated_uploader_smoke_env(root, runfiles_dir)
            env["DD_TEST_OPTIMIZATION_BEP_JSON"] = str(bep)
            env["DD_API_KEY"] = "test-api-key"
            env["DD_TEST_OPTIMIZATION_AGENTLESS_URL"] = "http://127.0.0.1:9"
            report = root / "uploader-report.json"
            env["DD_TEST_OPTIMIZATION_UPLOADER_REPORT_JSON"] = str(report)
            result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-File",
                    str(generated_ps),
                    "--bep-json",
                    str(bep),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--remote-artifacts=download",
                    "--artifact-staging-dir",
                    str(root / ".topt" / "bep-artifacts"),
                    "--validate-enrichment",
                    "--expected-enriched-tag=missing.required.tag",
                ],
                cwd=root,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            output = result.stdout + result.stderr
            self.assertEqual(1, result.returncode, output)
            self.assertIn("missing expected tag", output)
            self._assert_uploader_report_failure(report, bep)
        finally:
            _cleanup_tempdir_with_windows_retry(root)

    def test_generated_powershell_uploader_report_classifies_missing_bep_json(self) -> None:
        """Validate PowerShell uploader report explains missing BEP configuration."""
        if os.name == "nt":
            self.skipTest("generated PowerShell uploader execution smoke is covered on non-Windows")
        pwsh = _require_command(self, "pwsh", "pwsh is required for generated PowerShell uploader execution")

        root = Path(tempfile.mkdtemp())
        try:
            (root / "bazel-testlogs").mkdir()
            generated_ps = root / "generated_uploader.ps1"
            generated_ps.write_text(
                _render_uploader_runtime_template("tools/core/uploader_powershell_runtime.ps1.tpl"),
                encoding="utf-8",
            )
            report = root / "uploader-report.json"
            env = os.environ.copy()
            env.update({
                "BUILD_WORKSPACE_DIRECTORY": str(root),
                "RUNFILES_DIR": str(root / "empty.runfiles"),
                "TESTLOGS_DIR": str(root / "bazel-testlogs"),
            })
            env.pop("DD_TEST_OPTIMIZATION_BEP_JSON", None)
            (root / "empty.runfiles").mkdir()

            result = subprocess.run(
                [
                    pwsh,
                    "-NoLogo",
                    "-NoProfile",
                    "-File",
                    str(generated_ps),
                    "--freshness-source=bep",
                    "--freshness-mode=required",
                    "--artifact-source=bep",
                    "--report-json",
                    str(report),
                    "--dry-run",
                ],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )

            self.assertNotEqual(0, result.returncode)
            body = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual("missing_bep_json", body["result"]["reason_code"])
            self.assertFalse(body["upload"]["attempted"])
        finally:
            _cleanup_tempdir_with_windows_retry(root)

    def test_uploader_staging_cleanup_normalizes_physical_paths(self) -> None:
        """Validate staging cleanup tolerates symlink-normalized temp roots."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        self.assertIn('full_runs_root="$(cd "$runs_root"', bash_text)
        self.assertIn('full_staged_root="$(cd "$staged_root"', bash_text)
        self.assertIn('"$full_runs_root"/*) rm -rf "$full_staged_root"', bash_text)
        self.assertNotIn('"$runs_root"/*) rm -rf "$staged_root"', bash_text)
        self.assertIn("$fullRoot = Resolve-DirectoryPhysicalPath $stagedRoot", powershell_text)
        self.assertIn("$fullRuns = Resolve-DirectoryPhysicalPath $runsRoot", powershell_text)
        self.assertIn("Test-PathUnderDirectory $fullRoot $fullRuns", powershell_text)

    def test_uploader_freshness_flags_have_source_neutral_ci_errors_and_precedence(self) -> None:
        """Validate new freshness flags own precedence and auto-mode CI guidance."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        for text in (bash_text, powershell_text):
            self.assertIn("freshness filtering is required in CI or required mode", text)
            self.assertIn("--build_event_json_file", text)
            self.assertIn("--freshness-source=bep --freshness-mode=required", text)
            self.assertIn("BEP required freshness cannot authorize", text)
            self.assertIn("BEP freshness source was selected but no BEP JSON file was configured", text)

        self.assertIn("FRESHNESS_MODE_HAS_NEW_CONFIG", bash_text)
        self.assertIn("if (( FRESHNESS_MODE_HAS_NEW_CONFIG == 0 ))", bash_text)
        self.assertIn("FRESHNESS_DISABLED_EXPLICIT", bash_text)
        self.assertIn("$FreshnessModeHasNewConfig", powershell_text)
        self.assertIn("if (-not $FreshnessModeHasNewConfig)", powershell_text)
        self.assertIn("$FreshnessDisabledExplicit", powershell_text)
        self.assertNotIn('resolve_runtime_file_path "$DEFAULT_EXECUTION_LOG_JSON"', bash_text)
        self.assertNotIn("Resolve-RuntimeFilePath $script:DefaultExecutionLogJson", powershell_text)

    def test_uploader_skips_empty_output_dirs_before_freshness_metadata_gate(self) -> None:
        """Validate BEP required mode ignores empty control test.outputs directories."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        self.assertIn("payload_dir_has_replayable_files()", bash_text)
        self.assertIn("test_payload_dir_has_candidate_files()", bash_text)
        self.assertRegex(
            bash_text,
            r'test_payload_dir_has_candidate_files "\$tests_dir" \|\| continue\s+'
            r'test_output_dir_is_freshness_eligible "\$outputs_dir" \|\| continue',
        )
        self.assertRegex(
            bash_text,
            r'payload_dir_has_replayable_files "\$cov_dir" \|\| continue\s+'
            r'test_output_dir_is_freshness_eligible "\$outputs_dir" \|\| continue',
        )
        self.assertRegex(
            bash_text,
            r'payload_dir_has_replayable_files "\$telemetry_dir" \|\| continue\s+'
            r'test_output_dir_is_freshness_eligible "\$outputs_dir" \|\| continue',
        )

        self.assertIn("function Test-PayloadDirHasReplayableFiles", powershell_text)
        self.assertIn("function Test-TestPayloadDirHasCandidateFiles", powershell_text)
        self.assertRegex(
            powershell_text,
            r'if \(-not \(Test-TestPayloadDirHasCandidateFiles \$testsDir\)\) \{ continue \}\s+'
            r'if \(-not \(Test-OutputDirFreshnessEligible \$outputsDir\.FullName\)\) \{ continue \}',
        )
        self.assertRegex(
            powershell_text,
            r'if \(-not \(Test-PayloadDirHasReplayableFiles \$covDir\)\) \{ continue \}\s+'
            r'if \(-not \(Test-OutputDirFreshnessEligible \$outputsDir\.FullName\)\) \{ continue \}',
        )
        self.assertRegex(
            powershell_text,
            r'if \(-not \(Test-PayloadDirHasReplayableFiles \$telemetryDir\)\) \{ continue \}\s+'
            r'if \(-not \(Test-OutputDirFreshnessEligible \$outputsDir\.FullName\)\) \{ continue \}',
        )

    def test_uploader_dry_run_validates_default_enrichment_tags(self) -> None:
        """Validate dry-run checks the git and Bazel tags needed by downstream upload."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        for tag in [
            "git.repository_url",
            "git.commit.sha",
            "bazel.target",
            "bazel.package",
        ]:
            self.assertIn(tag, bash_text)
            self.assertIn(tag, powershell_text)

        self.assertIn("missing expected tag(s)", bash_text)
        self.assertIn("missing expected tag(s)", powershell_text)
        self.assertIn(
            "--expected-enriched-tag=bazel.go.payload_selection",
            _runfile("tools/tests/integration/run_mock_server_tests.sh").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "--expected-enriched-tag=bazel.go.payload_selection",
            _runfile("tools/tests/integration/run_mock_server_tests.ps1").read_text(encoding="utf-8"),
        )

    def test_uploader_enriches_span_event_payloads(self) -> None:
        """Validate Go tracer span events are not excluded from metadata enrichment."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        self.assertIn("Go test\n# payloads can encode CI Visibility test data as span events", bash_text)
        self.assertNotIn('if (.type? == "span") then .', bash_text)
        self.assertNotIn('select((.type // "") != "span")', bash_text)
        self.assertIn("events still receive context and Bazel tags before this CODEOWNERS pass", bash_text)

        self.assertIn("Go test payloads can encode CI Visibility test data as span events", powershell_text)
        self.assertIn("events still receive context and Bazel tags before this CODEOWNERS pass", powershell_text)
        self.assertNotIn('[string]$eventType -eq "span"', powershell_text)

    def test_bash_uploader_batches_codeowners_payload_updates(self) -> None:
        """Validate CODEOWNERS enrichment rewrites each payload only once."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")

        self.assertIn('jq --rawfile assignments "$assignments"', bash_text)
        self.assertIn("One atomic replacement avoids rewriting the full payload per event", bash_text)
        self.assertNotIn('jq --arg owners "$owners_json" --argjson idx "$idx"', bash_text)

    def test_uploader_skips_empty_test_payload_placeholders(self) -> None:
        """Validate empty JSON placeholders are not uploaded as test payloads."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )

        self.assertIn("test_payload_has_events()", bash_text)
        self.assertIn("Malformed JSON must stay on the normal upload path", bash_text)
        self.assertNotIn("jq -r '.events | if type==\"array\" then length else 0 end' \"$file\" 2>/dev/null || echo \"\"", bash_text)
        self.assertIn("skipping test payload with no events", bash_text)
        self.assertIn("function Test-TestPayloadHasEvents", powershell_text)
        self.assertIn("skipping test payload with no events", powershell_text)

    def test_bash_runtime_prefers_context_override_before_runfiles(self) -> None:
        """Validate bash runtime prefers explicit context override before data files."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        self.assertIn('CONTEXT_JSON_OVERRIDE="${DD_TEST_OPTIMIZATION_CONTEXT_JSON:-}"', bash_text)
        self.assertIn('CONTEXT_MANIFEST_PATH="__DDTPL_CONTEXT_MANIFEST_PATH__"', bash_text)
        self.assertIn('TELEMETRY_FACTS_MANIFEST_PATH="__DDTPL_TELEMETRY_FACTS_MANIFEST_PATH__"', bash_text)
        self.assertIn('context.json resolved via runtime override', bash_text)
        self.assertIn(
            'warning: DD_TEST_OPTIMIZATION_CONTEXT_JSON did not resolve to a readable file; falling back to configured data',
            bash_text,
        )
        self.assertLess(
            bash_text.index('CONTEXT_JSON_OVERRIDE="${DD_TEST_OPTIMIZATION_CONTEXT_JSON:-}"'),
            bash_text.index('CONTEXT_JSON=$(resolve_artifact_path "$CONTEXT_JSON_PATH")'),
        )
        self.assertIn('if [[ -z "$CONTEXT_JSON" ]]; then', bash_text)
        self.assertIn('sibling="$(dirname "$PRIMARY_CONTEXT_JSON")/telemetry_facts.json"', bash_text)

    def test_bash_runtime_supports_multi_context_selection(self) -> None:
        """Validate bash runtime includes bundled-context selection helpers."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        self.assertIn("PRIMARY_CONTEXT_JSON", bash_text)
        self.assertIn("log_stderr()", bash_text)
        self.assertIn("select_context_json_for_payload()", bash_text)
        self.assertIn('payload_repo_name_from_metadata()', bash_text)
        self.assertIn("selected bundled context", bash_text)
        self.assertIn("no bundled context matched repo", bash_text)
        self.assertIn('log_stderr "warning: skipping context enrichment', bash_text)

    def test_bash_runtime_guards_curl_command_substitutions(self) -> None:
        """Validate bash runtime captures curl failures without set -e aborts."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        self.assertIn("if http=$(curl_agentless -f -sS", bash_text)
        self.assertIn("if http=$(curl -f -sS", bash_text)
        self.assertIn("rc=$?", bash_text)
        self.assertIn('http="${http:-000}"', bash_text)

    def test_bash_runtime_scans_physical_testlogs_path(self) -> None:
        """Validate bash runtime follows bazel-testlogs symlinks for discovery."""
        bash_text = _runfile("tools/core/uploader_bash_runtime.sh.tpl").read_text(encoding="utf-8")
        self.assertIn('TESTLOGS_SCAN_DIR="$(cd "$TESTLOGS_DIR" 2>/dev/null && pwd -P)"', bash_text)
        self.assertIn('TESTLOGS_SCAN_DIRS+=("$TESTLOGS_SCAN_DIR")', bash_text)
        self.assertIn('find "$scan_dir"', bash_text)

    def test_powershell_runtime_temp_and_testlogs_guards(self) -> None:
        """Validate PowerShell runtime temp fallback and TESTLOGS_DIR checks."""
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        self.assertIn("[System.IO.Path]::GetTempPath()", powershell_text)
        self.assertIn("unable to determine a temporary directory (TEMP/GetTempPath)", powershell_text)
        self.assertIn("Test-Path -LiteralPath $env:TESTLOGS_DIR -PathType Container", powershell_text)
        self.assertIn("TESTLOGS_DIR is set but is not a directory", powershell_text)
        self.assertIn("Resolve-DirectoryPhysicalPath", powershell_text)
        self.assertIn("$script:TestlogsScanDirs.Add($TestlogsScanDir)", powershell_text)
        self.assertIn("Path = $scanDir", powershell_text)

    def test_powershell_runtime_max_depth_warning(self) -> None:
        """Validate PowerShell runtime emits visible max-depth compatibility warning."""
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        self.assertIn("warning: DD_TEST_OPTIMIZATION_MAX_DEPTH ignored", powershell_text)

    def test_powershell_runtime_prefers_context_override_before_runfiles(self) -> None:
        """Validate PowerShell runtime prefers explicit context override before data files."""
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        self.assertIn("$ContextJsonOverride = $env:DD_TEST_OPTIMIZATION_CONTEXT_JSON", powershell_text)
        self.assertIn('$ContextManifestPath = "__DDTPL_CONTEXT_MANIFEST_PATH__"', powershell_text)
        self.assertIn('$TelemetryFactsManifestPath = "__DDTPL_TELEMETRY_FACTS_MANIFEST_PATH__"', powershell_text)
        self.assertIn("context.json resolved via runtime override", powershell_text)
        self.assertIn(
            "warning: DD_TEST_OPTIMIZATION_CONTEXT_JSON did not resolve to a readable file; falling back to configured data",
            powershell_text,
        )
        self.assertLess(
            powershell_text.index("$ContextJsonOverride = $env:DD_TEST_OPTIMIZATION_CONTEXT_JSON"),
            powershell_text.index("$script:PrimaryContextJson = Resolve-ArtifactPath $ContextJsonPath"),
        )
        self.assertIn("if (-not $script:PrimaryContextJson) {", powershell_text)
        self.assertIn('Join-Path (Split-Path -Parent $script:PrimaryContextJson) "telemetry_facts.json"', powershell_text)

    def test_powershell_runtime_supports_multi_context_selection(self) -> None:
        """Validate PowerShell runtime includes bundled-context selection helpers."""
        powershell_text = _runfile("tools/core/uploader_powershell_runtime.ps1.tpl").read_text(
            encoding="utf-8"
        )
        self.assertIn("$script:PrimaryContextJson", powershell_text)
        self.assertIn("function Log-Stderr", powershell_text)
        self.assertIn("Load-ContextManifestEntries", powershell_text)
        self.assertIn("Resolve-ContextJsonForPayload", powershell_text)
        self.assertIn("selected bundled context", powershell_text)
        self.assertIn("no bundled context matched repo", powershell_text)
        self.assertIn("Log-Stderr \"warning: skipping context enrichment", powershell_text)


class GoWorkspaceIntegrationTests(unittest.TestCase):
    def test_generated_consumers_register_shell_toolchains(self) -> None:
        """Both fetch paths initialize the shell rules used by collect_coverage."""
        bash = _require_functional_bash(self)
        source = _runfile("tools/tests/integration/run_workspace_go_integration.sh").read_text(
            encoding="utf-8"
        )
        quote = source[source.index("bzl_quote() {"):source.index("\nsha256_file() {")]
        writer = source[
            source.index("write_positive_workspace() {"):
            source.index("\nrun_positive_fixture() {")
        ]
        env = {
            **os.environ,
            "PYTHON": sys.executable,
            "REPO_ROOT": "/fixture/rules with spaces",
            "ARCHIVE_URL": "file:///fixture/rules.tar.gz",
            "ARCHIVE_SHA256": "a" * 64,
            "ARCHIVE_NAME": "rules-fixture",
            "RULES_GO_VERSION": "0.60.0",
            "GO_VERSION": "1.25.0",
            "SERVICE_NAME": "fixture-service",
            "MODULE_IMPORTPATH": "example.com/fixture",
            "OUT_DIR": "custom_topt",
        }
        for fetch_mode in ("local", "archive"):
            with self.subTest(fetch_mode=fetch_mode), tempfile.TemporaryDirectory() as tmp:
                subprocess.run(
                    [
                        bash, "-eu", "-c",
                        quote + writer + '\nwrite_positive_workspace "$1" "$2"',
                        "fixture", tmp, fetch_mode,
                    ],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                workspace = ast.parse(Path(tmp, "WORKSPACE").read_text(encoding="utf-8"))
                calls = [
                    node.value for node in workspace.body
                    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                ]
                shell_load = next(
                    (
                        index for index, call in enumerate(calls)
                        if call.func.id == "load"
                        and call.args[0].value == "@rules_shell//shell:repositories.bzl"
                    ),
                    None,
                )
                self.assertIsNotNone(shell_load, "WORKSPACE must load rules_shell initialization")
                self.assertEqual(
                    ["rules_shell_dependencies", "rules_shell_toolchains"],
                    [arg.value for arg in calls[shell_load].args[1:]],
                )
                names = [call.func.id for call in calls]
                self.assertLess(names.index("go_rules_dependencies"), shell_load)
                self.assertLess(shell_load, names.index("rules_shell_dependencies"))
                self.assertLess(names.index("rules_shell_dependencies"), names.index("rules_shell_toolchains"))
                self.assertEqual(1, names.count("rules_shell_toolchains"))
                self.assertLess(
                    names.index("go_register_toolchains"),
                    names.index("topt_go_ddtest_workspace_repositories"),
                )
                # The helper requires rules_go to be declared before it runs.
                rules_go_archive = next(
                    index for index, call in enumerate(calls)
                    if call.func.id == "http_archive"
                    and any(keyword.arg == "name" and keyword.value.value == "io_bazel_rules_go" for keyword in call.keywords)
                )
                if fetch_mode == "archive":
                    self.assertLess(rules_go_archive, names.index("datadog_go_test_optimization_workspace_repositories"))


class MockDdServerTests(unittest.TestCase):
    """Test case group covering MockDdServerTests behaviors."""
    @classmethod
    def setUpClass(cls) -> None:
        """Execute setUpClass lifecycle behavior."""
        cls.mod = _load_module(
            "mock_dd_server_mod",
            "tools/tests/integration/mock_dd_server.py",
        )

    def test_require_single_header_rejects_duplicates(self) -> None:
        """Validate require single header rejects duplicates behavior."""
        from email.message import Message

        headers = Message()
        headers.add_header("DD-API-KEY", "a")
        headers.add_header("DD-API-KEY", "b")
        value, err = self.mod._require_single_header(headers, "DD-API-KEY")
        self.assertIsNone(value)
        self.assertEqual("duplicate DD-API-KEY headers", err)

    def test_normalize_headers_redacts_api_key(self) -> None:
        """Validate normalize headers redacts api key behavior."""
        out = self.mod._normalize_headers({"DD-API-KEY": "secret", "Content-Type": "application/json"})
        self.assertEqual("<redacted>", out["DD-API-KEY"])
        self.assertEqual("application/json", out["Content-Type"])

    def test_decode_uploader_coverage_payload_reads_coveragex_part(self) -> None:
        """Validate decode uploader coverage payload reads coveragex part behavior."""
        boundary = "abc123"
        body = (
            f"--{boundary}\r\n"
            "Content-Disposition: form-data; name=\"coveragex\"; filename=\"coverage.json\"\r\n"
            "Content-Type: application/json\r\n\r\n"
            "{\"mock_mode\":\"ok\"}\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        fake_handler = types.SimpleNamespace(headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        decoded = self.mod._Handler._decode_uploader_coverage_payload(fake_handler, body)
        self.assertEqual({"mock_mode": "ok"}, decoded)

    def test_payload_contains_resource(self) -> None:
        """Validate payload contains resource behavior."""
        payload = {"events": [{"content": {"resource": "target"}}]}
        fake_handler = types.SimpleNamespace()
        self.assertTrue(self.mod._Handler._payload_contains_resource(fake_handler, payload, "target"))
        self.assertFalse(self.mod._Handler._payload_contains_resource(fake_handler, payload, "missing"))

    def test_service_response_versions_are_reloaded_and_scoped(self) -> None:
        """Validate mutable mock responses affect only the selected service/module."""
        fixtures = {
            "settings": {
                "data": {
                    "attributes": {"known_tests_enabled": True},
                },
            },
            "known_tests": {
                "data": {
                    "attributes": {"tests": {}},
                },
            },
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            versions_path = Path(temp_dir) / "versions.json"
            versions_path.write_text(
                json.dumps(
                    {
                        "services": {
                            "service-a": {
                                "modules": {"module.x": "v1", "module.y": "v1"},
                                "settings": "v1",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            state = self.mod._ServerState(
                fixtures,
                str(Path(temp_dir) / "requests.jsonl"),
                1024,
                response_versions_path=str(versions_path),
            )

            settings = state.fixture_for_service("settings", "service-a")
            self.assertEqual(
                "v1",
                settings["data"]["attributes"]["mock_response_version"],
            )
            known = state.fixture_for_service("known_tests", "service-a")
            self.assertEqual(
                ["module.x", "module.y"],
                sorted(known["data"]["attributes"]["tests"]),
            )
            self.assertNotIn(
                "mock_response_version",
                fixtures["settings"]["data"]["attributes"],
            )

            versions_path.write_text(
                json.dumps(
                    {
                        "services": {
                            "service-a": {
                                "modules": {"module.x": "v2", "module.y": "v1"},
                                "settings": "v2",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            changed = state.fixture_for_service("known_tests", "service-a")
            tests = changed["data"]["attributes"]["tests"]
            self.assertIn("version_v2", tests["module.x"]["mock_suite"])
            self.assertIn("version_v1", tests["module.y"]["mock_suite"])
            self.assertEqual(
                fixtures["known_tests"],
                state.fixture_for_service("known_tests", "service-b"),
            )

    def test_service_response_versions_reject_malformed_state(self) -> None:
        """Validate malformed mutable response state fails loudly."""
        fixtures = {
            "settings": {"data": {"attributes": {}}},
            "known_tests": {"data": {"attributes": {"tests": {}}}},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            versions_path = Path(temp_dir) / "versions.json"
            versions_path.write_text('{"services":[]}', encoding="utf-8")
            state = self.mod._ServerState(
                fixtures,
                str(Path(temp_dir) / "requests.jsonl"),
                1024,
                response_versions_path=str(versions_path),
            )
            with self.assertRaisesRegex(ValueError, "services must be an object"):
                state.fixture_for_service("settings", "service-a")


if __name__ == "__main__":
    unittest.main()
