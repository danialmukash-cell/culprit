"""Typed domain models shared by tools, hooks, the service layer and the UI."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field, WithJsonSchema, field_validator
from pydantic.json_schema import SkipJsonSchema


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------------------
# Target-project configuration (lives in the investigated repository as ``.culprit.yaml``)
# ------------------------------------------------------------------------------------------------


class ProjectConfig(BaseModel):
    """How Culprit runs experiments for a given repository.

    Any repository can be investigated by adding a ``.culprit.yaml`` at its root, for example::

        metric: f1
        higher_is_better: true
        regression_threshold: 0.03
        experiment_command: "python -m churn.train --config {config} --out {out}"
        test_command: "python -m pytest -q"
        metrics_history: "nightly/metrics_history.json"
        default_config: smoke
        nightly_config: full
    """

    metric: str = "f1"
    higher_is_better: bool = True
    regression_threshold: float = Field(0.03, description="Absolute drop that counts as a regression")
    experiment_command: str = Field(..., description="Shell command; {config} and {out} are substituted")
    test_command: str | None = Field(None, description="Shell command that runs the project's tests")
    metrics_history: str = Field(
        "nightly/metrics_history.json", description="Path (relative to repo) of the metric store"
    )
    default_config: str = "smoke"
    nightly_config: str | None = Field(
        None, description="Config the nightly job uses (culprit record-nightly)"
    )
    experiment_timeout_s: int = 600
    main_branch: str = "main"


# ------------------------------------------------------------------------------------------------
# Metrics & experiments
# ------------------------------------------------------------------------------------------------


class MetricRun(BaseModel):
    """One recorded evaluation run (e.g. a nightly job) from the metric store."""

    run_id: str
    timestamp: str
    commit: str
    branch: str = "main"
    config: str = "full"
    metrics: dict[str, float]
    status: Literal["success", "failed"] = "success"


class RegressionWindow(BaseModel):
    metric: str
    last_good_run: MetricRun
    first_bad_run: MetricRun
    baseline_value: float
    regressed_value: float
    delta: float


class ExperimentResult(BaseModel):
    ref: str
    sha: str
    config: str
    status: Literal["ok", "failed"]
    metrics: dict[str, float] = Field(default_factory=dict)
    duration_s: float = 0.0
    cached: bool = False
    note: str = ""
    stderr_tail: str = ""
    diverged: bool = False  # the run finished, but the tracked metric is NaN or infinite
    tree: str | None = None  # on the fix branch: the git tree that was measured. None in older records
    started_at: str = Field(default_factory=utcnow_iso)

    @field_validator("metrics", mode="before")
    @classmethod
    def _drop_null_metrics(cls, value: Any) -> Any:
        # Older run.json files hold null where the experiment reported NaN or infinity.
        if isinstance(value, dict):
            return {k: v for k, v in value.items() if v is not None}
        return value


class TestRun(BaseModel):
    """The last run of the project's tests on the fix branch."""

    __test__ = False  # not a pytest class

    passed: bool
    tree: str  # the git tree that was tested


# ------------------------------------------------------------------------------------------------
# Final structured output of an investigation
# ------------------------------------------------------------------------------------------------


def _finite_or_none(value: float | None) -> float | None:
    return value if value is None or math.isfinite(value) else None


# JSON has no NaN: a report that held one would be saved as null and could not be read back.
FiniteOrNone = Annotated[float | None, AfterValidator(_finite_or_none)]
# The schema for the model says "NaN" and not null: Strands makes every nullable field optional.
MeasuredValue = Annotated[
    FiniteOrNone, WithJsonSchema({"anyOf": [{"type": "number"}, {"type": "string", "enum": ["NaN"]}]})
]


class EvidenceItem(BaseModel):
    ref: str = Field(..., description="Commit sha (short) or branch the evidence refers to")
    metric_value: MeasuredValue = Field(
        ...,
        description="Value of the tracked metric measured for this ref; NaN if it was not a finite number",
    )
    verdict: Literal["good", "bad", "fixed", "unclear"]
    config: SkipJsonSchema[str] = ""


