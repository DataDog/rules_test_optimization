#!/usr/bin/env python3
# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Validate local Datadog Test Optimization Bazel outputs before upload."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fnmatch
import http.client
import importlib.util
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable, Iterator, NamedTuple
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import unquote, urlparse
import uuid
import zipfile
from topt_runtime.bep_execution import (
    BepTestExecution, ambiguous_execution_outputs, classify_test_shards,
    bep_topology_errors, first_bep_completeness_error, resolve_freshness_policy, completed_empty_test_session,
    canonical_output_directory_key, find_test_output_directories, test_result_event_count, exclusively_cached_labels,
    testlogs_relative_path,
)
from topt_runtime.log_levels import enabled, resolve_log_level


FORBIDDEN_TEST_ENV_RE = re.compile(
    r"--test_env(?:=|\s+)"
    r"(DD_GIT_[A-Z0-9_]*|DD_API_KEY|DD_SITE|DD_TEST_OPTIMIZATION_AGENT_URL|DD_TEST_OPTIMIZATION_AGENTLESS_URL)"
)
VALID_GO_PAYLOAD_SELECTIONS = {
    "module",
    "module_override",
    "full_bundle_disabled",
    "full_bundle_importpath_miss",
    "full_bundle_no_match",
}
VALID_GO_PAYLOAD_SELECTIONS_TEXT = ", ".join(sorted(VALID_GO_PAYLOAD_SELECTIONS))
DEFAULT_ALLOWED_GO_PAYLOAD_SELECTIONS = {
    "module",
    "module_override",
    "full_bundle_disabled",
    "full_bundle_importpath_miss",
}
DOCTOR_EXECROOT_ENV = "DD_TEST_OPTIMIZATION_DOCTOR_EXECROOT"
VALID_FRESHNESS_MODES = {"auto", "required", "optional", "disabled"}
VALID_FRESHNESS_SOURCES = {"auto", "bep", "execution_log"}
VALID_ARTIFACT_SOURCES = {"auto", "bep", "local"}
VALID_REMOTE_ARTIFACT_MODES = {"disabled", "download", "required"}
REMOTE_TEST_OUTPUT_DOWNLOAD_HINT = (
    "rerun them with --remote_download_minimal "
    "--remote_download_regex=.*test[.]outputs.* so Bazel downloads test.outputs locally. "
    "If the test run also uses --zip_undeclared_test_outputs, rerun the doctor/uploader "
    "with --artifact-source=bep so local outputs.zip carriers are materialized before discovery."
)
STAGING_MARKER = ".dd-topt-bep-staged"
MAX_OUTPUTS_TREE_FILES = 10000
MAX_OUTPUTS_TREE_BYTES = 512 * 1024 * 1024
HTTP_DOWNLOAD_ATTEMPTS = 3
HTTP_DOWNLOAD_BACKOFF_INITIAL_SEC = 0.25
HTTP_DOWNLOAD_BACKOFF_MULTIPLIER = 2.0
_LAST_FAILURE_MESSAGE: str | None = None


class BepRemoteOnlyOutput:
    """Fresh BEP output that is not available as a local file in phase 1."""

    def __init__(self, label: str, output_key: str, artifact: str, reason: str) -> None:
        self.label = label
        self.output_key = output_key
        self.artifact = artifact
        self.reason = reason


class BepArtifactReference:
    """One BEP artifact reference associated with a TestResult output."""

    def __init__(
        self,
        *,
        label: str,
        uri: str,
        name: str,
        path: str,
        candidates: list[str],
        fetch_value: str,
        output_key: str,
        cached: bool,
        remote_only: bool,
        is_test_outputs_hint: bool,
        fetch_is_stageable_carrier: bool,
    ) -> None:
        self.label = label
        self.uri = uri
        self.name = name
        self.path = path
        self.candidates = candidates
        self.fetch_value = fetch_value
        self.output_key = output_key
        self.cached = cached
        self.remote_only = remote_only
        self.is_test_outputs_hint = is_test_outputs_hint
        self.fetch_is_stageable_carrier = fetch_is_stageable_carrier


class BepFreshness:
    """Parsed BEP freshness state used by doctor strict expected-target checks."""

    def __init__(
        self,
        eligible_outputs: set[tuple[str, str]],
        cached_outputs: set[tuple[str, str]],
        remote_only_outputs: list[BepRemoteOnlyOutput],
        missing_output_mappings: set[str],
        artifact_references: list[BepArtifactReference] | None = None,
        skipped_targets: set[str] | None = None,
        executions: list[BepTestExecution] | None = None,
        ambiguous_outputs: set[str] | None = None,
        ambiguous_labels: set[str] | None = None,
        completeness_errors: list[tuple[str, str]] | None = None,
        artifact_reference_count: int | None = None,
        artifact_reference_labels: set[str] | None = None,
    ) -> None:
        self.eligible_outputs = eligible_outputs
        self.cached_outputs = cached_outputs
        self.remote_only_outputs = remote_only_outputs
        self.missing_output_mappings = missing_output_mappings
        self.artifact_references = artifact_references or []
        # ddtest counts the references without listing them when nothing stages them.
        self.artifact_reference_count = (len(self.artifact_references) if artifact_reference_count is None
                                         else artifact_reference_count)
        self.artifact_reference_labels = ({ref.label for ref in self.artifact_references}
                                          if artifact_reference_labels is None else artifact_reference_labels)
        self.skipped_targets = skipped_targets or set()
        self.executions = executions or []
        self.ambiguous_outputs = ambiguous_execution_outputs(self.executions).union(
            key for _, key in eligible_outputs.intersection(cached_outputs)).union(ambiguous_outputs or ())
        self.ambiguous_labels = frozenset(ambiguous_labels or ())
        self.ambiguous_outputs = self.ambiguous_outputs.union(key for execution in self.executions if execution.identity[1] in self.ambiguous_labels for key in execution.output_keys)
        self.completeness_errors = tuple(completeness_errors or ())
        self.identified_labels: set[str] = set()


class StagedBepArtifact:
    """A BEP artifact materialized into an owned staging directory."""

    def __init__(
        self,
        label: str,
        output_key: str,
        output_dir: Path,
        staging_root: Path,
        *,
        downloaded: bool,
        remote_only: bool,
        fetch_value: str,
    ) -> None:
        self.label = label
        self.output_key = output_key
        self.output_dir = output_dir
        self.staging_root = staging_root
        self.downloaded = downloaded
        self.remote_only = remote_only
        self.fetch_value = fetch_value


class BepArtifactStageError(Exception):
    """A BEP artifact was found but cannot be safely staged."""


def _fail(message: str) -> None:
    global _LAST_FAILURE_MESSAGE
    _LAST_FAILURE_MESSAGE = message
    print(f"[dd-test-optimization-doctor] {message}", file=sys.stderr)
    raise SystemExit(1)


def _warn(message: str) -> None:
    if enabled("WARN"):
        print(f"[dd-test-optimization-doctor] warning: {message}", file=sys.stderr)


def _info(message: str) -> None:
    if enabled("INFO"):
        print(f"[dd-test-optimization-doctor] {message}", file=sys.stderr)


def _summary(message: str) -> None:
    if enabled("INFO"):
        print(f"[dd-test-optimization-doctor] {message}")


def _load_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except FileNotFoundError:
        _fail(f"missing JSON file: {path}")
    except json.JSONDecodeError as exc:
        _fail(f"invalid JSON in {path}: {exc}")


def _validate_downloader_timeout_sec(value: object) -> float:
    text = str(value)
    if not re.fullmatch(r"[+]?([0-9]+([.][0-9]*)?|[.][0-9]+)", text):
        _fail("--bep-artifact-downloader-timeout-sec must be a finite number greater than zero")
    try:
        timeout = float(text)
    except (TypeError, ValueError):
        _fail("--bep-artifact-downloader-timeout-sec must be a finite number greater than zero")
    if not math.isfinite(timeout) or timeout <= 0:
        _fail("--bep-artifact-downloader-timeout-sec must be a finite number greater than zero")
    return timeout


def _validate_artifact_resolution_args(args: argparse.Namespace) -> None:
    if args.artifact_source not in VALID_ARTIFACT_SOURCES:
        _fail(
            f"unsupported artifact-source {args.artifact_source!r}; expected one of: "
            f"{', '.join(sorted(VALID_ARTIFACT_SOURCES))}"
        )
    if args.remote_artifacts not in VALID_REMOTE_ARTIFACT_MODES:
        _fail(
            f"unsupported remote-artifacts {args.remote_artifacts!r}; expected one of: "
            f"{', '.join(sorted(VALID_REMOTE_ARTIFACT_MODES))}"
        )
    args.bep_artifact_downloader_timeout_sec = _validate_downloader_timeout_sec(
        args.bep_artifact_downloader_timeout_sec
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse doctor runtime arguments, including optional BEP freshness flags."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--expected-target", action="append", default=[])
    parser.add_argument("--expected-targets-file")
    parser.add_argument("--context-entry", action="append", default=[])
    parser.add_argument("--bep-json", action="append", default=[])
    parser.add_argument(
        "--freshness-source",
        choices=sorted(VALID_FRESHNESS_SOURCES),
        default=os.environ.get("DD_TEST_OPTIMIZATION_FRESHNESS_SOURCE", "auto").lower(),
    )
    parser.add_argument(
        "--freshness-mode",
        choices=sorted(VALID_FRESHNESS_MODES),
        default=os.environ.get("DD_TEST_OPTIMIZATION_FRESHNESS_MODE", "auto").lower(),
    )
    parser.add_argument(
        "--artifact-source",
        choices=sorted(VALID_ARTIFACT_SOURCES),
        default=os.environ.get("DD_TEST_OPTIMIZATION_ARTIFACT_SOURCE", "local").lower(),
    )
    parser.add_argument(
        "--remote-artifacts",
        choices=sorted(VALID_REMOTE_ARTIFACT_MODES),
        default=os.environ.get("DD_TEST_OPTIMIZATION_REMOTE_ARTIFACTS", "disabled").lower(),
    )
    parser.add_argument(
        "--artifact-staging-dir",
        default=os.environ.get("DD_TEST_OPTIMIZATION_ARTIFACT_STAGING_DIR", ""),
    )
    parser.add_argument(
        "--bep-artifact-downloader",
        default=os.environ.get("DD_TEST_OPTIMIZATION_BEP_ARTIFACT_DOWNLOADER", ""),
    )
    parser.add_argument(
        "--bep-artifact-downloader-timeout-sec",
        default=os.environ.get("DD_TEST_OPTIMIZATION_BEP_ARTIFACT_DOWNLOADER_TIMEOUT_SEC", "300"),
    )
    parser.add_argument(
        "--report-json",
        default=os.environ.get("DD_TEST_OPTIMIZATION_DOCTOR_REPORT_JSON", ""),
        help="Optional path for a machine-readable doctor diagnostic report.",
    )
    parser.add_argument(
        "--support-bundle",
        default=os.environ.get("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE", ""),
        help="Optional path for a redacted doctor-only support diagnostics zip.",
    )
    parser.add_argument(
        "--support-bundle-collector",
        default=os.environ.get("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_COLLECTOR", ""),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--support-bundle-renderer",
        default=os.environ.get("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_RENDERER", ""),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    if args.expected_targets_file == "":
        _fail("--expected-targets-file must be a nonempty path")
    if args.expected_targets_file is not None:
        target_file = Path(args.expected_targets_file)
        if not target_file.is_absolute():
            target_file = Path(os.environ.get("BUILD_WORKING_DIRECTORY") or Path.cwd()) / target_file
        args.expected_targets_file = str(target_file)
    _validate_artifact_resolution_args(args)
    return args


def _configured_bep_json_files(args: argparse.Namespace) -> list[Path]:
    """Return BEP files selected by CLI or environment with CLI precedence."""
    if args.bep_json:
        raw_files = args.bep_json
    else:
        env_value = os.environ.get("DD_TEST_OPTIMIZATION_BEP_JSON", "")
        raw_files = [env_value] if env_value else []
    return [Path(raw).expanduser().resolve() for raw in raw_files if raw]


def _workspace_root() -> Path:
    return Path(os.environ.get("BUILD_WORKSPACE_DIRECTORY") or os.getcwd()).resolve()


def _runfile_candidate_strings(raw: str) -> list[str]:
    """Return path variants Bazel may use for the same runfile.

    External repository files can appear as `external/<repo>/...` from action
    paths, `<repo>/...` in directory runfiles, or `../<repo>/...` from short
    paths. The doctor accepts all of those forms so WORKSPACE and Bzlmod
    consumers do not need different target definitions.
    """
    raw = raw.replace("\\", "/")
    candidates = [raw]
    stripped = raw
    while stripped.startswith("../"):
        stripped = stripped[3:]
        candidates.append(stripped)
    if raw.startswith("external/"):
        candidates.append(raw[len("external/") :])
    if stripped.startswith("external/"):
        candidates.append(stripped[len("external/") :])
    return list(dict.fromkeys(candidate for candidate in candidates if candidate))


def _runfiles_roots() -> list[Path]:
    """Return directory runfiles roots available to this process."""
    roots: list[Path] = []
    runfiles_dir = os.environ.get("RUNFILES_DIR")
    if runfiles_dir:
        roots.append(Path(runfiles_dir))
    for parent in Path(__file__).resolve().parents:
        if parent.name.endswith(".runfiles"):
            roots.append(parent)
            break
    return list(dict.fromkeys(root.resolve() for root in roots if root.exists()))


def _infer_bazel_execroot(anchor: Path) -> Path | None:
    """Infer the Bazel execroot from a generated output path.

    Windows `bazel run` can launch the doctor without runfiles environment
    variables, while generated config files still live below
    `<output_base>/execroot/<workspace>/bazel-out/...`. Walking upward from the
    config path lets the doctor resolve execroot-relative artifact paths such
    as `external/<repo>/.testoptimization/context.json`.
    """
    start = anchor if anchor.is_dir() else anchor.parent
    for candidate in [start, *start.parents]:
        if (candidate / "external").exists() and (candidate / "bazel-out").exists():
            return candidate.resolve()
        if candidate.parent.name == "execroot" and (candidate / "external").exists():
            return candidate.resolve()
    return None


def _execroot_roots() -> list[Path]:
    """Return Bazel execroot candidates for resolving artifact-relative paths."""
    roots: list[Path] = []
    configured = os.environ.get(DOCTOR_EXECROOT_ENV)
    if configured:
        roots.append(Path(configured))

    cwd = Path.cwd().resolve()
    roots.append(cwd)
    for candidate in [cwd, *cwd.parents]:
        if (candidate / "external").exists() and (candidate / "bazel-out").exists():
            roots.append(candidate)
        elif candidate.parent.name == "execroot" and (candidate / "external").exists():
            roots.append(candidate)

    return list(dict.fromkeys(root.resolve() for root in roots if root.exists()))


def _resolve_execroot_relative_path(candidates: list[str]) -> Path | None:
    """Resolve a path recorded relative to Bazel's execroot."""
    for root in _execroot_roots():
        for candidate in candidates:
            path = root / candidate
            if path.is_file():
                return path.resolve()
            if not candidate.startswith("external/"):
                external_path = root / "external" / candidate
                if external_path.is_file():
                    return external_path.resolve()
    return None


def _lookup_manifest_runfile(candidates: list[str], workspace: str) -> Path | None:
    """Resolve a runfile through RUNFILES_MANIFEST_FILE when directory runfiles are unavailable."""
    manifest = os.environ.get("RUNFILES_MANIFEST_FILE")
    if not manifest:
        return None
    manifest_path = Path(manifest)
    if not manifest_path.is_file():
        return None
    manifest_keys = set(candidates)
    if workspace:
        manifest_keys.update(f"{workspace}/{candidate}" for candidate in candidates)
    with manifest_path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            key, sep, value = line.rstrip("\n").partition(" ")
            if sep and key in manifest_keys:
                return Path(value)
    return None


def _resolve_runfile_path(raw_paths: list[str]) -> Path:
    """Resolve one file from direct paths, directory runfiles, or manifest runfiles."""
    workspace = os.environ.get("DD_TEST_OPTIMIZATION_DOCTOR_RUNFILES_WORKSPACE", "")
    candidates: list[str] = []
    for raw in raw_paths:
        candidates.extend(_runfile_candidate_strings(raw))
    candidates = list(dict.fromkeys(candidates))

    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return path.resolve()

    execroot_match = _resolve_execroot_relative_path(candidates)
    if execroot_match is not None:
        return execroot_match

    roots = _runfiles_roots()
    for root in roots:
        for candidate in candidates:
            path = root / candidate
            if path.is_file():
                return path.resolve()
            if workspace:
                workspace_path = root / workspace / candidate
                if workspace_path.is_file():
                    return workspace_path.resolve()

    manifest_match = _lookup_manifest_runfile(candidates, workspace)
    if manifest_match is not None:
        return manifest_match

    return Path(raw_paths[0])


def _resolve_testlogs_dir(workspace: Path, *, allow_missing: bool = False) -> Path | None:
    override = os.environ.get("TESTLOGS_DIR")
    if override:
        path = Path(override).expanduser()
        if not path.exists():
            _fail(f"TESTLOGS_DIR is set but path does not exist: {path}")
        if not path.is_dir():
            _fail(f"TESTLOGS_DIR is set but is not a directory: {path}")
        return path.resolve()

    candidates = [workspace / "bazel-testlogs", Path.cwd() / "bazel-testlogs"]
    for candidate in candidates:
        if candidate.exists() and candidate.is_dir():
            return candidate.resolve()
    if allow_missing:
        return None
    _fail("could not find bazel-testlogs; set TESTLOGS_DIR or run from the Bazel workspace root")


def _validate_expected_target_label(label: Any) -> str:
    """Validate and return one canonical local expected-target label."""
    if not isinstance(label, str):
        _fail(f"expected target labels must be strings, got {type(label).__name__}")
    if label != label.strip():
        _fail(f"expected target label must not contain surrounding whitespace: {label!r}")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in label):
        _fail(f"expected target label must not contain whitespace or control characters: {label!r}")
    if label.startswith("@"):
        _fail(f"expected_targets does not support external labels, got {label!r}")
    if not label.startswith("//"):
        _fail(f"expected_targets only supports local labels, got {label!r}")
    body = label[2:]
    parts = body.split(":")
    if len(parts) != 2:
        _fail(f"expected target label must include exactly one ':', got {label!r}")
    pkg, target = parts
    if not target:
        _fail(f"expected target label has empty target name: {label!r}")
    if pkg and any(not component or component in {".", ".."} for component in pkg.split("/")):
        _fail(f"expected target label has unsupported package path: {label!r}")
    if any(not component or component in {".", ".."} for component in target.split("/")):
        _fail(f"expected target label has unsupported target path: {label!r}")
    if "*" in label or "..." in label or "\\" in label:
        _fail(f"expected target label must be fully expanded, got {label!r}")
    return label


def _expected_target_root(testlogs_dir: Path, label: str) -> Path:
    """Return the bazel-testlogs target root for one local target label."""
    label = _validate_expected_target_label(label)
    body = label[2:]
    pkg, target = body.split(":", 1)
    parts = [p for p in pkg.split("/") if p]
    return testlogs_dir.joinpath(*parts, target)


class BepTestOutputSources(NamedTuple):
    """Where the BEP says tests ran and wrote their outputs."""

    # Label -> the testlogs roots of its results that ran, in BEP order.
    roots_by_label: dict[str, tuple[Path, ...]]
    # test.outputs key -> the testlogs root of the result that ran and wrote it.
    roots_by_key: dict[str, Path]
    # test.outputs key -> the strategy Bazel ran its attempt with.
    strategies: dict[str, str]


