# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Define immutable values exchanged by the coordinator and workers.

Explicit result models replace shared counters and make aggregation deterministic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


MAX_TEST_PAYLOAD_BYTES = 4_718_592
DEFAULT_WORKERS = 8


class PayloadType(str, Enum):
    """Payload protocols supported by every uploader worker."""

    TEST = "test"
    COVERAGE = "coverage"
    TELEMETRY = "telemetry"


class FileStatus(str, Enum):
    """Terminal source-file outcomes returned to the coordinator."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class FileTask:
    """One source file owned by exactly one worker."""

    task_id: str
    source_path: Path
    display_path: str
    payload_type: PayloadType
    test_outputs_dir: Path | None = None
    output_key: str | None = None
    target_label: str | None = None
    # The strategy BEP reported for the attempt that wrote this output.
    execution_strategy: str | None = None
    # Discovery walks resolved scan roots without entering links, so the
    # source and its output directory are already real paths.
    real_paths: bool = False


@dataclass(frozen=True)
class FileResult:
    """Immutable worker result aggregated by the coordinator."""

    task_id: str
    source_path: str
    payload_type: PayloadType
    status: FileStatus
    events: int = 0
    chunks_created: int = 0
    chunks_uploaded: int = 0
    chunks_failed: int = 0
    requests_planned: int = 0
    requests_attempted: int = 0
    requests_succeeded: int = 0
    requests_failed: int = 0
    retries: int = 0
    source_deleted: bool = False
    warning_codes: tuple[str, ...] = ()
    failure_code: str | None = None
    failure_message: str | None = None
    phase_times: tuple[tuple[str, float, float], ...] = field(default=(), compare=False)
    source_bytes: int = field(default=0, compare=False)
    prepared_body_bytes: int = field(default=0, compare=False)
    test_events: int = 0
    empty_test_session: bool = False
    request_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RequestOutcome:
    """One logical test request, counted once across its source contributors."""

    request_id: str
    source_ids: tuple[str, ...]
    attempts: int
    succeeded: bool | None  # None means prepared by dry-run; nothing was sent.
    phase_times: tuple[tuple[str, float, float], ...] = field(default=(), compare=False)
    prepared_body_bytes: int = field(default=0, compare=False)

    @property
    def retries(self) -> int:
        return max(0, self.attempts - 1)


@dataclass(frozen=True)
class WorkItemOutcome:
    """Committed outcomes from one flush of a bounded source cohort."""

    results: tuple[FileResult, ...] = ()
    requests: tuple[RequestOutcome, ...] = ()