class Recovery(BaseModel):
    """The experiment that shows that the fix works, and what it was compared with (all with one config)."""

    value: float
    config: str
    without_fix: FiniteOrNone = None  # None: the code did not run without the fix, or gave no finite number
    good: FiniteOrNone = None  # None: not known

    def __str__(self) -> str:
        """What to print after the value. Nightly runs may use another config, so it needs its own yardstick."""
        without = "failed" if self.without_fix is None else self.without_fix
        good = "" if self.good is None else f", {self.good} at the good commit"
        return f"with config `{self.config}` ({without} without the fix{good})"


class IncidentReport(BaseModel):
    """Structured post-mortem produced at the end of every investigation.

    The model drafts it; ``culprit.evidence.settle_report`` then replaces what the run has recorded.
    """

    title: str = Field(
        ..., description="One-line headline, e.g. 'F1 regression caused by categorical encoding refactor'"
    )
    metric: str
    baseline_value: MeasuredValue = Field(..., description="Metric value before the regression")
    regressed_value: MeasuredValue = Field(
        ..., description="Metric value after the regression; NaN if it was not a finite number"
    )
    recovered_value: FiniteOrNone = Field(
        None, description="Metric value measured on the fix branch, if a fix was verified"
    )
    culprit_commit: str | None = Field(
        None,
        description="Short sha of the commit that introduced the regression; null unless you measured that "
        "commit and its parent and the metric got worse between them",
    )
    culprit_subject: str | None = Field(None, description="Commit subject line of the culprit")
    root_cause: str = Field(..., description="2-4 sentence explanation of the mechanism of the regression")
    evidence: list[EvidenceItem] = Field(
        default_factory=list, description="Experiments that support the conclusion"
    )
    fix_summary: str = Field(..., description="What the fix changes and why it is safe")
    files_changed: list[str] = Field(default_factory=list)
    guard_test: str | None = Field(
        None, description="Path of the regression test added to prevent recurrence"
    )
    pull_request: str | None = Field(None, description="URL or local path of the pull request")
    confidence: Literal["high", "medium", "low"]
    follow_ups: list[str] = Field(
        default_factory=list, description="Recommended follow-up actions for the team"
    )
    # Filled in by the code, so the model does not get to see them.
    not_proven: SkipJsonSchema[list[str]] = Field(default_factory=list)
    recovery: SkipJsonSchema[Recovery | None] = None


# ------------------------------------------------------------------------------------------------
# Run bookkeeping
# ------------------------------------------------------------------------------------------------


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_HUMAN = "awaiting_human"
    REPORTING = "reporting"
    COMPLETED = "completed"
    FAILED = "failed"


class PendingInterrupt(BaseModel):
    id: str
    name: str
    reason: Any = None


class RecordedRegression(BaseModel):
    """The good->bad step that the metric history shows."""

    last_good_commit: str
    first_bad_commit: str
    baseline_value: FiniteOrNone
    regressed_value: FiniteOrNone


class RunRecord(BaseModel):
    """Persisted state of one investigation (``runs/<run_id>/run.json``)."""

    run_id: str
    repo_path: str
    metric: str
    status: RunStatus = RunStatus.QUEUED
    created_at: str = Field(default_factory=utcnow_iso)
    updated_at: str = Field(default_factory=utcnow_iso)
    model: str = ""
    auto_approve: bool = False
    task: str = ""
    warnings: list[str] = Field(default_factory=list)
    regression: RecordedRegression | None = None
    experiments: list[ExperimentResult] = Field(default_factory=list)
    fix_branch: str | None = None
    fix_worktree: str | None = None
    base_branch: str | None = None  # what the fix branch was created from
    base_sha: str | None = None
    fix_tree: str | None = None  # the files of the fix (a git tree): base_sha plus the recorded edits
    fix_head: str | None = None  # the commit that this run left the fix branch at
    fix_tests: TestRun | None = None
    pending_interrupts: list[PendingInterrupt] = Field(default_factory=list)
    human_responses: list[dict[str, Any]] = Field(default_factory=list)
    report: IncidentReport | None = None
    summary: str | None = None
    error: str | None = None
    pull_request: dict[str, Any] | None = None
    notifications: list[dict[str, Any]] = Field(default_factory=list)
    tool_calls: int = 0
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class TraceEvent(BaseModel):
    """One line of ``events.jsonl`` — what the UI timeline renders."""

    seq: int
    ts: str = Field(default_factory=utcnow_iso)
    kind: str  # status | thought | tool_start | tool_end | experiment | interrupt | resumed | report | error | metrics
    data: dict[str, Any] = Field(default_factory=dict)