_BAZEL_OUT_TESTLOGS_ROOT = re.compile(r"^(.*?/bazel-out/[^/]+/testlogs)/")


def _bep_test_output_sources(bep_files: list[Path]) -> BepTestOutputSources:
    """Read where the BEP says each test that ran wrote its outputs, and how.

    bazel-testlogs covers only the top-level configuration: a test with its own
    configuration, such as a Go test that sets race, gotags or pure, writes
    under bazel-out/<configuration>-ST-<hash>/testlogs. Each test.outputs key
    takes the root of the result that wrote it, since two runs of a label can
    write to different roots.

    Strategies are the ones Bazel ran each attempt with, such as remote or
    linux-sandbox. Each attempt of a retried test has its own outputs, so an
    attempt that fell back from remote execution keeps its own strategy.

    A cached result adds nothing: its outputs are an earlier run's. A file or
    line it cannot read adds nothing either.
    """
    roots_by_label: dict[str, list[Path]] = {}
    roots_by_key: dict[str, Path] = {}
    strategies: dict[str, str] = {}
    for bep_file in bep_files:
        try:
            handle = bep_file.open(encoding="utf-8-sig")
        except OSError:
            continue
        with handle:
            try:
                for line in handle:
                    if '"testResult"' in line or '"test_result"' in line:
                        _read_test_output_sources(line, roots_by_label, roots_by_key, strategies)
            except (OSError, UnicodeDecodeError):
                continue
    return BepTestOutputSources({label: tuple(roots) for label, roots in roots_by_label.items()},
                                roots_by_key, strategies)


def _read_test_output_sources(
    line: str, roots_by_label: dict[str, list[Path]], roots_by_key: dict[str, Path], strategies: dict[str, str],
) -> None:
    try:
        event = json.loads(line)
    except ValueError:
        return
    event_id = event.get("id") if isinstance(event, dict) else None
    if not isinstance(event_id, dict):
        return
    result_id = _coalesced_field(event_id, "testResult", "test_result", None)
    result = _coalesced_field(event, "testResult", "test_result", None)
    if not isinstance(result_id, dict) or not isinstance(result, dict):
        return
    label = result_id.get("label")
    outputs = _coalesced_field(result, "testActionOutput", "test_action_output", [])
    if not isinstance(label, str) or not label:
        return
    if not isinstance(outputs, list):
        outputs = []
    info = _coalesced_field(result, "executionInfo", "execution_info", {})
    cached = (bool(_coalesced_field(result, "cachedLocally", "cached_locally", False))
              or bool(_coalesced_field(info, "cachedRemotely", "cached_remotely", False)))
    if cached:
        return
    keys = list(dict.fromkeys(key for output in outputs for key in _bep_test_output_keys(output)))
    root = _local_testlogs_root(outputs)
    if root is not None:
        label_roots = roots_by_label.setdefault(label, [])
        if root not in label_roots:
            label_roots.append(root)
        for key in keys:
            roots_by_key.setdefault(key, root)
    strategy = _coalesced_field(info, "strategy", "strategy", "")
    if isinstance(strategy, str) and strategy:
        for key in keys:
            strategies[key] = strategy


def _local_testlogs_root(outputs: list[Any]) -> Path | None:
    """The bazel-out/<configuration>/testlogs root of the first local file that a TestResult names.

    The root is the first such directory in the path, so that a package named
    testlogs stays part of the output's key.
    """
    for output in outputs:
        uri = output.get("uri", "") if isinstance(output, dict) else ""
        if not isinstance(uri, str) or not uri.lower().startswith("file://"):
            continue
        path = _strip_file_uri(uri).replace("\\", "/")
        # file:///C:/... names C:/... on Windows, as _local_artifact_path_from_reference reads it.
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        match = _BAZEL_OUT_TESTLOGS_ROOT.match(path)
        if match:
            return Path(match.group(1))
    return None


def _present_bep_test_output_sources(bep_files: list[Path]) -> BepTestOutputSources:
    """The BEP's output sources, keeping only roots that are directories here.

    A BEP written elsewhere, such as in another container, names roots that do
    not exist on this machine; those tests are still found under bazel-testlogs.
    Roots are resolved, so that they compare with resolved discovery roots.
    """
    if not bep_files:
        return BepTestOutputSources({}, {}, {})
    sources = _bep_test_output_sources(bep_files)
    present: dict[Path, Path | None] = {}

    def resolved_if_present(root: Path) -> Path | None:
        if root not in present:
            present[root] = root.resolve() if root.is_dir() else None
        return present[root]

    roots_by_label = {}
    for label, roots in sources.roots_by_label.items():
        kept = tuple(dict.fromkeys(r for r in (resolved_if_present(root) for root in roots) if r is not None))
        if kept:
            roots_by_label[label] = kept
    roots_by_key = {key: r for key, root in sources.roots_by_key.items() if (r := resolved_if_present(root)) is not None}
    return BepTestOutputSources(roots_by_label, roots_by_key, sources.strategies)


def _candidate_output_dirs_with_bep_roots(testlogs_dir: Path | None, sources: BepTestOutputSources) -> list[Path]:
    """Candidate output directories under bazel-testlogs and the BEP's other roots.

    An output whose key the BEP binds to a root is taken only from that root,
    and another root contributes only the outputs bound to it, so a stale copy
    in either place is left out.
    """
    local = testlogs_dir.resolve() if testlogs_dir is not None else None
    output_dirs = []
    if testlogs_dir is not None:
        for output_dir in _discover_candidate_output_dirs(testlogs_dir):
            root = sources.roots_by_key.get(_output_key_under(testlogs_dir, output_dir))
            if root is None or root == local:
                output_dirs.append(output_dir)
    for root in sorted(set(sources.roots_by_key.values()) - {local}, key=lambda path: path.as_posix()):
        output_dirs.extend(output_dir for output_dir in _discover_candidate_output_dirs(root)
                           if sources.roots_by_key.get(_output_key_under(root, output_dir)) == root)
    return output_dirs


def _bound_output_dirs(
    label: str, output_dirs: list[Path], sources: BepTestOutputSources, testlogs_dir: Path | None,
) -> list[Path]:
    """An expected target's output directories, each from the root that the BEP binds its key to.

    A target that the BEP reports under its own roots keeps an output in one of
    those roots only when one of its runs wrote that key there, so a stale copy
    of another run's output is left out. Under the local testlogs root it keeps
    the outputs whose key no present root binds, as the uploader does: their
    run's root is not on this machine, or the BEP named no test.outputs for
    them. Other targets keep every output.
    """
    roots = sources.roots_by_label.get(label)
    if not roots:
        return output_dirs
    local = testlogs_dir.resolve() if testlogs_dir is not None else None
    bound = []
    for output_dir in output_dirs:
        resolved = _resolved(output_dir)
        # The most specific root decides: a BEP root can sit under TESTLOGS_DIR.
        root = next((root for root in roots if root != local and resolved.is_relative_to(root)), None)
        if root is not None:
            if sources.roots_by_key.get(_output_key_under(root, resolved)) == root:
                bound.append(output_dir)
        elif local is not None and resolved.is_relative_to(local):
            if sources.roots_by_key.get(_output_key_under(local, resolved), local) == local:
                bound.append(output_dir)
    return bound


def _output_key_under(root: Path, output_dir: Path) -> str:
    return canonical_output_directory_key(output_dir.relative_to(root).as_posix())


def _bep_test_output_keys(output: Any) -> set[str]:
    """The test.outputs keys a BEP testActionOutput entry refers to."""
    name = output.get("name", "") if isinstance(output, dict) and isinstance(output.get("name"), str) else ""
    candidates = _bep_canonical_output_key_candidates(output, _bep_file_reference_candidates(output))
    keys = (_bep_test_output_key(candidate, artifact_name=name) for candidate in candidates)
    return {key for key in keys if key.endswith("test.outputs")}


def _resolve_configured_optional_runfile(
    config: dict[str, Any],
    config_path: Path,
    path_key: str,
    short_path_key: str,
) -> Path | None:
    raw_paths = [
        config.get(path_key, ""),
        config.get(short_path_key, ""),
    ]
    raw_paths = [raw for raw in raw_paths if raw]
    if not raw_paths:
        return None

    resolved = _resolve_runfile_path(raw_paths)
    if resolved.is_file():
        return resolved
    for raw in raw_paths:
        sibling = config_path.parent / Path(raw).name
        if sibling.is_file():
            return sibling.resolve()
    return resolved


def _load_expected_targets_file(path: Path) -> list[str]:
    try:
        if not path.is_file():
            _fail(f"expected_targets_file does not exist or is not a file: {path}")
        value = _load_json(path)
    except (OSError, UnicodeError) as exc:
        _fail(f"expected_targets_file could not be read as UTF-8: {path}: {exc}")
    if not isinstance(value, dict):
        _fail("expected_targets_file root must be a JSON object")
    expected_keys = {"schema_version", "targets"}
    if set(value) != expected_keys:
        _fail(
            "expected_targets_file must contain exactly schema_version and targets; "
            f"got {sorted(value)}"
        )
    if value["schema_version"] != 1:
        _fail(
            "expected_targets_file schema_version must be 1, "
            f"got {value['schema_version']!r}"
        )
    targets = value["targets"]
    if not isinstance(targets, list):
        _fail("expected_targets_file targets must be a JSON array")
    normalized = [_validate_expected_target_label(label) for label in targets]
    if len(set(normalized)) != len(normalized):
        _fail("expected_targets_file contains duplicate target labels")
    if normalized != sorted(normalized):
        _fail("expected_targets_file targets must be sorted")
    return normalized


def _resolve_expected_targets(
    config: dict[str, Any],
    config_path: Path,
    runtime_targets: list[str] | None = None,
    runtime_selection: bool = False,
    *,
    runtime_targets_file: Path | None = None,
) -> tuple[list[str], str]:
    static_targets = config["expected_targets"]
    for label in static_targets:
        _validate_expected_target_label(label)

    expected_targets_file = _resolve_configured_optional_runfile(
        config,
        config_path,
        "expected_targets_file_path",
        "expected_targets_file_short_path",
    )
    configured_targets = list(static_targets)
    configured_source = "static" if static_targets else "discovery"
    if expected_targets_file is not None:
        dynamic_targets = _load_expected_targets_file(expected_targets_file)
        if static_targets and set(static_targets) != set(dynamic_targets):
            _fail(
                "static expected_targets and expected_targets_file contain different target sets"
            )
        configured_targets = sorted(set(static_targets)) if static_targets else dynamic_targets
        configured_source = "static_and_file" if static_targets else "file"

    runtime_targets = runtime_targets or []
    normalized_runtime = [_validate_expected_target_label(label) for label in runtime_targets]
    if len(set(normalized_runtime)) != len(normalized_runtime):
        _fail("runtime --expected-target arguments contain duplicate target labels")
    file_targets = _load_expected_targets_file(runtime_targets_file) if runtime_targets_file is not None else []
    normalized_runtime = sorted(set(normalized_runtime).union(file_targets))
    if normalized_runtime:
        if configured_targets and set(configured_targets) != set(normalized_runtime):
            _fail("configured and runtime expected targets contain different target sets")
        return normalized_runtime, "runtime_and_configured" if configured_targets else "runtime"
    if runtime_selection:
        _fail("runtime selection requires at least one --expected-target argument or a nonempty --expected-targets-file")
    return configured_targets, configured_source


_APPARENT_REPO_NAME_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._+-"
)


def _validate_runtime_repo_name(repo_name: str) -> str:
    if not repo_name or any(ch not in _APPARENT_REPO_NAME_CHARS for ch in repo_name):
        _fail(f"context entry has invalid apparent repository name: {repo_name!r}")
    return repo_name


def _load_runtime_contexts(entries: list[str]) -> list[tuple[str, Path]]:
    """Validate keyed runtime context files and their telemetry siblings."""
    contexts: list[tuple[str, Path]] = []
    seen_repos: set[str] = set()
    seen_paths: set[Path] = set()
    for entry in entries:
        repo_name, separator, raw_path = entry.partition("=")
        if not separator or not raw_path:
            _fail("--context-entry must use <apparent-repo-name>=<context-json-path>")
        repo_name = _validate_runtime_repo_name(repo_name)
        if repo_name in seen_repos:
            _fail(f"duplicate --context-entry repository name: {repo_name!r}")
        context_path = Path(raw_path).expanduser().resolve()
        if context_path.name != "context.json" or not context_path.is_file():
            _fail(f"context entry for {repo_name!r} must reference an existing regular context.json file")
        if context_path in seen_paths:
            _fail(f"duplicate --context-entry path: {context_path}")
        telemetry_path = context_path.with_name("telemetry_facts.json")
        if not telemetry_path.is_file():
            _fail(f"context entry for {repo_name!r} is missing sibling telemetry_facts.json")

        context = _load_json(context_path)
        if not isinstance(context, dict):
            _fail(f"runtime context for {repo_name!r} must be a JSON object")
        context_repo = context.get("topt.sync.repository_name")
        service_name = context.get("service.name")
        runtime_name = context.get("runtime.name")
        if context_repo != repo_name:
            _fail(
                f"runtime context repository mismatch: argument={repo_name!r} context={context_repo!r}"
            )
        if not isinstance(service_name, str) or not service_name:
            _fail(f"runtime context for {repo_name!r} is missing service.name")
        if not isinstance(runtime_name, str) or not runtime_name:
            _fail(f"runtime context for {repo_name!r} is missing runtime.name")

        telemetry = _load_json(telemetry_path)
        if not isinstance(telemetry, dict):
            _fail(f"telemetry facts for {repo_name!r} must be a JSON object")
        if telemetry.get("schema_version") != 1:
            _fail(f"telemetry facts for {repo_name!r} must use schema_version 1")
        if not isinstance(telemetry.get("counts"), list) or not isinstance(
            telemetry.get("distributions"), list
        ):
            _fail(f"telemetry facts for {repo_name!r} has an invalid facts schema")
        if telemetry.get("service_name") != service_name:
            _fail(f"runtime context and telemetry service mismatch for {repo_name!r}")
        if telemetry.get("runtime_name") != runtime_name:
            _fail(f"runtime context and telemetry runtime mismatch for {repo_name!r}")

        seen_repos.add(repo_name)
        seen_paths.add(context_path)
        contexts.append((repo_name, context_path))
    return sorted(contexts, key=lambda item: item[0])


def _expected_target_outputs(testlogs_dir: Path | None, label: str, *, allow_missing: bool = False) -> list[Path]:
    """Return all test.outputs directories for one expected local target.

    Bazel can nest outputs under shard/retry directories, so strict expected
    targets discover recursively below the target root instead of assuming only
    `<pkg>/<target>/test.outputs`.
    """
    if testlogs_dir is None:
        if allow_missing:
            return []
        _fail(f"cannot resolve expected target {label}: bazel-testlogs directory not found")
    target_root = _expected_target_root(testlogs_dir, label)
    if not target_root.exists():
        if allow_missing:
            return []
        _fail(_missing_expected_target_message(label, target_root, "output root"))
    output_dirs = list(find_test_output_directories(target_root, root_is_target=True))
    if not output_dirs:
        if allow_missing:
            return []
        _fail(_missing_expected_target_message(label, target_root, "test.outputs directory"))
    return output_dirs


