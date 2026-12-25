"""Per-investigation context shared by tools, hooks and the service layer."""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from culprit import gitutil
from culprit.adapters.github import PullRequestClient
from culprit.adapters.metric_store import MetricStore, detect_regression
from culprit.adapters.slack import Notifier
from culprit.models import (
    MetricRun,
    ProjectConfig,
    RecordedRegression,
    RegressionWindow,
    RunRecord,
    TraceEvent,
    utcnow_iso,
)
from culprit.settings import Settings

EmitFn = Callable[[str, dict[str, Any]], TraceEvent]


def load_project_config(repo: Path, overrides: dict[str, Any] | None = None) -> ProjectConfig:
    """Read ``.culprit.yaml`` from the repository root (with optional CLI overrides)."""
    cfg_path = repo / ".culprit.yaml"
    data: dict[str, Any] = {}
    if cfg_path.exists():
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    data.update({k: v for k, v in (overrides or {}).items() if v is not None})
    if "experiment_command" not in data:
        raise ValueError(
            f"{cfg_path} not found or missing 'experiment_command'. Add a .culprit.yaml to the repository "
            "(see README) or pass --experiment-command."
        )
    return ProjectConfig.model_validate(data)


@dataclass
class InvestigationContext:
    """Everything a tool needs to act on one run.

    The context also owns the run's *event log*: tools and hooks call :meth:`emit` and the service/UI
    consume the resulting :class:`TraceEvent` stream (persisted to ``events.jsonl``).
    """

    record: RunRecord
    repo: Path
    run_dir: Path
    project: ProjectConfig
    settings: Settings
    metric_store: MetricStore
    pr_client: PullRequestClient
    notifier: Notifier
    listeners: list[Callable[[TraceEvent], None]] = field(default_factory=list)
    _seq: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        events_path = self.run_dir / "events.jsonl"
        if events_path.exists():
            with events_path.open("rb") as fh:
                self._seq = sum(1 for _ in fh)
        self._adopt_older_fix()

    # -- event log ------------------------------------------------------------------------------
    def emit(self, kind: str, data: dict[str, Any] | None = None) -> TraceEvent:
        with self._lock:
            self._seq += 1
            event = TraceEvent(seq=self._seq, kind=kind, data=data or {})
            with (self.run_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(event.model_dump_json() + "\n")
        for listener in list(self.listeners):
            try:
                listener(event)
            except Exception:  # listeners must never break the agent
                pass
        return event

    def save(self) -> None:
        """Persist the run record atomically."""
        self.record.updated_at = utcnow_iso()
        tmp = self.run_dir / f"run.json.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(self.record.model_dump_json(indent=2), encoding="utf-8")
        # Windows can briefly deny atomic replacement while the dashboard reads the file.
        # Preserve atomic writes; retry only sharing/access errors, with a bounded wait.
        for attempt in range(10):
            try:
                tmp.replace(self.run_dir / "run.json")
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))

    # -- paths ------------------------------------------------------------------------------------
    @property
    def worktrees_dir(self) -> Path:
        return self.run_dir / "worktrees"

    @property
    def fix_worktree(self) -> Path | None:
        """The checkout of the fix branch, if it is one: in any other folder git finds the repository around it."""
        path = Path(self.record.fix_worktree) if self.record.fix_worktree else None
        return path if path and (path / ".git").exists() else None

    # -- metric history ---------------------------------------------------------------------------
    def read_history(self) -> tuple[list[MetricRun], RegressionWindow | None]:
        """The recorded evaluations and the regression that they show, which is kept in the run record."""
        project = self.project
        runs = self.metric_store.list_runs(branch=project.main_branch)
        window = detect_regression(
            runs, project.metric, project.higher_is_better, project.regression_threshold
        )
        if window:
            self.record.regression = RecordedRegression(
                last_good_commit=window.last_good_run.commit,
                first_bad_commit=window.first_bad_run.commit,
                baseline_value=window.baseline_value,
                regressed_value=window.regressed_value,
            )
            self.save()
        return runs, window

    # -- the fix ----------------------------------------------------------------------------------
    def _adopt_older_fix(self) -> None:
        """Runs of older versions kept the fix only as files in the worktree. Record it, so that it is not lost."""
        record, wt = self.record, self.fix_worktree
        if record.fix_tree or not record.fix_branch or wt is None:
            return
        record.fix_head = gitutil.run_git(wt, "rev-parse", "HEAD")
        fork = gitutil.run_git(wt, "merge-base", "HEAD", record.base_branch or "HEAD", check=False)
        record.base_sha = fork or record.fix_head  # the base branch can have been renamed since
        gitutil.run_git(wt, "add", "-A")
        record.fix_tree = gitutil.run_git(wt, "write-tree")

    def fix_branch_moved(self) -> bool:
        """Did somebody else commit to the fix branch, or move it?"""
        ref = f"refs/heads/{self.record.fix_branch}"
        now = gitutil.run_git(self.repo, "rev-parse", "--verify", "--quiet", ref, check=False)
        return now != self.record.fix_head

    def commit_fix(self, message: str) -> None:
        """Commit the recorded edits, and nothing else, to the fix branch."""
        record, wt = self.record, self.fix_worktree
        if wt is None or record.fix_tree is None:
            raise gitutil.GitError("the worktree of the fix is gone")
        if self.fix_branch_moved():
            raise gitutil.GitError(f"{record.fix_branch} was changed outside this run")
        if not gitutil.changed_paths(wt, "HEAD", record.fix_tree):
            return
        try:
            record.fix_head = gitutil.commit_tree(wt, record.fix_tree, message)
            self.save()
        except gitutil.GitError as exc:
            if changed := self._adopt_hook_changes():
                raise gitutil.GitError(
                    f"a git hook of the repository changed {', '.join(changed)}. The fix now holds the version of "
                    "the hook: measure it, run the tests, and try again."
                ) from exc
            raise

    def _adopt_hook_changes(self) -> list[str]:
        """Take over what a commit hook made of the fix, for example a formatter. It is not measured yet."""
        record, wt = self.record, self.fix_worktree
        assert wt is not None and record.fix_tree is not None
        # Some hooks stage what they correct, others leave that to the user and fail.
        for _, path in gitutil.changed_paths(wt, "HEAD", record.fix_tree):
            if (wt / path).exists():
                gitutil.run_git(wt, "--literal-pathspecs", "add", "-f", "--", path)
        before, record.fix_tree = record.fix_tree, gitutil.run_git(wt, "write-tree")
        self.save()
        return [path for _, path in gitutil.changed_paths(wt, before, record.fix_tree)]

    def metrics_history_path(self) -> Path:
        p = Path(self.project.metrics_history)
        return p if p.is_absolute() else (self.repo / p)

    def trace(self, entry: dict[str, Any]) -> None:
        """Append a raw trace line (model/tool lifecycle) to ``trace.jsonl``."""
        entry = {"ts": utcnow_iso(), **entry}
        with (self.run_dir / "trace.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