def _expected_targets_outputs(
    testlogs_dir: Path | None, labels: list[str], *, allow_missing: bool = False,
    testlogs_dirs_by_label: dict[str, tuple[Path, ...]] | None = None,
) -> list[tuple[str, list[Path]]]:
    """Each expected target's outputs, as _expected_target_outputs finds them.

    A target that the BEP reports under other testlogs roots is found there
    instead of under testlogs_dir, in every root that one of its runs used.
    With ddtest, one discovery walks every target root in parallel; if it
    fails, the doctor warns and walks them itself.
    """
    by_label = testlogs_dirs_by_label or {}

    def root_dirs(label: str) -> tuple[Path | None, ...]:
        return by_label.get(label) or (testlogs_dir,)

    def walk(label: str) -> list[Path]:
        dirs = root_dirs(label)
        if len(dirs) == 1:
            return _expected_target_outputs(dirs[0], label, allow_missing=allow_missing)
        outputs = [output for root in dirs for output in _expected_target_outputs(root, label, allow_missing=True)]
        if not outputs and not allow_missing:
            _expected_target_outputs(dirs[0], label)
        return outputs

    if any(root is None for label in labels for root in root_dirs(label)) or _run_cache is None \
            or _run_cache.inspector is None:
        return [(label, walk(label)) for label in labels]
    pairs = [(label, _expected_target_root(root, label)) for label in labels for root in root_dirs(label)]
    roots = [root for _label, root in pairs]
    request = json.dumps({"schema_version": 1, "scan_roots": [], "max_depth": 0, "staged_output_keys": [],
                          "target_roots": [str(root) for root in roots]})
    try:
        completed = subprocess.run(
            [str(_run_cache.inspector), "instrument", "bazel", "discover"],
            input=request, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        if completed.returncode != 0:
            raise ValueError(completed.stderr.strip() or f"exit status {completed.returncode}")
        report = json.loads(completed.stdout)
        targets = report["targets"]
        if report.get("schema_version") != 1 or len(targets) != len(roots) or any(
                target["root"] != str(root) for target, root in zip(targets, roots)):
            raise ValueError("unexpected discovery report")
        found = [(bool(target["exists"]), [Path(path) for path in target["outputs"]]) for target in targets]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _warn(f"ddtest could not find the expected targets' outputs ({exc}); finding them without it")
        return [(label, walk(label)) for label in labels]
    found_by_label: dict[str, list[tuple[Path, bool, list[Path]]]] = {}
    for (label, root), (exists, outputs) in zip(pairs, found):
        found_by_label.setdefault(label, []).append((root, exists, outputs))
    results = []
    for label in labels:
        outputs = [output for _root, _exists, root_outputs in found_by_label[label] for output in root_outputs]
        if not outputs and not allow_missing:
            root, exists, _outputs = found_by_label[label][0]
            _fail(_missing_expected_target_message(
                label, root, "test.outputs directory" if exists else "output root"))
        results.append((label, outputs))
    return results


def _missing_expected_target_message(label: str, target_root: Path, missing_part: str) -> str:
    """Return an actionable error for expected targets with no local outputs."""
    return (
        f"expected target {missing_part} not found for {label}: {target_root}. "
        "Run this exact instrumented test target before running the doctor. "
        "Do not list build-only, wrapper-only, or analysis-only targets in "
        "expected_targets. If tests ran with remote execution or remote cache, "
        f"{REMOTE_TEST_OUTPUT_DOWNLOAD_HINT}"
    )


def _coalesced_field(obj: Any, camel: str, snake: str, default: Any = None) -> Any:
    """Read a BEP JSON field accepting camelCase and snake_case spellings."""
    if not isinstance(obj, dict):
        return default
    if camel in obj:
        return obj[camel]
    if snake in obj:
        return obj[snake]
    return default


def _bep_file_reference_candidates(file_obj: Any) -> list[str]:
    """Return useful path/URI strings from a BEP File JSON object."""
    if isinstance(file_obj, str):
        return [file_obj]
    if not isinstance(file_obj, dict):
        return []
    values = []
    for key in ("uri", "name", "path"):
        value = file_obj.get(key)
        if isinstance(value, str) and value:
            values.append(value)
    path_prefix = _coalesced_field(file_obj, "pathPrefix", "path_prefix", [])
    name = file_obj.get("name")
    if isinstance(path_prefix, list) and isinstance(name, str) and name:
        path_parts = [part for part in path_prefix if isinstance(part, str) and part]
        if path_parts:
            values.append("/".join(path_parts + [name]))
    return values


def _bep_path_prefix_name_candidate(file_obj: Any) -> str:
    """Return the BEP pathPrefix/name reconstruction for one File object."""
    if not isinstance(file_obj, dict):
        return ""
    path_prefix = _coalesced_field(file_obj, "pathPrefix", "path_prefix", [])
    name = file_obj.get("name")
    if not isinstance(path_prefix, list) or not isinstance(name, str) or not name:
        return ""
    path_parts = [part for part in path_prefix if isinstance(part, str) and part]
    if not path_parts:
        return ""
    return "/".join(path_parts + [name])


def _trusted_bep_output_key_candidate(value: str) -> bool:
    """Return true when a fallback BEP value can safely derive an output key."""
    normalized = _strip_file_uri(value).replace("\\", "/").strip("/")
    if not normalized or "/" not in normalized:
        return False
    if _is_remote_only_bep_reference(normalized):
        return False
    parts = [part for part in normalized.split("/") if part]
    return "testlogs" in parts or "bazel-testlogs" in parts


def _bep_canonical_output_key_candidates(file_obj: Any, candidates: list[str]) -> list[str]:
    """Return BEP values allowed to derive the stable upload output key."""
    values: list[str] = []

    def append(value: str) -> None:
        if value and value not in values:
            values.append(value)

    if isinstance(file_obj, dict):
        append(_bep_path_prefix_name_candidate(file_obj))
        path = file_obj.get("path")
        if isinstance(path, str):
            append(path)
    for candidate in candidates:
        if _trusted_bep_output_key_candidate(candidate):
            append(candidate)
    return values


def _bep_artifact_fetch_value(file_obj: Any, candidates: list[str]) -> str:
    """Return the preferred concrete value used to materialize one BEP File."""
    if isinstance(file_obj, dict):
        for key in ("uri", "path"):
            value = file_obj.get(key)
            if isinstance(value, str) and value:
                return value
        reconstructed = _bep_path_prefix_name_candidate(file_obj)
        if reconstructed:
            return reconstructed
    return candidates[0] if candidates else ""


def _strip_file_uri(value: str) -> str:
    """Return a local path-like value for `file://` URI references."""
    if not value.lower().startswith("file://"):
        return value
    parsed = urlparse(value)
    if parsed.scheme != "file":
        return value
    path = unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc not in {"", "localhost"}:
        path = f"//{parsed.netloc}{path}"
    return path


def _local_artifact_path_from_reference(value: str) -> Path:
    """Return a platform-correct Path for a local BEP artifact reference."""
    raw = _strip_file_uri(value)
    if re.match(r"^/[A-Za-z]:[/\\]", raw):
        raw = raw[1:]
    return Path(raw)


def _bep_test_output_key(path_value: str, *, artifact_name: str = "", root_relative: bool = False) -> str:
    """Normalize a BEP output reference to a bazel-testlogs-relative test.outputs key.

    With root_relative, path_value is a local path already relative to its
    testlogs root, so no testlogs component is stripped: a package named
    testlogs keeps its place in the key.
    """
    if not path_value:
        return ""
    if root_relative:
        normalized = path_value.replace("\\", "/").lstrip("/")
    else:
        normalized = _strip_file_uri(path_value)
        normalized = unquote(normalized).replace("\\", "/")
        relative = testlogs_relative_path(normalized)
        normalized = relative if relative != normalized else normalized.lstrip("/")

    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")

    # File.name supplies the relative path inside undeclared outputs. Use it
    # before heuristic directory spellings: target names and payload paths may
    # themselves contain test.outputs or retry-shaped components.
    if artifact_name.startswith("test.outputs/"):
        suffix = artifact_name[len("test.outputs/"):]
        if suffix and normalized.endswith("/" + suffix):
            root = normalized[:-len(suffix)].rstrip("/")
            key = canonical_output_directory_key(root)
            if key.endswith("/test.outputs"):
                return key.lstrip("/")

    marker = "/test.outputs/"
    retry_log = re.search(r"(?:^|/)test_attempts/attempt_([0-9]+)[.](?:log|xml)$", normalized)
    if normalized.endswith("/test.outputs"):
        pass
    elif normalized.endswith("/test.log") or normalized.endswith("/test.xml"):
        normalized = normalized.rsplit("/", 1)[0] + "/test.outputs"
    elif retry_log:
        normalized = normalized[:retry_log.start()] + "/test_attempts/attempt_" + retry_log[1] + ".outputs/test.outputs"
    elif canonical_output_directory_key(normalized).endswith("/test.outputs"):
        normalized = canonical_output_directory_key(normalized)
    elif marker in normalized:
        normalized = normalized.rsplit(marker, 1)[0] + "/test.outputs"
    elif normalized.endswith("/outputs.zip"):
        normalized = normalized.rsplit("/", 1)[0] + "/test.outputs"
    else:
        retries = list(re.finditer(r"(?:^|/)test_attempts/attempt_[0-9]+[.]outputs(?:/|$)", normalized))
        if retries:
            normalized = normalized[:retries[-1].end()].rstrip("/") + "/test.outputs"
        else:
            return ""


    return normalized.lstrip("/")


def _is_remote_only_bep_reference(path_value: str) -> bool:
    """Return true when a BEP file reference is not locally materialized in phase 1."""
    if not path_value:
        return False
    lowered = path_value.lower()
    if lowered.startswith("file://"):
        return False
    if re.match(r"^[a-z][a-z0-9+.-]*://", lowered):
        return True
    if lowered.startswith("blobs/") or re.match(r"^[0-9a-f]{32,}/[0-9]+$", lowered):
        return True
    return False


def _is_http_artifact_reference(value: str) -> bool:
    """Return true when a BEP artifact reference is an HTTP(S) URI."""
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _display_artifact_reference(value: str) -> str:
    """Return a customer-facing artifact reference without URL secrets."""
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        lowered = value.lower()
        if lowered.startswith("http://") or lowered.startswith("https://"):
            return f"{lowered.split('://', 1)[0]}://redacted-invalid-url"
        return value
    if parsed.scheme.lower() not in {"http", "https"}:
        return value
    host = parsed.hostname or ""
    if not host:
        return f"{parsed.scheme}://redacted-invalid-url"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is not None:
        host = f"{host}:{port}"
    redacted = urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    return redacted or f"{parsed.scheme}://redacted-host"


def _bep_test_outputs_artifact_hint(path_value: str) -> bool:
    """Return true when a BEP reference appears to describe undeclared test outputs."""
    if not path_value:
        return False
    normalized = _strip_file_uri(path_value).replace("\\", "/").lower()
    return (
        normalized == "test.outputs"
        or normalized == "outputs.zip"
        or "/test.outputs/" in normalized
        or normalized.endswith("/test.outputs")
        or normalized.endswith("/outputs.zip")
    )


def _bep_stageable_artifact_carrier_hint(file_obj: Any, candidates: list[str]) -> bool:
    """Return true when a BEP File can materialize one complete test.outputs tree."""
    values: list[str] = []

    def append(value: Any) -> None:
        if isinstance(value, str) and value:
            values.append(value)

    if isinstance(file_obj, dict):
        append(file_obj.get("name"))
        append(file_obj.get("path"))
        append(_bep_path_prefix_name_candidate(file_obj))
        uri = file_obj.get("uri")
        if (
            isinstance(uri, str)
            and uri
            and not _is_remote_only_bep_reference(uri)
            and _trusted_bep_output_key_candidate(uri)
        ):
            append(uri)
    else:
        values.extend(candidates)

    for value in values:
        normalized = _strip_file_uri(value).replace("\\", "/").lower().rstrip("/")
        if normalized in {"test.outputs", "outputs.zip"}:
            return True
        if normalized.endswith("/test.outputs") or normalized.endswith("/outputs.zip"):
            return True
    return False


def _create_staging_run_dir(staging_dir: Path) -> Path:
    """Create a per-run staging root below the configured staging directory."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    run_dir = staging_dir / "__runs" / uuid.uuid4().hex
    run_dir.mkdir(parents=True)
    return run_dir


def _prepare_staging_destination(staging_dir: Path, output_key: str) -> tuple[Path, Path]:
    """Return temporary and final destinations for one staged test.outputs key."""
    if not output_key or output_key.startswith("/") or ".." in output_key.split("/"):
        _fail(f"unsafe BEP output key for staging: {output_key!r}")
    dst = staging_dir / output_key
    resolved_staging = staging_dir.resolve()
    resolved_dst_parent = dst.parent.resolve()
    if resolved_staging not in [resolved_dst_parent, *resolved_dst_parent.parents]:
        _fail(f"unsafe BEP staging destination outside staging dir: {dst}")
    if dst.exists():
        marker = dst / STAGING_MARKER
        if not marker.exists():
            _fail(f"refusing to replace non-owned BEP staging directory: {dst}")
        shutil.rmtree(dst)
    tmp = dst.parent / f".{dst.name}.tmp-{uuid.uuid4().hex}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    return tmp, dst


def _commit_staging_destination(tmp: Path, dst: Path) -> None:
    """Atomically publish a validated staged test.outputs directory."""
    (tmp / STAGING_MARKER).write_text("owned by dd-test-optimization BEP staging\n", encoding="utf-8")
    tmp.rename(dst)


def _discard_staging_destination(tmp: Path) -> None:
    """Discard a temporary staging destination if it exists."""
    shutil.rmtree(tmp, ignore_errors=True)


def _copy_tree_contents(src: Path, dst: Path) -> None:
    """Copy a local test.outputs tree into an empty staging destination."""
    file_count = 0
    byte_count = 0
    for root, dirs, files in os.walk(src):
        rel_root = Path(root).relative_to(src)
        for dirname in list(dirs):
            source_dir = Path(root) / dirname
            if source_dir.is_symlink():
                raise BepArtifactStageError(
                    f"refusing to stage symlink directory from BEP artifact source: {source_dir}"
                )
            (dst / rel_root / dirname).mkdir(parents=True, exist_ok=True)
        for filename in files:
            file_count += 1
            if file_count > MAX_OUTPUTS_TREE_FILES:
                raise BepArtifactStageError(f"BEP test.outputs tree has too many files: {src}")
            source_file = Path(root) / filename
            if source_file.is_symlink():
                raise BepArtifactStageError(f"refusing to stage symlink from BEP artifact source: {source_file}")
            try:
                size = source_file.stat().st_size
            except OSError as exc:
                raise BepArtifactStageError(f"failed to stat BEP artifact file {source_file}: {exc}") from exc
            byte_count += size
            if byte_count > MAX_OUTPUTS_TREE_BYTES:
                raise BepArtifactStageError(f"BEP test.outputs tree is too large: {src}")
            target_file = dst / rel_root / filename
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, target_file)


def _extract_outputs_zip(zip_path: Path, dst: Path) -> None:
    """Safely extract an outputs.zip archive into an empty staging destination."""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            planned_members = []
            file_count = 0
            byte_count = 0
            resolved_dst = dst.resolve()
            for member in archive.infolist():
                name = member.filename.replace("\\", "/").rstrip("/")
                parts = name.split("/") if name else []
                if (
                    not name
                    or name.startswith("/")
                    or re.match(r"^[A-Za-z]:/", name)
                    or any(part in ("", ".", "..") for part in parts)
                ):
                    raise BepArtifactStageError(f"unsafe path in BEP outputs.zip {zip_path}: {member.filename!r}")
                target = dst / name
                resolved_target = target.resolve()
                if resolved_dst not in [resolved_target, *resolved_target.parents]:
                    raise BepArtifactStageError(f"unsafe path in BEP outputs.zip {zip_path}: {member.filename!r}")
                if len(planned_members) + 1 > MAX_OUTPUTS_TREE_FILES:
                    raise BepArtifactStageError(f"BEP outputs.zip has too many entries: {zip_path}")
                if not member.is_dir():
                    file_count += 1
                    byte_count += member.file_size
                    if byte_count > MAX_OUTPUTS_TREE_BYTES:
                        raise BepArtifactStageError(f"BEP outputs.zip is too large after decompression: {zip_path}")
                planned_members.append((member, target))
            for member, target in planned_members:
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
    except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise BepArtifactStageError(f"invalid BEP outputs.zip {zip_path}: {exc}") from exc


def _output_base_roots() -> list[Path]:
    """Return Bazel output-base candidates derived from known execroot roots."""
    roots: list[Path] = []
    configured = os.environ.get("DD_TEST_OPTIMIZATION_BAZEL_OUTPUT_BASE")
    if configured:
        roots.append(Path(configured).expanduser())
    for root in _execroot_roots():
        if root.parent.name == "execroot":
            roots.append(root.parent.parent)
    return list(dict.fromkeys(root.resolve() for root in roots if root.exists()))


def _resolve_bep_local_artifact_path(value: str, workspace: Path) -> Path:
    """Resolve a local BEP artifact reference from workspace, execroot, or output base."""
    if not value:
        raise BepArtifactStageError("BEP artifact reference is empty")
    path = _local_artifact_path_from_reference(value).expanduser()
    candidates = [path] if path.is_absolute() else []
    if not path.is_absolute():
        candidates.append(workspace / path)
        candidates.extend(root / path for root in _execroot_roots())
        candidates.extend(root / path for root in _output_base_roots())
    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()
    raise BepArtifactStageError(f"BEP artifact is not available locally: {value}")


def _safe_download_fragment(value: str) -> str:
    """Return a filesystem-safe fragment for remote downloader scratch paths."""
    fragment = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
    return fragment or "artifact"


def _dedupe_stageable_artifact_references(
    artifact_references: list[BepArtifactReference],
    *,
    workspace: Path,
    remote_artifacts: str,
) -> tuple[list[BepArtifactReference], set[tuple[str, str]]]:
    """Return unambiguous stageable references and keys with conflicting carriers."""
    by_key: dict[tuple[str, str], list[BepArtifactReference]] = {}
    pass_through: list[BepArtifactReference] = []
    for ref in artifact_references:
        if ref.cached or not ref.fetch_is_stageable_carrier or not ref.output_key:
            pass_through.append(ref)
            continue
        if ref.remote_only and remote_artifacts == "disabled":
            pass_through.append(ref)
            continue
        by_key.setdefault((ref.label, ref.output_key), []).append(ref)

    selected: list[BepArtifactReference] = pass_through[:]
    ambiguous: set[tuple[str, str]] = set()
    for key, refs in by_key.items():
        carrier_groups: dict[tuple[bool, str], list[BepArtifactReference]] = {}
        for ref in refs:
            if ref.remote_only:
                carrier_key = (True, ref.fetch_value)
            else:
                try:
                    resolved = _resolve_bep_local_artifact_path(ref.fetch_value, workspace)
                    carrier_key = (False, str(resolved))
                except BepArtifactStageError:
                    carrier_key = (False, _strip_file_uri(ref.fetch_value).replace("\\", "/"))
            carrier_groups.setdefault(carrier_key, []).append(ref)
        carriers = set(carrier_groups)
        if len(carriers) > 1:
            ambiguous.add(key)
            continue
        selected.append(sorted(next(iter(carrier_groups.values())), key=lambda item: item.fetch_value)[0])
    return sorted(selected, key=lambda item: (item.label, item.output_key, item.fetch_value)), ambiguous


def _download_remote_artifact(
    ref: BepArtifactReference,
    staging_dir: Path,
    downloader: str,
    *,
    timeout_sec: float,
) -> Path | None:
    """Run the configured downloader and return its produced outputs.zip path."""
    safe_label = _safe_download_fragment(ref.label)
    safe_key = _safe_download_fragment(ref.output_key)
    dst = staging_dir / "__downloads" / safe_label / safe_key / "outputs.zip"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        if dst.is_file():
            dst.unlink()
        else:
            raise BepArtifactStageError(f"refusing to replace non-file BEP downloader destination: {dst}")
    cmd = [
        downloader,
        "--uri",
        ref.fetch_value,
        "--name",
        ref.name,
        "--output",
        str(dst),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _warn(f"BEP artifact downloader timed out for {ref.label} after {timeout_sec:g}s")
        return None
    except OSError as exc:
        _warn(f"BEP artifact downloader could not start for {ref.label}: {exc}")
        return None
    if proc.returncode != 0:
        _warn(f"BEP artifact downloader failed for {ref.label} with exit code {proc.returncode}")
        return None
    if not dst.exists():
        return None
    if not dst.is_file():
        raise BepArtifactStageError(f"BEP artifact downloader did not produce a file at {dst}")
    return dst


def _http_download_backoff_seconds(attempt_index: int) -> float:
    return HTTP_DOWNLOAD_BACKOFF_INITIAL_SEC * (HTTP_DOWNLOAD_BACKOFF_MULTIPLIER ** attempt_index)


def _is_retryable_http_download_error(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in {408, 429} or 500 <= exc.code <= 599
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            http.client.IncompleteRead,
            ConnectionResetError,
            BrokenPipeError,
            TimeoutError,
            socket.timeout,
        ),
    )


def _download_http_artifact(
    ref: BepArtifactReference,
    staging_dir: Path,
    *,
    timeout_sec: float,
) -> Path | None:
    """Download an unauthenticated HTTP(S) BEP outputs.zip artifact."""
    safe_label = _safe_download_fragment(ref.label)
    safe_key = _safe_download_fragment(ref.output_key)
    dst = staging_dir / "__downloads" / safe_label / safe_key / "outputs.zip"
    tmp = dst.with_name("outputs.zip.tmp")
    dst.parent.mkdir(parents=True, exist_ok=True)
    for path in (dst, tmp):
        if path.exists():
            if path.is_file():
                path.unlink()
            else:
                raise BepArtifactStageError(f"refusing to replace non-file BEP HTTP download destination: {path}")

    display_uri = _display_artifact_reference(ref.fetch_value)
    last_error: BaseException | None = None
    attempt_count = 0
    for attempt_index in range(HTTP_DOWNLOAD_ATTEMPTS):
        attempt_count = attempt_index + 1
        tmp.unlink(missing_ok=True)
        try:
            request = urllib.request.Request(
                ref.fetch_value,
                headers={"User-Agent": "datadog-rules-test-optimization"},
            )
            with urllib.request.urlopen(request, timeout=timeout_sec) as response, tmp.open("wb") as out:
                length = response.headers.get("Content-Length")
                expected_length: int | None = None
                if length is not None:
                    expected_length = int(length)
                    if expected_length < 0:
                        raise ValueError(f"negative Content-Length: {length}")
                    if expected_length > MAX_OUTPUTS_TREE_BYTES:
                        raise BepArtifactStageError(f"BEP HTTP artifact is too large: {display_uri}")
                total = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_OUTPUTS_TREE_BYTES:
                        raise BepArtifactStageError(f"BEP HTTP artifact is too large: {display_uri}")
                    out.write(chunk)
                if expected_length is not None and total < expected_length:
                    raise http.client.IncompleteRead(b"", expected_length - total)
            tmp.replace(dst)
            _info(
                f"BEP HTTP artifact downloaded for {ref.label} output {ref.output_key}: "
                f"{display_uri} ({total} bytes)"
            )
            return dst
        except BepArtifactStageError:
            tmp.unlink(missing_ok=True)
            raise
        except (
            urllib.error.URLError,
            http.client.IncompleteRead,
            ConnectionResetError,
            BrokenPipeError,
            TimeoutError,
            socket.timeout,
            ValueError,
        ) as exc:
            tmp.unlink(missing_ok=True)
            last_error = exc
            if not _is_retryable_http_download_error(exc) or attempt_index + 1 >= HTTP_DOWNLOAD_ATTEMPTS:
                break
            time.sleep(_http_download_backoff_seconds(attempt_index))
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise BepArtifactStageError(f"failed to write BEP HTTP artifact download {tmp}: {exc}") from exc

    if last_error is not None:
        _warn(
            f"BEP HTTP artifact download failed for {ref.label} after "
            f"{attempt_count} attempts: {display_uri}: {last_error}"
        )
        return None
    return None


def _stage_bep_artifacts(
    freshness: BepFreshness,
    *,
    workspace: Path,
    staging_dir: Path,
    remote_artifacts: str,
    selected_labels: set[str] | None = None,
    downloader: str = "",
    downloader_timeout_sec: float = 300.0,
    owned_run_roots: list[Path] | None = None,
) -> list[StagedBepArtifact]:
    """Materialize fresh BEP artifacts into local test.outputs directories.

    With owned_run_roots, the caller owns the run directory before any data is
    written, including errors or interruption between extraction and commit.
    Otherwise this function cleans its run directory on failure.
    """
    warned: set[str] = set()
    staged: list[StagedBepArtifact] = []
    run_staging_dir = _create_staging_run_dir(staging_dir)
    if owned_run_roots is not None:
        owned_run_roots.append(run_staging_dir)

    def warn_once(message: str) -> None:
        if message not in warned:
            warned.add(message)
            _warn(message)

    def discard_failed_destination(tmp: Path, exc: BaseException) -> None:
        # An uploader-owned transfer or extraction may have already written
        # recoverable bytes. Extraction wraps I/O errors; rejected ZIPs do not.
        if owned_run_roots is None or not (
            isinstance(exc, OSError) or isinstance(exc.__cause__, OSError)
        ):
            _discard_staging_destination(tmp)

    try:
        refs, ambiguous_output_keys = _dedupe_stageable_artifact_references(
            [ref for ref in freshness.artifact_references
             if (selected_labels is None or ref.label in selected_labels)
             and ref.label not in freshness.ambiguous_labels
             and ref.output_key not in freshness.ambiguous_outputs],
            workspace=workspace,
            remote_artifacts=remote_artifacts,
        )
        freshness.ambiguous_outputs = freshness.ambiguous_outputs.union(key for _, key in ambiguous_output_keys)
        if ambiguous_output_keys:
            label, output_key = sorted(ambiguous_output_keys)[0]
            message = f"BEP has multiple distinct stageable carriers for {label} {output_key}"
            if remote_artifacts == "required":
                _fail(message)
            warn_once(message)
        for ref in refs:
            if selected_labels is not None and ref.label not in selected_labels:
                continue
            if ref.cached:
                continue
            display_fetch_value = _display_artifact_reference(ref.fetch_value)
            if ref.is_test_outputs_hint and not ref.output_key:
                message = f"BEP artifact for {ref.label} has no mappable test.outputs key: {display_fetch_value}"
                if remote_artifacts == "required":
                    _fail(message)
                if remote_artifacts == "download":
                    warn_once(message)
                continue
            if not ref.fetch_is_stageable_carrier:
                if ref.remote_only and not ref.is_test_outputs_hint:
                    continue
                if ref.remote_only and remote_artifacts == "required":
                    _fail(
                        f"BEP artifact for {ref.label} is remote-only but not a supported "
                        f"test.outputs carrier: {display_fetch_value}"
                    )
                if ref.remote_only and remote_artifacts == "download":
                    warn_once(
                        f"BEP artifact for {ref.label} is remote-only but not stageable: "
                        f"{display_fetch_value}"
                    )
                continue
            if ref.remote_only:
                if remote_artifacts == "disabled":
                    warn_once(
                        f"BEP artifact for {ref.label} is remote-only but remote artifact "
                        f"download is disabled: {display_fetch_value}"
                    )
                    continue
                if not downloader and not _is_http_artifact_reference(ref.fetch_value):
                    if remote_artifacts == "required":
                        _fail(
                            f"BEP artifact for {ref.label} is remote-only and no downloader is configured: "
                            f"{display_fetch_value}"
                        )
                    warn_once(
                        f"BEP artifact for {ref.label} is remote-only and no downloader is configured: "
                        f"{display_fetch_value}"
                    )
                    continue
            downloaded = False
            # Own an incomplete materialization before any transfer can write
            # bytes. Interruption after download must preserve that carrier too.
            tmp_dst, dst = _prepare_staging_destination(run_staging_dir, ref.output_key)
            try:
                if ref.remote_only:
                    if downloader:
                        source = _download_remote_artifact(
                            ref,
                            run_staging_dir,
                            downloader,
                            timeout_sec=downloader_timeout_sec,
                        )
                    else:
                        source = _download_http_artifact(
                            ref,
                            run_staging_dir,
                            timeout_sec=downloader_timeout_sec,
                        )
                    downloaded = source is not None
                else:
                    source = _resolve_bep_local_artifact_path(ref.fetch_value, workspace)
            except (BepArtifactStageError, OSError) as exc:
                discard_failed_destination(tmp_dst, exc)
                if remote_artifacts == "required":
                    _fail(str(exc))
                warn_once(str(exc))
                continue
            if source is None:
                _discard_staging_destination(tmp_dst)
                if remote_artifacts == "required":
                    _fail(
                        f"BEP artifact for {ref.label} could not be materialized as a local test.outputs carrier: "
                        f"{display_fetch_value}"
                    )
                if remote_artifacts == "download":
                    warn_once(
                        f"BEP artifact for {ref.label} could not be materialized and will be skipped: "
                        f"{display_fetch_value}"
                    )
                continue
            try:
                if downloaded:
                    if not source.is_file() or source.name != "outputs.zip":
                        raise BepArtifactStageError(
                            f"BEP downloader for {ref.label} did not produce an outputs.zip archive: {source}"
                        )
                    _extract_outputs_zip(source, tmp_dst)
                elif source.is_dir():
                    _copy_tree_contents(source, tmp_dst)
                elif source.name == "outputs.zip":
                    _extract_outputs_zip(source, tmp_dst)
                else:
                    raise BepArtifactStageError(
                        f"BEP artifact for {ref.label} is not a supported test.outputs carrier: {source}"
                    )
                _commit_staging_destination(tmp_dst, dst)
            except (BepArtifactStageError, OSError) as exc:
                discard_failed_destination(tmp_dst, exc)
                if remote_artifacts == "required":
                    _fail(str(exc))
                warn_once(str(exc))
                continue
            staged.append(
                StagedBepArtifact(
                    ref.label,
                    ref.output_key,
                    dst,
                    run_staging_dir,
                    downloaded=downloaded,
                    remote_only=ref.remote_only,
                    fetch_value=ref.fetch_value,
                )
            )
        if not staged and (owned_run_roots is None or not any(run_staging_dir.rglob(".test.outputs.tmp-*"))):
            shutil.rmtree(run_staging_dir, ignore_errors=True)
        return sorted(staged, key=lambda item: str(item.output_dir))
    except BaseException:
        if owned_run_roots is None:
            shutil.rmtree(run_staging_dir, ignore_errors=True)
        raise


def _cleanup_staged_bep_run_roots(staged: Iterable[StagedBepArtifact], *, staging_base: Path, owned_run_roots: Iterable[Path] = ()) -> None:
    """Remove owned per-run staging roots after staged outputs are no longer needed."""
    runs_root = (staging_base / "__runs").resolve()
    owned_roots = {root.resolve() for root in owned_run_roots}
    roots = sorted({item.staging_root.resolve() for item in staged}.union(owned_roots))
    for root in roots:
        if root.parent.resolve() != runs_root:
            _fail(f"refusing to clean BEP staging root outside run directory: {root}")
        owned = root in owned_roots
        for item in staged:
            if item.staging_root.resolve() != root:
                continue
            output_dir = item.output_dir.resolve()
            if root not in [output_dir, *output_dir.parents]:
                _fail(f"refusing to clean BEP output outside staging root: {output_dir}")
            if (output_dir / STAGING_MARKER).exists():
                owned = True
        if owned:
            shutil.rmtree(root, ignore_errors=True)


def _artifact_staging_requested(args: argparse.Namespace) -> bool:
    """Return true when CLI/env requested BEP artifact staging."""
    return args.artifact_source == "bep" or (
        args.artifact_source == "auto" and args.remote_artifacts != "disabled"
    )


def _artifact_staging_enabled(args: argparse.Namespace, local_output_keys: set[str]) -> bool:
    """Return true when this invocation should try to stage BEP artifacts."""
    del local_output_keys
    return _artifact_staging_requested(args)


def _artifact_staging_dir(args: argparse.Namespace, workspace: Path) -> Path:
    """Resolve the staging base for BEP artifact materialization."""
    raw = args.artifact_staging_dir or ".topt/bep-artifacts"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = workspace / path
    return path.resolve()


def _selected_bep_artifact_outputs(
    freshness: BepFreshness,
    workspace: Path,
    remote_artifacts: str,
) -> set[tuple[str, str]]:
    """Return BEP artifact output keys selected for materialization."""
    del workspace
    selected: set[tuple[str, str]] = set()
    for ref in freshness.artifact_references:
        if ref.cached or not ref.fetch_is_stageable_carrier or not ref.output_key:
            continue
        if ref.remote_only and remote_artifacts == "disabled":
            continue
        selected.add((ref.label, ref.output_key))
    return selected


def _blocked_bep_artifact_labels(freshness: BepFreshness, remote_artifacts: str) -> set[str]:
    """Return labels whose no-key BEP artifact refs must not fall back to local outputs."""
    if remote_artifacts != "download":
        return set()
    return {
        ref.label
        for ref in freshness.artifact_references
        if not ref.cached and ref.is_test_outputs_hint and not ref.output_key
    }


def _apply_staged_bep_artifacts_to_freshness(
    freshness: BepFreshness,
    staged: list[StagedBepArtifact],
) -> None:
    """Merge successfully staged artifacts into BEP freshness state."""
    staged_pairs = {(item.label, item.output_key) for item in staged}
    conflicting = staged_pairs.intersection(freshness.cached_outputs)
    # Retain the ambiguity until postflight so proven sibling outputs can be
    # processed. Consumers must never authorize these keys for upload.
    freshness.ambiguous_outputs = freshness.ambiguous_outputs.union(key for _, key in conflicting)
    freshness.eligible_outputs.update(staged_pairs)
    if staged_pairs:
        freshness.remote_only_outputs = [
            remote
            for remote in freshness.remote_only_outputs
            if (remote.label, remote.output_key) not in staged_pairs
        ]


def _merge_staged_output_dirs(
    output_dirs: list[Path],
    staged: list[StagedBepArtifact],
    selected_bep_artifact_outputs: set[tuple[str, str]],
    blocked_bep_artifact_labels: set[str],
    target_by_output_dir: dict[Path, str],
    testlogs_dir: Path | None,
) -> tuple[list[Path], dict[Path, str]]:
    """Prefer staged BEP outputs and suppress selected stale local fallbacks."""
    selected_keys = {output_key for _, output_key in selected_bep_artifact_outputs}
    merged_output_dirs: list[Path] = []
    merged_target_by_output_dir = dict(target_by_output_dir)
    for output_dir in output_dirs:
        if _local_test_output_key(output_dir, testlogs_dir=testlogs_dir) in selected_keys:
            merged_target_by_output_dir.pop(_resolved(output_dir), None)
            continue
        if _output_dir_target_label(output_dir, merged_target_by_output_dir) in blocked_bep_artifact_labels:
            merged_target_by_output_dir.pop(_resolved(output_dir), None)
            continue
        merged_output_dirs.append(output_dir)
    for item in staged:
        merged_output_dirs.append(item.output_dir)
        merged_target_by_output_dir[_resolved(item.output_dir)] = item.label
    return merged_output_dirs, merged_target_by_output_dir


def _output_dir_target_label(output_dir: Path, target_by_output_dir: dict[Path, str]) -> str | None:
    """Return the Bazel target label associated with a test.outputs directory."""
    fallback = target_by_output_dir.get(_resolved(output_dir))
    for metadata_file in _metadata_files(output_dir):
        metadata = _load_metadata(metadata_file)
        if isinstance(metadata, dict):
            return _metadata_target_label(metadata, fallback)
    return fallback


def _bep_carrier_identity(ref: BepArtifactReference, workspace: Path) -> str:
    if ref.remote_only:
        return "remote:" + ref.fetch_value
    try:
        return "local:" + str(_resolve_bep_local_artifact_path(ref.fetch_value, workspace))
    except BepArtifactStageError:
        path = Path(_strip_file_uri(ref.fetch_value))
        return "local:" + str((path if path.is_absolute() else workspace / path).resolve())


def _bep_document_identity(path: Path, lines: list[str], seen_uuids: dict[str, str]) -> str | None:
    """Canonical input scope; duplicate UUID copies must contain identical input."""
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # The normal parser reports this with its source location.
        started = event.get("started") if isinstance(event, dict) else None
        uuid = started.get("uuid") if isinstance(started, dict) else None
        if isinstance(uuid, str) and uuid:
            digest = hashlib.sha256()
            for raw in lines:
                digest.update(raw.encode("utf-8"))
                digest.update(b"\n")
            fingerprint = digest.hexdigest()
            if uuid in seen_uuids:
                if seen_uuids[uuid] != fingerprint:
                    _fail("BEP documents with the same build UUID contain conflicting records")
                return None
            seen_uuids[uuid] = fingerprint
            return "uuid:" + uuid
    return "file:" + str(path.resolve())


def _bep_execution_identity(invocation: str, result_id: dict[str, Any]) -> tuple:
    configuration = result_id.get("configuration", {})
    if not isinstance(configuration, dict):
        _fail("invalid BEP TestResult configuration identity")
    configuration_id = configuration.get("id", "")
    if not isinstance(configuration_id, str):
        _fail("invalid BEP TestResult configuration identity")
    indexes = []
    for name, default in (("run", 1), ("shard", 0), ("attempt", 1)):
        index = result_id.get(name, default)
        if isinstance(index, bool) or not isinstance(index, int) or index < (0 if name == "shard" else 1):
            _fail(f"invalid BEP TestResult {name}: {index!r}")
        indexes.append(index)
    return (invocation, result_id["label"], configuration_id, *indexes)


class _Carrier:
    """The fields of a BEP artifact reference that _bep_carrier_identity reads."""

    def __init__(self, fetch_value: str, remote_only: bool) -> None:
        self.fetch_value = fetch_value
        self.remote_only = remote_only


def _bep_freshness_with_ddtest(
    bep_files: list[Path], *, workspace: Path, ddtest: Path, references: bool,
) -> BepFreshness | None:
    """Evaluate BEP freshness with ddtest, or return None to evaluate it here.

    ddtest parses the events in parallel and computes what the loop of
    _parse_bep_freshness computes. For a missing file, or input that the
    Python reads in its own way, it leaves the files to the Python loop, so
    that its warnings and failures stay the same.
    """
    files: list[Path] = []
    for bep_file in bep_files:
        canonical_file = bep_file.resolve()
        if canonical_file in files:
            continue
        if not bep_file.is_file():
            return None
        files.append(canonical_file)
    request = json.dumps({"schema_version": 1, "files": [str(path) for path in files], "references": references})
    try:
        completed = subprocess.run(
            [str(ddtest), "instrument", "bazel", "freshness"],
            input=request, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        if completed.returncode != 0:
            raise ValueError(completed.stderr.strip() or f"exit status {completed.returncode}")
        report = json.loads(completed.stdout)
        if report.get("schema_version") != 1:
            raise ValueError("unexpected freshness report")
        if report["status"] != "ok":
            return None
        if len(report["documents"]) != len(files):
            raise ValueError("unexpected freshness report")
        invocations = [
            None if document["skip"] else ("uuid:" + document["uuid"] if document["uuid"] else "file:" + str(path))
            for path, document in zip(files, report["documents"])
        ]
        executions = [
            BepTestExecution(
                (invocations[document], label, configuration, run, shard, attempt),
                cached=cached,
                status=status,
                output_keys=frozenset(keys),
                carriers=tuple(sorted((key, _bep_carrier_identity(_Carrier(fetch, remote), workspace))
                                      for key, fetch, remote in carriers)),
            )
            for document, label, configuration, run, shard, attempt, cached, status, keys, carriers in report["executions"]
        ]
        labels = report["labels"]
        artifact_references = []
        for label_index, kind, first, second, third, fourth, output_key, flags in report["references"]:
            if kind == 0:
                candidates = [value for value in (first, second, third, fourth) if value]
                fetch_value = first or third or fourth or (candidates[0] if candidates else "")
                uri, name, path = first, second, third
            else:
                candidates = [first] if kind == 1 else []
                fetch_value = first
                uri = name = path = ""
            artifact_references.append(BepArtifactReference(
                label=labels[label_index], uri=uri, name=name, path=path, candidates=candidates,
                fetch_value=fetch_value, output_key=output_key, cached=bool(flags & 1), remote_only=bool(flags & 2),
                is_test_outputs_hint=bool(flags & 4), fetch_is_stageable_carrier=bool(flags & 8),
            ))
        freshness = BepFreshness(
            eligible_outputs={tuple(pair) for pair in report["eligible_outputs"]},
            cached_outputs={tuple(pair) for pair in report["cached_outputs"]},
            remote_only_outputs=[BepRemoteOnlyOutput(label, key, artifact, "remote_only")
                                 for label, key, artifact in report["remote_only_outputs"]],
            missing_output_mappings=set(report["missing_output_mappings"]),
            artifact_references=artifact_references,
            skipped_targets=set(report["skipped_targets"]),
            executions=executions,
            ambiguous_outputs=set(report["ambiguous_outputs"]),
            ambiguous_labels=set(report["ambiguous_labels"]),
            completeness_errors=[tuple(error) for error in report["completeness_errors"]],
            artifact_reference_count=None if references else int(report["reference_count"]),
            artifact_reference_labels=None if references else set(report["reference_labels"]),
        )
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        _warn(f"ddtest could not evaluate the BEP ({exc}); evaluating it without ddtest")
        return None
    return freshness


def _parse_bep_freshness(
    bep_files: list[Path],
    *,
    unavailable_is_error: bool = True,
    workspace: Path | None = None,
    ddtest: Path | None = None,
    references: bool = True,
) -> BepFreshness | None:
    """Parse BEP JSON files and return concrete fresh/cached output mappings.

    With ddtest, the files are parsed in parallel; references=False then
    counts the artifact references without listing them, for callers that
    do not stage artifacts.
    """
    if ddtest is not None:
        freshness = _bep_freshness_with_ddtest(bep_files, workspace=workspace or Path.cwd(), ddtest=ddtest,
                                               references=references)
        if freshness is not None:
            return freshness
    eligible_outputs: set[tuple[str, str]] = set()
    cached_outputs: set[tuple[str, str]] = set()
    remote_only_outputs: list[BepRemoteOnlyOutput] = []
    missing_output_mappings: set[str] = set()
    artifact_references: list[BepArtifactReference] = []
    skipped_targets: set[str] = set()
    test_result_labels: set[str] = set()
    executions: list[BepTestExecution] = []
    completeness_errors: list[tuple[str, str]] = []
    seen_files: set[Path] = set()
    seen_uuids: dict[str, str] = {}
    ambiguous_output_mappings: set[str] = set()
    workspace = workspace or Path.cwd()

    for bep_file in bep_files:
        canonical_file = bep_file.resolve()
        if canonical_file in seen_files:
            continue
        seen_files.add(canonical_file)
        if not bep_file.is_file():
            if not unavailable_is_error:
                _warn(
                    f"BEP JSON file not found: {bep_file}; skipping BEP freshness "
                    "validation and preserving historical local output validation"
                )
                return None
            _fail(f"BEP JSON file not found: {bep_file}")
        try:
            lines = []
            for line_number, raw_line in enumerate(bep_file.read_bytes().splitlines(), start=1):
                try:
                    lines.append(raw_line.decode("utf-8-sig" if line_number == 1 else "utf-8"))
                except UnicodeDecodeError:
                    if not unavailable_is_error:
                        _warn(f"invalid BEP UTF-8 in {bep_file}:{line_number}; preserving historical local output validation")
                        return None
                    completeness_errors.append(("", f"invalid BEP UTF-8 in {bep_file}:{line_number}"))
                    # Preserve invalid-byte identity in the UUID fingerprint,
                    # without interpreting replacement characters as JSON data.
                    lines.append("\0" + hashlib.sha256(raw_line).hexdigest())
        except OSError as exc:
            if not unavailable_is_error:
                _warn(
                    f"failed to read BEP JSON file {bep_file}: {exc}; skipping BEP "
                    "freshness validation and preserving historical local output validation"
                )
                return None
            _fail(f"failed to read BEP JSON file {bep_file}: {exc}")

        invocation = _bep_document_identity(bep_file, lines, seen_uuids)
        if invocation is None:
            continue

        topology_events = []
        for line_number, raw_line in enumerate(lines, start=1):
            if not raw_line.strip():
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                if not unavailable_is_error:
                    _warn(
                        f"invalid BEP JSON in {bep_file}:{line_number}: {exc}; skipping "
                        "BEP freshness validation and preserving historical local output validation"
                    )
                    return None
                completeness_errors.append(("", f"invalid BEP JSON in {bep_file}:{line_number}: {exc}"))
                continue
            if not isinstance(event, dict):
                completeness_errors.append(("", "invalid BEP event: expected an object"))
                continue
            topology_events.append({key: value for key, value in event.items()
                if key in {"id", "children", "started", "finished", "lastMessage", "last_message", "testSummary", "test_summary", "testResult", "test_result"}})
            for result_key in ("testResult", "test_result"):
                if isinstance(topology_events[-1].get(result_key), dict):
                    original_result = topology_events[-1][result_key]
                    info = _coalesced_field(original_result, "executionInfo", "execution_info", {})
                    topology_events[-1][result_key] = {
                        "cachedLocally": _coalesced_field(original_result, "cachedLocally", "cached_locally", False),
                        "executionInfo": {"cachedRemotely": _coalesced_field(info, "cachedRemotely", "cached_remotely", False)},
                    }
            event_id = event.get("id") or {}
            if not isinstance(event_id, dict):
                completeness_errors.append(("", "invalid BEP event identity"))
                continue
            target_completed_id = _coalesced_field(
                event_id, "targetCompleted", "target_completed", {}
            )
            aborted = event.get("aborted", {}) if isinstance(event, dict) else {}
            if isinstance(target_completed_id, dict) and isinstance(aborted, dict):
                skipped_label = target_completed_id.get("label")
                if (
                    isinstance(skipped_label, str)
                    and skipped_label
                    and aborted.get("reason") == "SKIPPED"
                ):
                    skipped_targets.add(skipped_label)
                    continue
            test_result_id = _coalesced_field(event_id, "testResult", "test_result", {})
            if not isinstance(test_result_id, dict):
                continue
            label = test_result_id.get("label")
            if not isinstance(label, str) or not label:
                continue
            # A TestResult proves execution even when a cache hit omits test.outputs.
            test_result_labels.add(label)

            result = _coalesced_field(event, "testResult", "test_result", {})
            if not isinstance(result, dict):
                continue
            status = result.get("status", "NO_STATUS")
            if isinstance(status, int) and not isinstance(status, bool) and 0 <= status <= 8:
                status = ("NO_STATUS", "PASSED", "FLAKY", "TIMEOUT", "FAILED", "INCOMPLETE", "REMOTE_FAILURE", "FAILED_TO_BUILD", "TOOL_HALTED_BEFORE_TESTING")[status]
            if not isinstance(status, str):
                _fail("invalid BEP TestResult status: expected an enum string or number")
            cached_locally = bool(_coalesced_field(result, "cachedLocally", "cached_locally", False))
            execution_info = _coalesced_field(result, "executionInfo", "execution_info", {})
            cached_remotely = bool(
                _coalesced_field(execution_info, "cachedRemotely", "cached_remotely", False)
            )
            outputs = _coalesced_field(result, "testActionOutput", "test_action_output", [])
            reference_start = len(artifact_references)
            mapped_any = False
            remote_any = False
            event_fresh_pairs: set[tuple[str, str]] = set()
            event_cached_pairs: set[tuple[str, str]] = set()
            remote_only_candidates: list[tuple[list[str], bool, str]] = []
            for output in outputs if isinstance(outputs, list) else []:
                output_candidates = _bep_file_reference_candidates(output)
                canonical_candidates = _bep_canonical_output_key_candidates(output, output_candidates)
                output_keys = [
                    key
                    for key in (_bep_test_output_key(candidate, artifact_name=output.get("name", "") if isinstance(output, dict) and isinstance(output.get("name"), str) else "") for candidate in canonical_candidates)
                    if key
                ]
                if len(set(output_keys)) > 1:
                    ambiguous_output_mappings.update(output_keys)
                output_key = output_keys[0] if output_keys else ""
                output_mapped_any = False
                output_has_test_outputs_hint = False
                output_has_stageable_carrier_hint = _bep_stageable_artifact_carrier_hint(
                    output, output_candidates
                )
                output_remote_candidates: list[str] = []
                if output_key:
                    mapped_any = True
                    output_mapped_any = True
                    pair = (label, output_key)
                    if cached_locally or cached_remotely:
                        event_cached_pairs.add(pair)
                    else:
                        event_fresh_pairs.add(pair)
                for candidate in output_candidates:
                    if _bep_test_outputs_artifact_hint(candidate):
                        output_has_test_outputs_hint = True
                    if not (cached_locally or cached_remotely) and _is_remote_only_bep_reference(candidate):
                        output_remote_candidates.append(candidate)
                fetch_value = _bep_artifact_fetch_value(output, output_candidates)
                fetch_is_remote_only = _is_remote_only_bep_reference(fetch_value)
                artifact_references.append(
                    BepArtifactReference(
                        label=label,
                        uri=output.get("uri", "") if isinstance(output, dict) and isinstance(output.get("uri"), str) else "",
                        name=output.get("name", "") if isinstance(output, dict) and isinstance(output.get("name"), str) else "",
                        path=output.get("path", "") if isinstance(output, dict) and isinstance(output.get("path"), str) else "",
                        candidates=output_candidates,
                        fetch_value=fetch_value,
                        output_key=output_key,
                        cached=bool(cached_locally or cached_remotely),
                        remote_only=fetch_is_remote_only,
                        is_test_outputs_hint=output_has_test_outputs_hint,
                        fetch_is_stageable_carrier=(
                            output_has_stageable_carrier_hint
                            and (not fetch_is_remote_only or bool(output_key))
                        ),
                    )
                )
                if output_remote_candidates and not (cached_locally or cached_remotely):
                    remote_only_candidates.append((
                        output_remote_candidates,
                        output_has_test_outputs_hint,
                        output_key,
                    ))

            for candidates, has_test_outputs_hint, output_key in remote_only_candidates:
                if not has_test_outputs_hint and mapped_any:
                    continue
                for candidate in candidates:
                    remote_any = True
                    remote_only_outputs.append(
                        BepRemoteOnlyOutput(
                            label=label,
                            output_key=output_key,
                            artifact=candidate,
                            reason="remote_only",
                        )
                    )

            executions.append(BepTestExecution(
                _bep_execution_identity(invocation, test_result_id),
                cached=cached_locally or cached_remotely,
                status=status,
                output_keys=frozenset(key for _, key in event_fresh_pairs.union(event_cached_pairs)),
                carriers=tuple(sorted((ref.output_key, _bep_carrier_identity(ref, workspace)) for ref in artifact_references[reference_start:] if ref.output_key and ref.fetch_is_stageable_carrier)),
            ))
            cached_outputs.update(event_cached_pairs)
            if not remote_any:
                eligible_outputs.update(event_fresh_pairs)

            if not mapped_any and not remote_any and not (cached_locally or cached_remotely):
                missing_output_mappings.add(label)

        completeness_errors.extend(bep_topology_errors(topology_events, invocation, _bep_execution_identity))

    conflicting_labels = skipped_targets.intersection(test_result_labels)

    return BepFreshness(
        eligible_outputs=eligible_outputs,
        cached_outputs=cached_outputs,
        remote_only_outputs=remote_only_outputs,
        missing_output_mappings=missing_output_mappings,
        artifact_references=artifact_references,
        skipped_targets=skipped_targets,
        executions=executions,
        completeness_errors=completeness_errors,
        ambiguous_outputs=ambiguous_output_mappings,
        ambiguous_labels=conflicting_labels,
    )


def _local_test_output_key(output_dir: Path, *, testlogs_dir: Path | None = None) -> str:
    """Return a stable bazel-testlogs-relative key for a local test.outputs directory."""
    if _run_cache is None:
        return _compute_local_test_output_key(output_dir, testlogs_dir)
    cache_key = (output_dir, testlogs_dir)
    key = _run_cache.output_keys.get(cache_key)
    if key is None:
        key = _run_cache.output_keys[cache_key] = _compute_local_test_output_key(output_dir, testlogs_dir)
    return key


def _compute_local_test_output_key(output_dir: Path, testlogs_dir: Path | None) -> str:
    if testlogs_dir is not None:
        resolved, root = _resolved(output_dir), _resolved(testlogs_dir)
        # Most outputs extend the root's string; relative_to decides otherwise.
        text, prefix = str(resolved), str(root) + os.sep
        if text.startswith(prefix) and len(text) > len(prefix):
            return _bep_test_output_key(text[len(prefix):], root_relative=True)
        try:
            relative = resolved.relative_to(root)
        except ValueError:
            pass
        else:
            return _bep_test_output_key(str(relative), root_relative=True)
    return _bep_test_output_key(str(output_dir))


class _BepOutputIndex:
    """Index fresh keys once, retaining all labels for ambiguous suffixes."""

    def __init__(self, pairs: Iterable[tuple[str, str]]) -> None:
        self._labels_by_key: dict[str, set[str]] = {}
        for label, key in pairs:
            self._labels_by_key.setdefault(key, set()).add(label)

    def labels_for(self, output_dir: Path, explicit_key: str | None) -> set[str]:
        if explicit_key:
            return self._labels_by_key.get(explicit_key, set())
        path = canonical_output_directory_key(str(output_dir)).rstrip("/")
        labels = set(self._labels_by_key.get(path, ()))
        for offset, character in enumerate(path):
            if character == "/":
                labels.update(self._labels_by_key.get(path[offset + 1:], ()))
        return labels


def _validate_expected_target_bep_freshness(
    output_dirs: list[Path],
    expected_targets: set[str],
    freshness: BepFreshness,
    *,
    required: bool,
    output_key_by_output_dir: dict[Path, str] | None = None,
    label_by_output_dir: dict[Path, str] | None = None,
    require_bazel_metadata: bool = True,
) -> list[Path]:
    """Return fresh expected-target outputs while accepting BEP-proven cache hits."""
    if not required:
        return output_dirs
    output_key_by_output_dir = output_key_by_output_dir or {}
    label_by_output_dir = {} if label_by_output_dir is None else label_by_output_dir
    for remote in freshness.remote_only_outputs:
        if not expected_targets or remote.label in expected_targets:
            _fail(
                "BEP references remote-only test outputs for "
                f"{remote.label}: {_display_artifact_reference(remote.artifact)}. Rerun bazel test with "
                f"--build_event_json_file and {REMOTE_TEST_OUTPUT_DOWNLOAD_HINT}"
            )

    freshness.identified_labels.update(expected_targets)
    bep_fresh_labels = set(_target_labels_from_pairs(freshness.eligible_outputs))
    bep_cached_labels = set(_target_labels_from_pairs(freshness.cached_outputs))
    cached_only_labels = exclusively_cached_labels(freshness.executions) if freshness.executions else bep_cached_labels.difference(bep_fresh_labels)
    output_index = _BepOutputIndex(freshness.eligible_outputs)
    candidates = []
    for output_dir in output_dirs:
        explicit_output_key = output_key_by_output_dir.get(_resolved(output_dir))
        candidate_labels = output_index.labels_for(output_dir, explicit_output_key)
        if candidate_labels:
            candidates.append((output_dir, candidate_labels))
    _inspect_outputs([output_dir for output_dir, _labels in candidates])
    fresh_output_dirs = []
    fresh_labels = set()
    for output_dir, candidate_labels in candidates:
        metadata_files = _metadata_files(output_dir)
        if not _payload_files(output_dir) and not _msgpack_payload_files(output_dir):
            # A test process that dies writes no payloads: its target is
            # still fresh, and the shard check decides whether that is allowed.
            # Its sidecar still goes through the metadata checks.
            label = _payloadless_output_label(output_dir, metadata_files, candidate_labels, label_by_output_dir,
                                              require_bazel_metadata)
            if label:
                fresh_labels.add(label)
                fresh_output_dirs.append(output_dir)
            continue
        label = ""
        if not metadata_files and require_bazel_metadata:
            _fail(
                f"BEP required freshness cannot authorize {output_dir} because "
                "bazel_target_metadata.json is missing."
            )
        metadata = _load_metadata(metadata_files[0]) if metadata_files else {}
        if isinstance(metadata, dict):
            label = _metadata_target_label(metadata, None) or ""
        label = label_by_output_dir.get(_resolved(output_dir), label)
        if not label and not require_bazel_metadata and len(candidate_labels) == 1:
            label = next(iter(candidate_labels))
            label_by_output_dir[_resolved(output_dir)] = label
        if not label:
            _fail(
                f"BEP required freshness cannot authorize {output_dir} because "
                "bazel_target_metadata.json does not contain bazel.target."
            )
        matched = label in candidate_labels
        if matched:
            fresh_output_dirs.append(output_dir)
            fresh_labels.add(label)

    missing_labels = expected_targets.difference(
        fresh_labels.union(cached_only_labels).union(freshness.skipped_targets)
    )
    if missing_labels:
        missing_label = sorted(missing_labels)[0]
        if missing_label in freshness.missing_output_mappings:
            reason = "the fresh TestResult did not contain a mappable test.outputs reference"
        elif missing_label in bep_cached_labels:
            reason = "BEP also reported a fresh result, but no fresh test.outputs could be authorized"
        else:
            reason = "no fresh BEP TestResult matched this target's local test.outputs"
        _fail(
            f"expected target output is neither fresh nor exclusively cached in BEP: {missing_label} ({reason}). "
            f"Rerun bazel test with --build_event_json_file and {REMOTE_TEST_OUTPUT_DOWNLOAD_HINT} "
            "then rerun the doctor with --bep-json and --freshness-source=bep "
            "--freshness-mode=required."
        )

    return fresh_output_dirs


def _payloadless_output_label(
    output_dir: Path,
    metadata_files: list[Path],
    candidate_labels: set[str],
    label_by_output_dir: dict[Path, str],
    require_bazel_metadata: bool,
) -> str | None:
    """The fresh label that an output without payloads belongs to, or None.

    Its sidecar names the target, or an expected target's own directory names
    it explicitly. Without a sidecar, only optional metadata lets the explicit
    label or a unique fresh match name it, as for an output with payloads;
    with required metadata such an output is a test process that died before
    its wrapper wrote anything, which the shard check reports.
    """
    explicit = label_by_output_dir.get(_resolved(output_dir))
    for metadata_file in metadata_files:
        metadata = _load_metadata(metadata_file)
        label = _metadata_target_label(metadata, None) if isinstance(metadata, dict) else None
        if explicit is not None:
            label = explicit
        if label and label in candidate_labels:
            return label
    if metadata_files or require_bazel_metadata:
        return None
    label = explicit
    if not label and len(candidate_labels) == 1:
        label = next(iter(candidate_labels))
        label_by_output_dir[_resolved(output_dir)] = label
    return label if label and label in candidate_labels else None


def _validate_discovered_bep_freshness(
    output_dirs: list[Path],
    freshness: BepFreshness,
    *,
    required: bool,
    output_key_by_output_dir: dict[Path, str] | None = None,
    label_by_output_dir: dict[Path, str] | None = None,
    require_bazel_metadata: bool = True,
) -> list[Path]:
    """Return discovered output dirs proven fresh by matching BEP TestResult outputs."""
    if not required:
        return output_dirs
    output_key_by_output_dir = output_key_by_output_dir or {}
    label_by_output_dir = {} if label_by_output_dir is None else label_by_output_dir

    local_labels: set[str] = set()
    for output_dir in output_dirs:
        explicit_label = label_by_output_dir.get(_resolved(output_dir))
        if explicit_label:
            local_labels.add(explicit_label)
            continue
        for metadata_file in _metadata_files(output_dir):
            metadata = _load_metadata(metadata_file)
            if isinstance(metadata, dict):
                label = _metadata_target_label(metadata, None)
                if label:
                    local_labels.add(label)

    output_index = _BepOutputIndex(freshness.eligible_outputs)
    fresh_output_dirs = []
    for output_dir in output_dirs:
        explicit_output_key = output_key_by_output_dir.get(_resolved(output_dir))
        candidate_labels = output_index.labels_for(output_dir, explicit_output_key)
        if not candidate_labels:
            continue
        metadata_files = _metadata_files(output_dir)
        if not _payload_files(output_dir) and not _msgpack_payload_files(output_dir):
            # As for expected targets, a payload-less output is fresh and its
            # sidecar still goes through the metadata checks.
            label = _payloadless_output_label(output_dir, metadata_files, candidate_labels, label_by_output_dir,
                                              require_bazel_metadata)
            if label:
                if metadata_files:
                    freshness.identified_labels.add(label)
                fresh_output_dirs.append(output_dir)
            continue
        if not metadata_files and require_bazel_metadata:
            _fail(
                f"BEP required freshness cannot authorize {output_dir} because "
                "bazel_target_metadata.json is missing."
            )
        metadata = _load_metadata(metadata_files[0]) if metadata_files else {}
        label = _metadata_target_label(metadata, None) if isinstance(metadata, dict) else None
        label = label_by_output_dir.get(_resolved(output_dir), label)
        if not label and not require_bazel_metadata and len(candidate_labels) == 1:
            label = next(iter(candidate_labels))
            label_by_output_dir[_resolved(output_dir)] = label
        if not label:
            _fail(
                f"BEP required freshness cannot authorize {output_dir} because "
                "bazel_target_metadata.json does not contain bazel.target."
            )
        if label in candidate_labels:
            if metadata_files:
                freshness.identified_labels.add(label)
            fresh_output_dirs.append(output_dir)

    for remote in freshness.remote_only_outputs:
        if remote.label in freshness.identified_labels:
            _fail(
                "BEP references remote-only test outputs for "
                f"{remote.label}: {_display_artifact_reference(remote.artifact)}. Rerun bazel test with "
                f"--build_event_json_file and {REMOTE_TEST_OUTPUT_DOWNLOAD_HINT}"
            )

    missing_local_labels = sorted(freshness.identified_labels.intersection(freshness.missing_output_mappings))
    if missing_local_labels:
        _fail(
            "BEP required freshness cannot authorize discovered Test Optimization output "
            f"for {missing_local_labels[0]} because the fresh TestResult did not contain "
            "a mappable test.outputs reference. Rerun bazel test with "
            f"--build_event_json_file and {REMOTE_TEST_OUTPUT_DOWNLOAD_HINT}"
        )

    if not fresh_output_dirs:
        cached_local_labels = {
            label
            for label, _ in freshness.cached_outputs
            if label in local_labels
        }
        if cached_local_labels:
            reason = f"BEP reported only cached results for {sorted(cached_local_labels)[0]}"
        else:
            reason = "no fresh BEP TestResult matched local test.outputs"
        _fail(
            "BEP required freshness did not authorize any discovered Test Optimization "
            f"output directories ({reason}). Rerun bazel test with --build_event_json_file "
            f"and {REMOTE_TEST_OUTPUT_DOWNLOAD_HINT} then rerun the doctor with --bep-json "
            "and --freshness-source=bep --freshness-mode=required."
        )

    return fresh_output_dirs


def _discover_output_dirs(testlogs_dir: Path) -> list[Path]:
    return list(find_test_output_directories(testlogs_dir))


def _discover_candidate_output_dirs(testlogs_dir: Path) -> list[Path]:
    """Return output dirs that appear to belong to Test Optimization targets.

    Global discovery intentionally ignores plain Bazel tests that never produced
    Datadog payloads or Bazel target metadata. Consumers can use
    expected_targets when they need strict validation for a known set of tests.
    """
    return [
        output_dir
        for output_dir in _discover_output_dirs(testlogs_dir)
        if _payload_files(output_dir) or _msgpack_payload_files(output_dir) or _metadata_files(output_dir)
    ]


class _OutputFiles:
    """The payload and Bazel metadata files of one test.outputs directory."""

    def __init__(self, json_payloads: list[Path], msgpack_payloads: list[Path], metadata: list[Path]) -> None:
        self.json_payloads = tuple(json_payloads)
        self.msgpack_payloads = tuple(msgpack_payloads)
        self.metadata = tuple(metadata)


class _RunCache:
    """Filesystem answers that stay fixed while one doctor run validates outputs.

    The doctor reads test outputs and never changes them, and staging writes
    new directories, so each output is listed, each path resolved and each
    sidecar parsed once. Cleanup still resolves paths when it runs.
    """

    def __init__(self) -> None:
        self.output_files: dict[Path, _OutputFiles] = {}
        self.resolved: dict[Path, Path] = {}
        self.output_keys: dict[tuple[Path, Path | None], str] = {}
        # Parsed sidecars; callers only read them.
        self.metadata: dict[Path, Any] = {}
        # Test-event counts and empty-session markers of decoded payloads.
        self.payload_facts: dict[Path, tuple[int, bool]] = {}
        # ddtest, until an inspection fails; see _inspect_outputs.
        self.inspector: Path | None = None
        # Outputs that ddtest inspected, which a Python listing may precede.
        self.inspected: set[Path] = set()


_run_cache: _RunCache | None = None


@contextmanager
def _cached_filesystem() -> Iterator[None]:
    """Reuse output listings, resolved paths and sidecars for one run."""
    global _run_cache
    previous, _run_cache = _run_cache, _RunCache()
    try:
        yield
    finally:
        _run_cache = previous


def _resolved(path: Path) -> Path:
    """Return path.resolve(), once per path during a run."""
    if _run_cache is None:
        return path.resolve()
    resolved = _run_cache.resolved.get(path)
    if resolved is None:
        resolved = _run_cache.resolved[path] = path.resolve()
    return resolved


def _matching_files(root: Path, patterns: tuple[str, ...]) -> list[Path]:
    """Files below root whose names match a pattern, as Path.rglob finds them.

    Like rglob, it descends into real directories only, keeps symlinks to
    files, and matches names case-insensitively only on Windows.
    """
    matches: list[Path] = []
    pending = [str(root)]
    while pending:
        try:
            with os.scandir(pending.pop()) as scan:
                entries = list(scan)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif any(fnmatch.fnmatch(entry.name, pattern) for pattern in patterns) and entry.is_file():
                    matches.append(Path(entry.path))
            except OSError:
                continue
    return matches


def _output_files(output_dir: Path) -> _OutputFiles:
    """List an output's payloads and metadata, reusing the listing during a run."""
    if _run_cache is not None and output_dir in _run_cache.output_files:
        return _run_cache.output_files[output_dir]
    payload_root = output_dir / "payloads"
    payloads = _matching_files(payload_root, ("*.json", "*.msgpack", "*.msgpack.gz")) if payload_root.exists() else []
    files = _OutputFiles(
        json_payloads=sorted(path for path in payloads if fnmatch.fnmatch(path.name, "*.json")),
        msgpack_payloads=sorted(path for path in payloads if not fnmatch.fnmatch(path.name, "*.json")),
        metadata=sorted(_matching_files(output_dir, ("bazel_target_metadata.json",))),
    )
    if _run_cache is not None:
        _run_cache.output_files[output_dir] = files
    return files


def _inspect_outputs(output_dirs: list[Path]) -> None:
    """List and decode outputs that this run has not seen, with ddtest.

    ddtest lists each output as _output_files does and decodes its payloads
    and sidecars in parallel; files that it cannot decode are left for the
    doctor to read, so that its errors stay the same. If ddtest fails, the
    doctor warns once and reads the outputs itself.
    """
    if _run_cache is None or _run_cache.inspector is None:
        return
    pending = list(dict.fromkeys(path for path in output_dirs if path not in _run_cache.inspected))
    if not pending:
        return
    request = json.dumps({"schema_version": 1, "outputs": [str(path) for path in pending]})
    try:
        completed = subprocess.run(
            [str(_run_cache.inspector), "instrument", "bazel", "inspect"],
            input=request, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        if completed.returncode != 0:
            raise ValueError(completed.stderr.strip() or f"exit status {completed.returncode}")
        report = json.loads(completed.stdout)
        entries = report["outputs"]
        if report.get("schema_version") != 1 or len(entries) != len(pending):
            raise ValueError("unexpected inspection report")
        inspected = [_inspected_output(output_dir, entry) for output_dir, entry in zip(pending, entries)]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _warn(f"ddtest could not inspect the outputs ({exc}); validating them without it")
        _run_cache.inspector = None
        return
    for output_dir, (files, facts, documents) in zip(pending, inspected):
        _run_cache.output_files[output_dir] = files
        _run_cache.payload_facts.update(facts)
        _run_cache.metadata.update(documents)
        _run_cache.inspected.add(output_dir)


def _inspected_output(
    output_dir: Path, entry: dict[str, Any],
) -> tuple[_OutputFiles, dict[Path, tuple[int, bool]], dict[Path, Any]]:
    """Read one output of a ddtest inspection report."""
    if entry["path"] != str(output_dir):
        raise ValueError(f"inspection report lists {entry['path']} for {output_dir}")
    facts: dict[Path, tuple[int, bool]] = {}
    documents: dict[Path, Any] = {}
    payloads = []
    for payload in entry["json_payloads"]:
        path = output_dir / payload["path"]
        payloads.append(path)
        if payload["decoded"]:
            facts[path] = (int(payload["test_events"]), bool(payload["empty_session"]))
    metadata = []
    for sidecar in entry["metadata"]:
        path = output_dir / sidecar["path"]
        metadata.append(path)
        if "document" in sidecar:
            documents[path] = sidecar["document"]
    files = _OutputFiles(
        json_payloads=sorted(payloads),
        msgpack_payloads=sorted(output_dir / name for name in entry["msgpack_payloads"]),
        metadata=sorted(metadata),
    )
    return files, facts, documents


def _payload_test_facts(path: Path) -> tuple[int, bool]:
    """The test-event count and empty-session marker of a JSON payload.

    Reading the payload as _load_json does also validates it; a payload that
    ddtest decoded is valid JSON, and its facts come from the inspection.
    """
    if _run_cache is not None and path in _run_cache.payload_facts:
        return _run_cache.payload_facts[path]
    doc = _load_json(path)
    if not isinstance(doc, dict):
        return 0, False
    return test_result_event_count(doc), completed_empty_test_session(doc)


def _load_metadata(path: Path) -> Any:
    """Load a bazel_target_metadata.json file as _load_json does, once per run."""
    if _run_cache is None:
        return _load_json(path)
    if path not in _run_cache.metadata:
        _run_cache.metadata[path] = _load_json(path)
    return _run_cache.metadata[path]


def _report_metadata(path: Path) -> Any:
    """Load a sidecar for the diagnostic report, as _read_json_for_report does."""
    if _run_cache is not None and path in _run_cache.metadata:
        return _run_cache.metadata[path]
    doc = _read_json_for_report(path)
    # Only a successful read is shared, so validation still reports a broken file.
    if _run_cache is not None and doc is not None:
        _run_cache.metadata[path] = doc
    return doc


def _payload_files(output_dir: Path) -> list[Path]:
    return list(_output_files(output_dir).json_payloads)


def _msgpack_payload_files(output_dir: Path) -> list[Path]:
    """Return raw msgpack payload files emitted under a Bazel test output tree."""
    return list(_output_files(output_dir).msgpack_payloads)


def _metadata_files(output_dir: Path) -> list[Path]:
    return list(_output_files(output_dir).metadata)


def _load_contexts(context_manifest: Path) -> list[tuple[str, Path]]:
    contexts: list[tuple[str, Path]] = []
    if not context_manifest.exists():
        return contexts
    for raw_line in context_manifest.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("\t")
        if len(parts) != 3:
            _fail(f"invalid context manifest line in {context_manifest}: {raw_line!r}")
        repo_key, short_path, direct_path = parts
        contexts.append((repo_key, _resolve_runfile_path([direct_path, short_path])))
    return contexts


def _resolve_configured_context_manifest(config: dict[str, Any], config_path: Path) -> Path:
    """Resolve the context manifest path recorded in a generated doctor config.

    On Windows, `bazel run` may execute the generated launcher without runfiles
    environment variables. The generated config and context manifest are sibling
    files in Bazel's output tree, so the sibling fallback keeps the doctor
    usable even when Bazel does not provide RUNFILES_MANIFEST_FILE.
    """
    raw_paths = [
        config["context_manifest_path"],
        config.get("context_manifest_short_path", ""),
    ]
    resolved = _resolve_runfile_path(raw_paths)
    if resolved.is_file():
        return resolved

    for raw in raw_paths:
        if not raw:
            continue
        sibling = config_path.parent / Path(raw).name
        if sibling.is_file():
            return sibling.resolve()

    return resolved


def _validate_git_metadata(context_manifest: Path) -> None:
    _validate_git_metadata_contexts(_load_contexts(context_manifest))


def _validate_git_metadata_contexts(contexts: list[tuple[str, Path]]) -> None:
    if not contexts:
        _fail("require_git_metadata=True but no context.json was provided in data")
    for repo_key, context_path in contexts:
        ctx = _load_json(context_path)
        missing = []
        if not ctx.get("git.repository_url"):
            missing.append("git.repository_url")
        if not ctx.get("git.commit.sha"):
            missing.append("git.commit.sha")
        if not (ctx.get("git.branch") or ctx.get("git.tag")):
            missing.append("git.branch or git.tag")
        if missing:
            _fail(f"context {repo_key} is missing required git metadata: {', '.join(missing)}")


def _validate_bazelrc(workspace: Path) -> None:
    candidates = []
    candidates.extend(workspace.glob(".bazelrc*"))
    tools_bazelrc = workspace / "tools" / "bazelrc"
    if tools_bazelrc.exists():
        candidates.extend(tools_bazelrc.glob("*.bazelrc"))
    for path in sorted(set(candidates)):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_number, line in enumerate(text.splitlines(), start=1):
            active_line = line.split("#", 1)[0]
            match = FORBIDDEN_TEST_ENV_RE.search(active_line)
            if match:
                _fail(
                    f"{path}:{line_number} sets {match.group(1)} with --test_env; "
                    "use --repo_env for sync metadata and pass upload credentials only to the uploader runtime"
                )


def _validate_outputs(
    output_dirs: list[Path],
    require_json_payloads: bool,
    require_bazel_metadata: bool,
    forbid_full_bundle_no_match: bool,
    forbid_msgpack_payloads: bool,
    allowed_payload_selections: set[str] | None = None,
    expected_payload_selection_by_target: dict[str, str] | None = None,
    target_by_output_dir: dict[Path, str] | None = None,
    test_result_outputs: dict[Path, str] | None = None,
    empty_session_outputs: dict[Path, str] | None = None,
) -> dict[str, int]:
    """Validate local test.outputs payloads and return payload-selection counts."""
    allowed_selections = _effective_allowed_payload_selections(
        allowed_payload_selections,
        forbid_full_bundle_no_match,
    )
    expected_selections = expected_payload_selection_by_target or {}
    target_lookup = target_by_output_dir or {}
    _validate_expected_payload_selection_values(expected_selections)

    payload_count = 0
    metadata_count = 0
    selection_summary: dict[str, int] = {}
    # A test process that dies or never runs a test writes no payloads; that is the test's outcome.
    missing_test_payloads: list[Path] = []
    for output_dir in output_dirs:
        has_test_events = False
        has_empty_session = False
        output_label = target_lookup.get(_resolved(output_dir))
        payloads = _payload_files(output_dir)
        msgpack_payloads = _msgpack_payload_files(output_dir)
        metadata = _metadata_files(output_dir)
        payload_count += len(payloads)
        metadata_count += len(metadata)

        if forbid_msgpack_payloads and msgpack_payloads:
            formatted = ", ".join(str(path) for path in msgpack_payloads)
            _fail(
                f"raw msgpack payloads are not supported in Bazel file mode under {output_dir}: "
                f"{formatted}. Tests must write JSON payloads to TEST_UNDECLARED_OUTPUTS_DIR; "
                "check that Go tests are built by the ddtest instrument SDK."
            )
        if require_json_payloads and not any(output_dir / "payloads" / "tests" in path.parents for path in payloads):
            missing_test_payloads.append(output_dir)
        for payload in payloads:
            test_events, empty_session = _payload_test_facts(payload)
            if output_dir / "payloads" / "tests" in payload.parents:
                has_test_events = has_test_events or test_events > 0
                has_empty_session = has_empty_session or empty_session

        if require_bazel_metadata and not metadata:
            _fail(f"missing bazel_target_metadata.json under {output_dir}")
        for metadata_file in metadata:
            doc = _load_metadata(metadata_file)
            selection = doc.get("bazel.go.payload_selection")
            if selection == "full_bundle_importpath_miss":
                ip, root = doc.get("bazel.go.importpath"), doc.get("bazel.go.runtime_module_path")
                if not (isinstance(ip, str) and isinstance(root, str) and root and (ip == root or ip.startswith(root + "/"))):
                    _fail(f"{metadata_file} reports full_bundle_importpath_miss without a canonical Go module boundary")
            if selection is not None and selection not in VALID_GO_PAYLOAD_SELECTIONS:
                _fail(
                    f"{metadata_file} has unsupported bazel.go.payload_selection={selection!r}; "
                    f"expected one of: {VALID_GO_PAYLOAD_SELECTIONS_TEXT}"
                )
            if selection is not None and selection not in allowed_selections:
                _fail(
                    f"{metadata_file} has bazel.go.payload_selection={selection!r}; "
                    f"allowed values for this doctor target are: {', '.join(sorted(allowed_selections))}"
                )
            if selection is not None:
                selection_summary[selection] = selection_summary.get(selection, 0) + 1

            target_label = _metadata_target_label(doc, target_lookup.get(_resolved(output_dir)))
            output_label = output_label or target_label
            if target_label and target_label in expected_selections:
                expected = expected_selections[target_label]
                if selection != expected:
                    _fail(
                        f"{metadata_file} has bazel.go.payload_selection={selection!r} for "
                        f"{target_label}; expected {expected!r}"
                    )

        if empty_session_outputs is not None and has_empty_session and output_label:
            empty_session_outputs[_resolved(output_dir)] = output_label
        if test_result_outputs is not None and has_test_events and output_label:
            test_result_outputs[_resolved(output_dir)] = output_label

    if require_json_payloads and payload_count == 0:
        if missing_test_payloads:
            _fail(f"missing JSON payloads under {missing_test_payloads[0]}")
        _fail("no JSON payload files were found under selected test.outputs directories")
    for output_dir in missing_test_payloads:
        _warn(f"missing test payloads under {output_dir}; its test process wrote no Test Optimization results")
    if require_bazel_metadata and metadata_count == 0:
        _fail("no bazel_target_metadata.json files were found under selected test.outputs directories")
    return selection_summary


def _effective_allowed_payload_selections(
    configured: set[str] | None,
    forbid_full_bundle_no_match: bool,
) -> set[str]:
    """Return the payload-selection allowlist enforced by the doctor."""
    allowed = set(configured or DEFAULT_ALLOWED_GO_PAYLOAD_SELECTIONS)
    invalid = sorted(allowed - VALID_GO_PAYLOAD_SELECTIONS)
    if invalid:
        _fail(
            "allowed_payload_selections contains unsupported value(s): "
            f"{', '.join(invalid)}; expected one of: {VALID_GO_PAYLOAD_SELECTIONS_TEXT}"
        )
    if not configured and not forbid_full_bundle_no_match:
        allowed.add("full_bundle_no_match")
    if forbid_full_bundle_no_match and "full_bundle_no_match" in allowed:
        _fail(
            "allowed_payload_selections includes full_bundle_no_match while "
            "forbid_full_bundle_no_match=True"
        )
    return allowed


def _validate_expected_payload_selection_values(expected_selections: dict[str, str]) -> None:
    """Validate target-specific payload-selection expectations."""
    for target, selection in expected_selections.items():
        if selection not in VALID_GO_PAYLOAD_SELECTIONS:
            _fail(
                f"expected_payload_selection_by_target[{target!r}] has unsupported value "
                f"{selection!r}; expected one of: {VALID_GO_PAYLOAD_SELECTIONS_TEXT}"
            )


def _metadata_target_label(doc: dict[str, Any], fallback: str | None) -> str | None:
    """Return the Bazel target label recorded in metadata, or the expected-target fallback."""
    target = doc.get("bazel.target")
    if isinstance(target, str) and target:
        return target
    return fallback


def _format_selection_summary(summary: dict[str, int]) -> str:
    """Format a deterministic payload-selection summary for human-readable doctor output."""
    if not summary:
        return "none"
    return ", ".join(f"{selection}={summary[selection]}" for selection in sorted(summary))


def _sorted_pairs(pairs: Iterable[tuple[str, str]]) -> list[list[str]]:
    """Return deterministic JSON-friendly label/output-key pairs."""
    return [[label, output_key] for label, output_key in sorted(pairs)]


def _set_report_result(
    report: dict[str, Any],
    *,
    status: str,
    reason_code: str,
    reason: str,
    next_steps: list[str] | None = None,
) -> None:
    """Set the report's customer-facing result block."""
    report["result"] = {
        "status": status,
        "reason_code": reason_code,
        "reason": reason,
        "next_steps": list(next_steps or []),
    }


def _target_labels_from_pairs(pairs: set[tuple[str, str]]) -> list[str]:
    """Return deterministic labels from BEP `(label, output_key)` pairs."""
    return sorted({label for label, _ in pairs})


def _new_diagnostic_report(args: argparse.Namespace) -> dict[str, Any]:
    """Create the base machine-readable doctor report."""
    return {
        "schema_version": 1,
        "tool": "dd-test-optimization-doctor",
        "status": "running",
        "result": {
            "status": "running",
            "reason_code": "running",
            "reason": "Doctor validation is still running.",
            "next_steps": [],
        },
        "config": {
            "config_path": "",
            "workspace": "",
            "testlogs_dir": "",
            "expected_targets": [],
            "expected_targets_source": "discovery",
            "freshness_source": args.freshness_source,
            "freshness_mode": args.freshness_mode,
            "artifact_source": args.artifact_source,
            "remote_artifacts": args.remote_artifacts,
        },
        "bep": {
            "files": [],
            "seen_targets": [],
            "eligible_outputs": 0,
            "eligible_output_keys": [],
            "cached_outputs": 0,
            "cached_output_keys": [],
            "remote_only_outputs": [],
            "missing_output_mappings": [],
            "skipped_targets": [],
            "artifact_references": 0,
            "selected_artifact_outputs": [],
            "blocked_artifact_labels": [],
        },
        "artifacts": {
            "staging_requested": False,
            "staging_enabled": False,
            "staging_dir": "",
            "staged_count": 0,
            "staged": [],
        },
        "targets": {
            "expected": [],
            "seen_in_bep": [],
            "fresh": [],
            "cached": [],
            "missing": [],
            "remote_only": [],
            "skipped": [],
        },
        "outputs": [],
        "summary": {
            "expected_targets": 0,
            "validated_output_dirs": 0,
            "upload_candidates": 0,
            "payloads": {
                "json": 0,
                "msgpack": 0,
                "tests": 0,
                "coverage": 0,
                "telemetry": 0,
            },
            "metadata_files": 0,
            "payload_selection": {},
        },
        "errors": [],
        "warnings": [],
    }


def _diagnostic_payload_counts(output_dir: Path) -> dict[str, int]:
    """Return payload file counts used by the machine-readable report."""
    payload_root = output_dir / "payloads"
    payloads = _payload_files(output_dir)
    counts = {
        "json": len(payloads),
        "msgpack": len(_msgpack_payload_files(output_dir)),
        "tests": 0,
        "coverage": 0,
        "telemetry": 0,
    }
    # Payload paths extend payload_root's string; relative_to decides otherwise.
    prefix = str(payload_root) + os.sep
    for payload in payloads:
        text = str(payload)
        if text.startswith(prefix):
            bucket = text[len(prefix):].split(os.sep, 1)[0]
        else:
            try:
                relative = payload.relative_to(payload_root)
            except ValueError:
                continue
            if not relative.parts:
                continue
            bucket = relative.parts[0]
        if bucket in {"tests", "coverage", "telemetry"}:
            counts[bucket] += 1
    return counts


def _read_json_for_report(path: Path) -> Any:
    """Best-effort JSON loader for diagnostics that must not change validation."""
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _diagnostic_metadata(output_dir: Path, fallback_label: str | None) -> dict[str, Any]:
    """Return Bazel metadata details for one output directory without failing validation."""
    metadata_files = _metadata_files(output_dir)
    metadata = {
        "count": len(metadata_files),
        "files": [str(path) for path in metadata_files],
        "target": fallback_label or "",
        "payload_selection": "",
    }
    for metadata_file in metadata_files:
        doc = _report_metadata(metadata_file)
        if not isinstance(doc, dict):
            continue
        target = _metadata_target_label(doc, fallback_label)
        if target:
            metadata["target"] = target
        selection = doc.get("bazel.go.payload_selection")
        if isinstance(selection, str):
            metadata["payload_selection"] = selection
        break
    return metadata


def _diagnostic_output_entries(
    output_dirs: list[Path],
    *,
    target_by_output_dir: dict[Path, str],
    staged: list[StagedBepArtifact],
    testlogs_dir: Path | None,
) -> list[dict[str, Any]]:
    """Build report entries for local and staged test output directories."""
    staged_by_dir = {_resolved(item.output_dir): item for item in staged}
    entries = []
    for output_dir in output_dirs:
        resolved = _resolved(output_dir)
        staged_item = staged_by_dir.get(resolved)
        fallback_label = target_by_output_dir.get(resolved)
        metadata = _diagnostic_metadata(output_dir, fallback_label)
        label = metadata.get("target") or fallback_label or ""
        output_key = staged_item.output_key if staged_item is not None else _local_test_output_key(
            output_dir,
            testlogs_dir=testlogs_dir,
        )
        payloads = _diagnostic_payload_counts(output_dir)
        entries.append(
            {
                "path": str(resolved),
                "label": label,
                "source": "staged" if staged_item is not None else "local",
                "output_key": output_key,
                "payloads": payloads,
                "metadata": metadata,
                "upload_candidate": payloads["json"] > 0,
            }
        )
    return entries


def _update_diagnostic_output_summary(report: dict[str, Any], output_entries: list[dict[str, Any]]) -> None:
    """Update report summary counts from output entries."""
    payload_totals = {
        "json": 0,
        "msgpack": 0,
        "tests": 0,
        "coverage": 0,
        "telemetry": 0,
    }
    metadata_count = 0
    upload_candidates = 0
    for entry in output_entries:
        payloads = entry.get("payloads", {})
        for key in payload_totals:
            payload_totals[key] += int(payloads.get(key, 0))
        metadata = entry.get("metadata", {})
        metadata_count += int(metadata.get("count", 0))
        if entry.get("upload_candidate"):
            upload_candidates += 1
    report["outputs"] = output_entries
    report["summary"]["validated_output_dirs"] = len(output_entries)
    report["summary"]["upload_candidates"] = upload_candidates
    report["summary"]["payloads"] = payload_totals
    report["summary"]["metadata_files"] = metadata_count


def _update_diagnostic_config(
    report: dict[str, Any],
    *,
    config_path: Path,
    workspace: Path,
    testlogs_dir: Path | None,
    expected_targets: list[str],
    expected_targets_source: str,
    bep_files: list[Path],
    staging_requested: bool,
) -> None:
    """Record resolved runtime configuration in the report."""
    report["config"].update(
        {
            "config_path": str(config_path),
            "workspace": str(workspace),
            "testlogs_dir": str(testlogs_dir) if testlogs_dir is not None else "",
            "expected_targets": list(expected_targets),
            "expected_targets_source": expected_targets_source,
        }
    )
    report["summary"]["expected_targets"] = len(expected_targets)
    report["bep"]["files"] = [str(path) for path in bep_files]
    report["artifacts"]["staging_requested"] = staging_requested
    report["targets"]["expected"] = list(expected_targets)


def _update_diagnostic_bep(
    report: dict[str, Any],
    freshness: BepFreshness | None,
    *,
    selected_bep_artifact_outputs: set[tuple[str, str]] | None = None,
    blocked_bep_artifact_labels: set[str] | None = None,
) -> None:
    """Record parsed BEP freshness and artifact-selection diagnostics."""
    if freshness is None:
        return
    seen_targets = {
        label
        for label, _ in freshness.eligible_outputs.union(freshness.cached_outputs)
    }
    seen_targets.update(item.label for item in freshness.remote_only_outputs)
    seen_targets.update(freshness.artifact_reference_labels)
    seen_targets.update(freshness.skipped_targets)
    expected = set(report.get("targets", {}).get("expected", []))
    cached_labels = set(_target_labels_from_pairs(freshness.cached_outputs))
    fresh_labels = set(_target_labels_from_pairs(freshness.eligible_outputs))
    remote_only_labels = {item.label for item in freshness.remote_only_outputs}
    report["bep"].update(
        {
            "seen_targets": sorted(seen_targets),
            "eligible_outputs": len(freshness.eligible_outputs),
            "eligible_output_keys": _sorted_pairs(freshness.eligible_outputs),
            "cached_outputs": len(freshness.cached_outputs),
            "cached_output_keys": _sorted_pairs(freshness.cached_outputs),
            "remote_only_outputs": [
                {
                    "label": item.label,
                    "output_key": item.output_key,
                    "artifact": _display_artifact_reference(item.artifact),
                    "reason": item.reason,
                }
                for item in freshness.remote_only_outputs
            ],
            "completeness_errors": [{"label": label, "message": message} for label, message in freshness.completeness_errors],
            "strict_completeness": resolve_freshness_policy(report["config"]["freshness_mode"], "bep").strict_bep,
            "missing_output_mappings": sorted(freshness.missing_output_mappings),
            "skipped_targets": sorted(freshness.skipped_targets),
            "artifact_references": freshness.artifact_reference_count,
            "selected_artifact_outputs": _sorted_pairs(selected_bep_artifact_outputs or set()),
            "blocked_artifact_labels": sorted(blocked_bep_artifact_labels or set()),
        }
    )
    report["targets"].update(
        {
            "seen_in_bep": sorted(seen_targets),
            "fresh": sorted(fresh_labels),
            "cached": sorted(cached_labels),
            "missing": sorted(expected.difference(seen_targets)),
            "remote_only": sorted(remote_only_labels),
            "skipped": sorted(freshness.skipped_targets),
        }
    )


def _diagnostic_staged_carrier(item: StagedBepArtifact) -> str:
    """Return a stable carrier type for staged BEP artifacts."""
    if item.downloaded:
        return "downloaded_outputs_zip"
    normalized = _strip_file_uri(item.fetch_value).replace("\\", "/").lower().rstrip("/")
    if normalized == "outputs.zip" or normalized.endswith("/outputs.zip"):
        return "outputs_zip"
    if normalized == "test.outputs" or normalized.endswith("/test.outputs"):
        return "test_outputs"
    return "unknown"


def _update_diagnostic_artifacts(
    report: dict[str, Any],
    *,
    staging_enabled: bool,
    staging_base: Path | None,
    staged: list[StagedBepArtifact],
) -> None:
    """Record BEP artifact staging diagnostics."""
    report["artifacts"].update(
        {
            "staging_enabled": staging_enabled,
            "staging_dir": str(staging_base) if staging_base is not None else "",
            "staged_count": len(staged),
            "staged": [
                {
                    "label": item.label,
                    "output_key": item.output_key,
                    "path": str(item.output_dir),
                    "downloaded": item.downloaded,
                    "remote_only": item.remote_only,
                    "fetch_value": _display_artifact_reference(item.fetch_value),
                    "carrier": _diagnostic_staged_carrier(item),
                }
                for item in staged
            ],
        }
    )


def _write_diagnostic_report(args: argparse.Namespace, report: dict[str, Any]) -> None:
    """Write the requested machine-readable doctor report."""
    if not args.report_json:
        return
    report_path = Path(args.report_json).expanduser()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _default_support_bundle_collector() -> Path:
    """Return the source-tree default collector path for direct runtime execution."""
    return Path(__file__).resolve().parents[1] / "test_optimization" / "create_support_bundle.py"


def _support_bundle_collector_path(args: argparse.Namespace) -> Path | None:
    """Return the configured or default support bundle collector path."""
    candidates = []
    if args.support_bundle_collector:
        candidates.append(Path(args.support_bundle_collector).expanduser())
    candidates.extend([
        _default_support_bundle_collector(),
        Path.cwd() / "tools" / "test_optimization" / "create_support_bundle.py",
    ])
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _load_support_bundle_collector(path: Path) -> Any:
    """Load the support-bundle collector module from a file path."""
    spec = importlib.util.spec_from_file_location("dd_topt_create_support_bundle", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load support bundle collector: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _support_bundle_output_base(config_path: Path) -> Path | None:
    """Infer Bazel output_base from the generated config path when available."""
    execroot = _infer_bazel_execroot(config_path)
    if execroot is None:
        return None
    # output_base/execroot/<workspace>
    if execroot.parent.name == "execroot":
        return execroot.parent.parent
    return None


def _doctor_command_manifest(
    *,
    args: argparse.Namespace,
    report: dict[str, Any],
    report_path: Path,
    config_path: Path,
    workspace: Path,
    bep_files: list[Path],
) -> dict[str, Any]:
    """Return effective doctor flags for the support bundle."""
    return {
        "source": "doctor",
        "config": str(config_path),
        "workspace_root": str(workspace),
        "doctor_report_json": str(report_path),
        "uploader_report_json": "",
        "upload_report_json": "",
        "upload_mode": "doctor_only_no_uploader",
        "bep_files": [str(path) for path in bep_files],
        "freshness_source": args.freshness_source,
        "freshness_mode": args.freshness_mode,
        "artifact_source": args.artifact_source,
        "remote_artifacts": args.remote_artifacts,
        "artifact_staging_dir": args.artifact_staging_dir,
        "bep_artifact_downloader": args.bep_artifact_downloader,
        "bep_artifact_downloader_timeout_sec": args.bep_artifact_downloader_timeout_sec,
        "targets": list(report.get("targets", {}).get("expected", [])),
    }


def _write_doctor_support_bundle(args: argparse.Namespace, report: dict[str, Any]) -> None:
    """Write a doctor-only support bundle when requested, without changing doctor status."""
    if not args.support_bundle:
        return
    collector_path = _support_bundle_collector_path(args)
    if collector_path is None:
        _warn("support bundle collector not found")
        return
    output = Path(args.support_bundle).expanduser()
    previous_renderer = os.environ.get("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_RENDERER")
    try:
        if args.support_bundle_renderer:
            os.environ["DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_RENDERER"] = args.support_bundle_renderer
        collector = _load_support_bundle_collector(collector_path)
        workspace = _workspace_root()
        config_path = Path(args.config).resolve()
        bep_files = _configured_bep_json_files(args)
        with tempfile.TemporaryDirectory(prefix="dd-topt-doctor-support-") as tmp:
            tmp_root = Path(tmp)
            report_path = tmp_root / "doctor-report.json"
            report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            command_manifest_path = tmp_root / "doctor-command-manifest.json"
            command_manifest_path.write_text(
                json.dumps(
                    _doctor_command_manifest(
                        args=args,
                        report=report,
                        report_path=report_path,
                        config_path=config_path,
                        workspace=workspace,
                        bep_files=bep_files,
                    ),
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            collector_args = [
                "--report-dir",
                str(tmp_root),
                "--report-json",
                str(report_path),
                "--output",
                str(output),
                "--command-manifest-json",
                str(command_manifest_path),
                "--workspace-root",
                str(workspace),
                "--tmp-root",
                str(tmp_root),
            ]
            output_base = _support_bundle_output_base(config_path)
            if output_base is not None:
                collector_args.extend(["--output-base", str(output_base)])
            for bep_file in bep_files:
                collector_args.extend(["--bep-json", str(bep_file)])
            collector.main(collector_args)
    except Exception as exc:
        _warn(f"failed to create support bundle {output}: {exc}")
    finally:
        if previous_renderer is None:
            os.environ.pop("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_RENDERER", None)
        else:
            os.environ["DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_RENDERER"] = previous_renderer


def _write_requested_diagnostics(args: argparse.Namespace, report: dict[str, Any]) -> None:
    """Write requested doctor diagnostics and support artifacts."""
    _write_diagnostic_report(args, report)
    _write_doctor_support_bundle(args, report)


def _exit_code(exc: SystemExit) -> int:
    """Return a numeric code for SystemExit values."""
    if exc.code is None:
        return 0
    if isinstance(exc.code, int):
        return exc.code
    return 1


def _classify_diagnostic_failure(report: dict[str, Any], message: str) -> tuple[str, str, list[str]]:
    """Map known doctor failures to stable reason codes."""
    targets = report.get("targets", {})
    if (
        "BEP freshness validation is required but no BEP JSON file was configured" in message
        or "BEP freshness source was selected but no BEP JSON file was configured" in message
        or "--artifact-source=bep requires --bep-json" in message
    ):
        return (
            "missing_bep_json",
            "BEP freshness or artifact staging was required, but no BEP JSON was configured.",
            ["Pass --bep-json from the matching bazel test invocation."],
        )
    if targets.get("cached") and (
        "not fresh in BEP" in message
        or "did not authorize" in message
        or "only cached results" in message
    ):
        return (
            "target_cached_by_bazel",
            "Cached Bazel outputs did not satisfy the requested BEP freshness contract.",
            [
                "Use the BEP from the exact matching bazel test invocation and verify each expected target is fresh or exclusively cached."
            ],
        )
    if targets.get("missing"):
        return (
            "expected_target_not_seen_in_bep",
            "At least one expected target was not present in the BEP file.",
            ["Use the BEP file produced by the same bazel test command that ran the expected target."],
        )
    if targets.get("remote_only") or "remote-only" in message:
        return (
            "bep_output_remote_only_without_downloader",
            "BEP selected remote-only outputs that could not be materialized locally.",
            [
                "Enable --remote-artifacts=download; configure --bep-artifact-downloader for non-HTTP remote providers or HTTP endpoints requiring custom auth."
            ],
        )
    if "no Test Optimization output directories found" in message:
        return (
            "no_test_outputs_found",
            "No local or staged test.outputs directories were found.",
            ["Use --artifact-source=bep with the matching --bep-json, or configure Bazel to materialize test outputs."],
        )
    if "outputs.zip" in message and "payload" in message and "json" in message.lower():
        return (
            "zip_contains_no_payloads",
            "outputs.zip was found, but it did not contain payload JSON files.",
            [
                "Inspect the archive for payloads/tests, payloads/coverage, or payloads/telemetry JSON files."
            ],
        )
    if "payload" in message and "json" in message.lower():
        return (
            "no_payload_json_found",
            "Test output directories were found, but no JSON payloads were available.",
            [
                "Inspect TEST_UNDECLARED_OUTPUTS_DIR and outputs.zip for payloads/tests, payloads/coverage, or payloads/telemetry files."
            ],
        )
    return (
        "doctor_failed",
        "Doctor validation failed before upload.",
        ["Inspect the doctor errors array and command logs."],
    )


def _record_diagnostic_failure(report: dict[str, Any], exc: BaseException) -> None:
    """Record a failure in the machine-readable report."""
    status = "fail"
    message = _LAST_FAILURE_MESSAGE or str(exc)
    if isinstance(exc, SystemExit):
        code = _exit_code(exc)
        if code == 0:
            status = "ok"
        report["exit_code"] = code
        if not message and code != 0:
            message = f"doctor exited with status {code}"
    else:
        status = "error"
        report["exit_code"] = 1
    report["status"] = status
    if message and status != "ok":
        report["errors"].append(message)
    if status == "ok":
        _set_report_result(
            report,
            status="ok",
            reason_code="ok",
            reason="Doctor validation succeeded.",
        )
    elif status == "error":
        _set_report_result(
            report,
            status="error",
            reason_code="doctor_failed",
            reason="Doctor validation failed with an unexpected error.",
            next_steps=["Inspect the doctor errors array and command logs."],
        )
    else:
        reason_code, reason, next_steps = _classify_diagnostic_failure(report, message)
        _set_report_result(
            report,
            status="fail",
            reason_code=reason_code,
            reason=reason,
            next_steps=next_steps,
        )


def main(argv: list[str]) -> int:
    global _LAST_FAILURE_MESSAGE
    _LAST_FAILURE_MESSAGE = None
    try:
        resolve_log_level()
    except ValueError as exc:
        _fail(str(exc))
    args = _parse_args(argv)
    report = _new_diagnostic_report(args)
    try:
        with _cached_filesystem():
            rc = _run_doctor(args, report)
    except _ValidatedWithDdtest as validated:
        if validated.exit_code:
            raise SystemExit(validated.exit_code) from None
        return 0
    except SystemExit as exc:
        _record_diagnostic_failure(report, exc)
        _write_requested_diagnostics(args, report)
        raise
    except Exception as exc:
        _record_diagnostic_failure(report, exc)
        _write_requested_diagnostics(args, report)
        raise
    report["status"] = "ok" if rc == 0 else "fail"
    report["exit_code"] = rc
    if rc == 0:
        _set_report_result(
            report,
            status="ok",
            reason_code="ok",
            reason="Doctor validation succeeded.",
        )
    else:
        reason_code, reason, next_steps = _classify_diagnostic_failure(report, "")
        _set_report_result(
            report,
            status="fail",
            reason_code=reason_code,
            reason=reason,
            next_steps=next_steps,
        )
    _write_requested_diagnostics(args, report)
    return rc


class _ValidatedWithDdtest(Exception):
    """ddtest validated the outputs, printed the messages and wrote the report."""

    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code


class _NotDelegated(Exception):
    """An input that only this doctor reads as it should."""


def _ddtest_context_manifest(config: dict[str, Any], config_path: Path) -> dict[str, Any] | None:
    """The context manifest and the path that runfiles give each of its lines."""
    if not config.get("require_git_metadata"):
        return None
    if "context_manifest_path" not in config:
        raise _NotDelegated("context_manifest_path")
    manifest = _resolve_configured_context_manifest(config, config_path)
    resolved: dict[str, str] = {}
    if manifest.exists():
        try:
            lines = manifest.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise _NotDelegated("context manifest") from exc
        for raw_line in lines:
            parts = raw_line.split("\t")
            if raw_line.strip() and len(parts) == 3:
                resolved[raw_line] = str(_resolve_runfile_path([parts[2], parts[1]]))
    return {"path": str(manifest), "resolved": resolved}


def _ddtest_support_bundle(args: argparse.Namespace, config_path: Path) -> dict[str, Any] | None:
    """What ddtest needs to write the support bundle as the default collector does."""
    if not args.support_bundle:
        return None
    if (args.support_bundle_collector or args.support_bundle_renderer
            or os.environ.get("DD_TEST_OPTIMIZATION_SUPPORT_BUNDLE_RENDERER")):
        raise _NotDelegated("custom support bundle collector or renderer")
    collector_path = _support_bundle_collector_path(args)
    if collector_path is None:
        return {"collector_missing": True}
    if collector_path != _default_support_bundle_collector():
        raise _NotDelegated("support bundle collector outside the doctor's runfiles")
    try:
        collector = _load_support_bundle_collector(collector_path)
        runtime = collector._runtime_metadata("bazel")
    except Exception as exc:
        raise _NotDelegated("support bundle collector") from exc
    renderer = getattr(collector, "render_summary_from_reports", None)
    if renderer is not None and Path(renderer.__code__.co_filename).resolve() != (
            collector_path.parent / "render_report_summary.py").resolve():
        raise _NotDelegated("custom support bundle renderer")
    if not all(isinstance(value, str) for value in runtime.values()):
        raise _NotDelegated("support bundle runtime metadata")
    output_base = _support_bundle_output_base(config_path)
    return {
        "collector_missing": False,
        "runtime": runtime,
        "renderer": renderer is not None,
        "output_base": str(output_base) if output_base is not None else "",
    }


def _validate_with_ddtest(
    ddtest: Path, args: argparse.Namespace, config: dict[str, Any], config_path: Path, bep_files: list[Path],
) -> int | None:
    """Validate the outputs with ddtest, from the expected targets on.

    ddtest runs the rest of _run_doctor with the same messages, report and
    exit status. It answers "fallback", having printed nothing, when an input
    needs this doctor's own reading, such as invalid JSON or an operating
    system error whose text the doctor prints; this doctor then validates the
    outputs itself. Returns the exit status, or None to validate here.
    """
    try:
        expected_targets_file = _resolve_configured_optional_runfile(
            config, config_path, "expected_targets_file_path", "expected_targets_file_short_path")
        context_manifest = _ddtest_context_manifest(config, config_path)
        support_bundle = _ddtest_support_bundle(args, config_path)
        document = json.dumps(config, allow_nan=False)
    except (_NotDelegated, ValueError):
        return None
    request = {
        "schema_version": 1,
        "args": {
            "expected_target": list(args.expected_target),
            "expected_targets_file": args.expected_targets_file or "",
            "context_entry": list(args.context_entry),
            "bep_json": list(args.bep_json),
            "freshness_source": args.freshness_source,
            "freshness_mode": args.freshness_mode,
            "artifact_source": args.artifact_source,
            "remote_artifacts": args.remote_artifacts,
            "artifact_staging_dir": args.artifact_staging_dir,
            "bep_artifact_downloader": args.bep_artifact_downloader,
            "bep_artifact_downloader_timeout_sec": args.bep_artifact_downloader_timeout_sec,
            "report_json": args.report_json,
            "support_bundle": args.support_bundle,
            "support_bundle_renderer": args.support_bundle_renderer,
        },
        "config_path": str(config_path),
        "config": "__CONFIG__",
        "bep_files": [str(path) for path in bep_files],
        "expected_targets_file": str(expected_targets_file) if expected_targets_file is not None else "",
        "execroot_roots": [str(root) for root in _execroot_roots()],
        "output_base_roots": [str(root) for root in _output_base_roots()],
    }
    if context_manifest is not None:
        request["context_manifest"] = context_manifest
    if support_bundle is not None:
        request["support_bundle"] = support_bundle
    # The configuration keeps its key order and its numbers as loaded.
    text = json.dumps(request).replace('"__CONFIG__"', document, 1)
    try:
        completed = subprocess.run(
            [str(ddtest), "instrument", "bazel", "validate"],
            input=text, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        if completed.returncode != 0:
            raise ValueError(completed.stderr.strip() or f"exit status {completed.returncode}")
        result = json.loads(completed.stdout)
        status = result["status"]
        exit_code = result["exit_code"]
        if status not in {"done", "fallback"} or not isinstance(exit_code, int):
            raise ValueError("unexpected validation result")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _warn(f"ddtest could not validate the outputs ({exc}); validating them without it")
        return None
    if status == "fallback":
        return None
    sys.stdout.write(result["stdout"])
    sys.stderr.write(result["stderr"])
    return exit_code


def _run_doctor(args: argparse.Namespace, report: dict[str, Any]) -> int:
    bep_files = _configured_bep_json_files(args)
    staging_requested = _artifact_staging_requested(args)
    if args.artifact_source == "bep" and not bep_files:
        _fail("--artifact-source=bep requires --bep-json or DD_TEST_OPTIMIZATION_BEP_JSON")
    policy = resolve_freshness_policy(args.freshness_mode, "bep")
    strict_bep_required = policy.source_required
    if args.freshness_source == "execution_log" and strict_bep_required:
        _fail("doctor freshness validation only supports BEP; use --freshness-source=bep")

    config_path = Path(args.config).resolve()
    config = _load_json(config_path)
    execroot = _infer_bazel_execroot(config_path)
    if execroot is not None and not os.environ.get(DOCTOR_EXECROOT_ENV):
        os.environ[DOCTOR_EXECROOT_ENV] = str(execroot)
    # ddtest's path may be relative to the execroot inferred above.
    ddtest = _resolve_configured_optional_runfile(config, config_path, "ddtest_path", "ddtest_short_path")
    if ddtest is not None and not ddtest.is_file():
        _warn(f"ddtest is missing from the doctor's runfiles ({ddtest}); validating the outputs without it")
    elif _run_cache is not None:
        _run_cache.inspector = ddtest
        if ddtest is not None:
            exit_code = _validate_with_ddtest(ddtest, args, config, config_path, bep_files)
            if exit_code is not None:
                raise _ValidatedWithDdtest(exit_code)

    runtime_selection = bool(config.get("runtime_selection", False))
    expected_targets, expected_targets_source = _resolve_expected_targets(
        config,
        config_path,
        args.expected_target,
        runtime_selection,
        runtime_targets_file=Path(args.expected_targets_file) if args.expected_targets_file else None,
    )
    runtime_contexts = _load_runtime_contexts(args.context_entry)
    if runtime_selection and not runtime_contexts:
        _fail("runtime selection requires at least one --context-entry argument")

    workspace = _workspace_root()
    testlogs_dir = _resolve_testlogs_dir(
        workspace,
        # Expected-target validation below uses BEP to distinguish a missing
        # output from a cached or platform-skipped target, and discovery can
        # find outputs under the BEP's roots.
        allow_missing=staging_requested or bool(bep_files),
    )

    if config["forbid_dd_git_test_env"]:
        _validate_bazelrc(workspace)
    if config["require_git_metadata"]:
        if runtime_contexts:
            _validate_git_metadata_contexts(runtime_contexts)
        else:
            context_manifest = _resolve_configured_context_manifest(config, config_path)
            _validate_git_metadata(context_manifest)
    _update_diagnostic_config(
        report,
        config_path=config_path,
        workspace=workspace,
        testlogs_dir=testlogs_dir,
        expected_targets=expected_targets,
        expected_targets_source=expected_targets_source,
        bep_files=bep_files,
        staging_requested=staging_requested,
    )
    staged: list[StagedBepArtifact] = []
    staging_base: Path | None = None
    output_dirs: list[Path]
    target_by_output_dir: dict[Path, str]
    freshness: BepFreshness | None = None

    try:
        staging_enabled = _artifact_staging_enabled(args, set())
        if bep_files:
            if args.freshness_mode != "disabled" or staging_enabled:
                freshness = _parse_bep_freshness(
                    bep_files,
                    unavailable_is_error=staging_enabled or args.freshness_mode != "optional",
                    workspace=workspace,
                    ddtest=_run_cache.inspector if _run_cache is not None else None,
                    references=staging_enabled,
                )
                _update_diagnostic_bep(report, freshness)
        elif strict_bep_required:
            _fail(
                "BEP freshness validation is required but no BEP JSON file was configured. "
                "Run bazel test with --build_event_json_file=.topt/bazel-bep.json and rerun "
                "the doctor with --bep-json=.topt/bazel-bep.json --freshness-source=bep "
                "--freshness-mode=required."
            )
        elif args.freshness_source == "bep":
            _warn("BEP freshness source was selected but no BEP JSON file was configured; skipping BEP freshness validation")

        # Only a BEP that freshness accepted moves outputs to its roots: with
        # freshness disabled, even when the BEP is read to stage artifacts, or
        # an optional BEP that is missing or rejected, validation stays on
        # bazel-testlogs.
        bep_sources = _present_bep_test_output_sources(
            bep_files if freshness is not None and args.freshness_mode != "disabled" else [])

        if expected_targets:
            output_dirs = []
            target_by_output_dir = {}
            # A target that the BEP reports under its own roots is also looked
            # up under bazel-testlogs, for the outputs that no present root binds.
            local_root = testlogs_dir.resolve() if testlogs_dir is not None else None
            roots_by_label = {
                label: roots + ((local_root,) if local_root is not None and local_root not in roots else ())
                for label, roots in bep_sources.roots_by_label.items()
            }
            for label, target_output_dirs in _expected_targets_outputs(
                testlogs_dir,
                expected_targets,
                allow_missing=staging_requested or bool(bep_files),
                testlogs_dirs_by_label=roots_by_label,
            ):
                target_output_dirs = _bound_output_dirs(label, target_output_dirs, bep_sources, testlogs_dir)
                output_dirs.extend(target_output_dirs)
                for output_dir in target_output_dirs:
                    target_by_output_dir[_resolved(output_dir)] = label
        else:
            output_dirs = _candidate_output_dirs_with_bep_roots(testlogs_dir, bep_sources)
            target_by_output_dir = {}
            if not output_dirs and not staging_requested:
                if testlogs_dir is None:
                    _fail("could not find bazel-testlogs; set TESTLOGS_DIR or run from the Bazel workspace root")
                _fail(f"no Test Optimization output directories found under {testlogs_dir}")

        # Strict BEP freshness reads only the outputs of fresh expected
        # targets, and inspects them when it selects them; otherwise the
        # doctor may read every output.
        if not (expected_targets and bep_files and args.freshness_mode != "disabled" and policy.strict_bep
                and not staging_enabled):
            _inspect_outputs(output_dirs)

        selected_bep_artifact_outputs: set[tuple[str, str]] = set()
        blocked_bep_artifact_labels: set[str] = set()
        _update_diagnostic_artifacts(
            report,
            staging_enabled=staging_enabled,
            staging_base=staging_base,
            staged=staged,
        )
        if staging_enabled and freshness is not None:
            selected_labels = set(expected_targets) if expected_targets else None
            selected_bep_artifact_outputs = _selected_bep_artifact_outputs(
                freshness,
                workspace,
                args.remote_artifacts,
            )
            if selected_labels is not None:
                selected_bep_artifact_outputs = {
                    output for output in selected_bep_artifact_outputs if output[0] in selected_labels
                }
            blocked_bep_artifact_labels = _blocked_bep_artifact_labels(freshness, args.remote_artifacts)
            if selected_labels is not None:
                blocked_bep_artifact_labels.intersection_update(selected_labels)
            _update_diagnostic_bep(
                report,
                freshness,
                selected_bep_artifact_outputs=selected_bep_artifact_outputs,
                blocked_bep_artifact_labels=blocked_bep_artifact_labels,
            )
            staging_base = _artifact_staging_dir(args, workspace)
            staged = _stage_bep_artifacts(
                freshness,
                workspace=workspace,
                staging_dir=staging_base,
                remote_artifacts=args.remote_artifacts,
                selected_labels=selected_labels,
                downloader=args.bep_artifact_downloader,
                downloader_timeout_sec=args.bep_artifact_downloader_timeout_sec,
            )
            _apply_staged_bep_artifacts_to_freshness(freshness, staged)
            _update_diagnostic_bep(
                report,
                freshness,
                selected_bep_artifact_outputs=selected_bep_artifact_outputs,
                blocked_bep_artifact_labels=blocked_bep_artifact_labels,
            )
            _update_diagnostic_artifacts(
                report,
                staging_enabled=staging_enabled,
                staging_base=staging_base,
                staged=staged,
            )
            output_dirs, target_by_output_dir = _merge_staged_output_dirs(
                output_dirs,
                staged,
                selected_bep_artifact_outputs,
                blocked_bep_artifact_labels,
                target_by_output_dir,
                testlogs_dir,
            )

        if args.freshness_mode != "disabled" and freshness is not None:
            required = policy.strict_bep
            output_key_by_output_dir = {_resolved(item.output_dir): item.output_key for item in staged}
            label_by_output_dir = {_resolved(item.output_dir): item.label for item in staged}
            if expected_targets:
                output_dirs = _validate_expected_target_bep_freshness(
                    output_dirs,
                    set(expected_targets),
                    freshness,
                    required=required,
                    output_key_by_output_dir=output_key_by_output_dir,
                    label_by_output_dir=label_by_output_dir,
                    require_bazel_metadata=config["require_bazel_metadata"],
                )
            else:
                output_dirs = _validate_discovered_bep_freshness(
                    output_dirs,
                    freshness,
                    required=required,
                    output_key_by_output_dir=output_key_by_output_dir,
                    label_by_output_dir=label_by_output_dir,
                    require_bazel_metadata=config["require_bazel_metadata"],
                )

            target_by_output_dir.update(label_by_output_dir)
        if freshness is not None and freshness.ambiguous_labels.intersection(expected_targets):
            _fail("BEP freshness is ambiguous: target reported as both platform-skipped and executed")
        if freshness is not None and policy.strict_bep:
            error = first_bep_completeness_error(freshness.completeness_errors, freshness.identified_labels.union(expected_targets))
            if error:
                _fail(error)
        if not output_dirs:
            non_fresh_expected_targets = False
            if expected_targets and freshness is not None:
                bep_fresh_labels = set(_target_labels_from_pairs(freshness.eligible_outputs))
                bep_cached_labels = set(_target_labels_from_pairs(freshness.cached_outputs))
                non_fresh_expected_targets = set(expected_targets).issubset(
                    (exclusively_cached_labels(freshness.executions) if freshness.executions else bep_cached_labels.difference(bep_fresh_labels)).union(freshness.skipped_targets)
                )
            if non_fresh_expected_targets:
                _update_diagnostic_output_summary(report, [])
                report["summary"]["payload_selection"] = {}
                _summary(
                    "OK: all expected targets were cached "
                    "or skipped as platform-incompatible; no fresh payloads require validation"
                )
                return 0
            if expected_targets:
                _fail("no Test Optimization output directories found for expected targets after BEP artifact staging")
            missing_root = testlogs_dir if testlogs_dir is not None else workspace / "bazel-testlogs"
            _fail(f"no Test Optimization output directories found under {missing_root}")

        # Staged outputs appear after the first inspection.
        _inspect_outputs(output_dirs)
        _update_diagnostic_output_summary(
            report,
            _diagnostic_output_entries(
                output_dirs,
                target_by_output_dir=target_by_output_dir,
                staged=staged,
                testlogs_dir=testlogs_dir,
            ),
        )
        allowed_payload_selections = set(config.get("allowed_payload_selections") or [])
        test_result_outputs: dict[Path, str] = {}
        empty_session_outputs: dict[Path, str] = {}
        selection_summary = _validate_outputs(
            output_dirs,
            require_json_payloads=config["require_json_payloads"],
            require_bazel_metadata=config["require_bazel_metadata"],
            forbid_full_bundle_no_match=config["forbid_full_bundle_no_match"],
            forbid_msgpack_payloads=config.get("forbid_msgpack_payloads", True),
            allowed_payload_selections=allowed_payload_selections or None,
            expected_payload_selection_by_target=config.get("expected_payload_selection_by_target", {}),
            target_by_output_dir=target_by_output_dir,
            test_result_outputs=test_result_outputs,
            empty_session_outputs=empty_session_outputs,
        )
        if freshness is not None:
            selected_labels = freshness.identified_labels.union(expected_targets).union(
                entry["label"] for entry in report["outputs"] if entry["label"])
            observed_keys = {entry["output_key"] for entry in report["outputs"]}
            ambiguous_keys = freshness.ambiguous_outputs.intersection(observed_keys).union(
                key for execution in freshness.executions if execution.identity[1] in selected_labels
                for key in execution.output_keys if key in freshness.ambiguous_outputs)
            if freshness.ambiguous_labels.intersection(selected_labels):
                _fail("BEP freshness is ambiguous: target reported as both platform-skipped and executed")
            if ambiguous_keys:
                _fail("BEP freshness has ambiguous execution provenance for " + sorted(ambiguous_keys)[0])
            if policy.strict_bep:
                proven = {(label, output_key_by_output_dir.get(path) or _local_test_output_key(path, testlogs_dir=testlogs_dir))
                          for path, label in test_result_outputs.items()}
                freshness.identified_labels.update(test_result_outputs.values())
                freshness.identified_labels.update(empty_session_outputs.values())
                error = first_bep_completeness_error(freshness.completeness_errors, freshness.identified_labels.union(expected_targets))
                if error:
                    _fail(error)
                empty = {(label, output_key_by_output_dir.get(path) or _local_test_output_key(path, testlogs_dir=testlogs_dir))
                         for path, label in empty_session_outputs.items()}
                missing, failed = classify_test_shards(freshness.executions, proven, freshness.identified_labels.union(expected_targets), empty)
                if missing:
                    invocation, label, configuration, run, shard = missing[0]
                    _fail(f"fresh shard produced no test-result evidence: {label} configuration={configuration!r} run={run} shard={shard} invocation={invocation}")
                for invocation, label, configuration, run, shard in failed:
                    _warn(f"failed shard produced no test-result evidence: {label} configuration={configuration!r} run={run} shard={shard} "
                          f"invocation={invocation}; its test process wrote no Test Optimization results")
        report["summary"]["payload_selection"] = dict(sorted(selection_summary.items()))
        _summary(
            "payload selection summary: "
            f"{_format_selection_summary(selection_summary)}"
        )
        _summary(f"OK: validated {len(output_dirs)} test output directorie(s)")
        return 0
    finally:
        if staged and staging_base is not None:
            _cleanup_staged_bep_run_roots(staged, staging_base=staging_base)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
