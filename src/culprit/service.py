"""Run lifecycle: create, execute, pause for humans, resume, report.

The :class:`RunManager` is the single entry point used by the CLI, the web API and the AgentCore
entrypoint. Runs are persisted under ``runs/<run_id>/`` (record, event log, trace, Strands session,
worktrees), so a run can be resumed from another process — the approval can happen hours later.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Callable, Iterator

from strands.types.tools import AgentTool

from culprit import gitutil
from culprit.adapters.github import select_pull_request_client
from culprit.adapters.metric_store import JsonMetricStore
from culprit.adapters.slack import select_notifier
from culprit.agents.investigator import build_agent
from culprit.agents.prompts import KICKOFF_PROMPT, REPORT_PROMPT
from culprit.context import InvestigationContext, load_project_config
from culprit.evidence import opened_pull_request, settle_report
from culprit.models import (
    IncidentReport,
    PendingInterrupt,
    ProjectConfig,
    RunRecord,
    RunStatus,
    TraceEvent,
    utcnow_iso,
)
from culprit.settings import Settings, get_settings
from culprit.tools.investigation import InvestigationTools

log = logging.getLogger(__name__)

TURN_MARGIN = 5  # model calls allowed beyond the tool-call cap: enough to wrap up or to write the report


class RunNotFound(KeyError):
    pass


def _retry(action: Callable[[], Any]) -> Any:
    """Windows briefly denies access to a file while it is being replaced, and replacing one that is read."""
    for attempt in range(10):
        try:
            return action()
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.02 * (attempt + 1))


def _read(path: Path) -> str:
    # Older versions wrote the platform encoding; a few wrong characters are better than an unreadable run.
    return _retry(lambda: path.read_text(encoding="utf-8", errors="replace"))


class _EventBus:
    """Fan-out of TraceEvents for one run to any number of live subscribers (SSE, CLI)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._events: list[TraceEvent] = []
        self.closed = False

    def publish(self, event: TraceEvent) -> None:
        with self._cond:
            self._events.append(event)
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()

    def iter_from(self, seq: int, timeout: float = 15.0) -> Iterator[TraceEvent | None]:
        """Yield events with ``seq`` greater than the given one; yields ``None`` on timeout (keep-alive)."""
        while True:
            with self._cond:
                pending = [e for e in self._events if e.seq > seq]
                if not pending:
                    if self.closed:
                        return
                    self._cond.wait(timeout)
                    pending = [e for e in self._events if e.seq > seq]
                    if not pending:
                        yield None
                        continue
            for event in pending:
                seq = event.seq
                yield event


class RunManager:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        # Absolute: git commands run with cwd=<repo>, so relative paths would resolve against the repo.
        self.runs_dir = Path(self.settings.runs_dir).expanduser().resolve()
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._buses: dict[str, _EventBus] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self._named_locks: dict[str, threading.Lock] = {}

    def _named_lock(self, name: str) -> threading.Lock:
        """One lock per run id or clone directory. ``_lock`` only guards the dictionaries of this object."""
        with self._lock:
            return self._named_locks.setdefault(name, threading.Lock())

    def recover_stale_runs(self) -> list[str]:
        """Mark runs that were executing when a previous process died as failed (they cannot be resumed).

        A run that is ``running``/``reporting`` on disk but has no thread in this process was interrupted
        by a restart; leaving it "running" forever would confuse the UI and its SSE subscribers. Only a
        long-lived server may call this, at startup: to any other process, live runs look the same.
        """
        recovered: list[str] = []
        for record in self.list_runs():
            if record.status in (RunStatus.RUNNING, RunStatus.REPORTING) and not self.is_active(
                record.run_id
            ):
                record.status = RunStatus.FAILED
                record.error = (
                    "the Culprit process exited while this run was executing; start a new investigation"
                )
                record.updated_at = utcnow_iso()
                self._write_record(record)
                recovered.append(record.run_id)
        return recovered

    # -- persistence ---------------------------------------------------------------------------------------
    def _run_dir(self, run_id: str) -> Path:
        # Run ids arrive from URLs and payloads: no separators, drive letters or "..".
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", run_id):
            raise RunNotFound(run_id)
        return self.runs_dir / run_id

    def run_file(self, run_id: str, name: str) -> str | None:
        """Text of a file in the run's directory, or None when the run has not produced it."""
        path = self._run_dir(run_id) / name
        return _read(path) if path.exists() else None

    def _write_record(self, record: RunRecord) -> None:
        path = self._run_dir(record.run_id) / "run.json"
        tmp = path.with_name(f"run.json.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(record.model_dump_json(indent=2), encoding="utf-8")
        _retry(lambda: tmp.replace(path))

    def get(self, run_id: str) -> RunRecord:
        text = self.run_file(run_id, "run.json")
        if text is None:
            raise RunNotFound(run_id)
        return RunRecord.model_validate_json(text)

    def list_runs(self) -> list[RunRecord]:
        records = []
        for path in self.runs_dir.glob("*/run.json"):
            try:
                records.append(RunRecord.model_validate_json(_read(path)))
            except Exception as exc:  # corrupt / partial run dirs must not break listing
                log.warning("skipping unreadable run %s: %s", path.parent.name, exc)
        return sorted(records, key=lambda r: r.created_at, reverse=True)

    def events(self, run_id: str, after_seq: int = 0) -> list[TraceEvent]:
        path = self._run_dir(run_id) / "events.jsonl"
        if not path.exists():
            return []
        out = []
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.strip():
                    event = TraceEvent.model_validate_json(line)
                    if event.seq > after_seq:
                        out.append(event)
        return out

    def report_markdown(self, run_id: str) -> str | None:
        return self.run_file(run_id, "report.md")

    def is_active(self, run_id: str) -> bool:
        thread = self._threads.get(run_id)
        return bool(thread and thread.is_alive())

    def active_run_on(self, repo: Path) -> str | None:
        """Id of a run that is executing against ``repo`` in this process, if any."""
        repo = repo.resolve()
        for run_id in list(self._threads):
            if self.is_active(run_id) and Path(self.get(run_id).repo_path) == repo:
                return run_id
        return None

    def _bus(self, run_id: str) -> _EventBus:
        with self._lock:
            bus = self._buses.get(run_id)
            if bus is None:
                bus = _EventBus()
                self._buses[run_id] = bus
            return bus

    def subscribe(
        self, run_id: str, after_seq: int = 0, timeout: float = 15.0
    ) -> Iterator[TraceEvent | None]:
        """Replay persisted events, then stream live ones while the run is active."""
        # Take the bus before reading the file: the run may finish, and drop its bus, during the replay.
        with self._lock:
            bus = self._buses.get(run_id) if self.is_active(run_id) else None
        last = after_seq
        for event in self.events(run_id, after_seq):
            last = event.seq
            yield event
        if bus is None:  # nothing more will ever be published for this run
            return
        yield from bus.iter_from(last, timeout=timeout)

    # -- creation --------------------------------------------------------------------------------------------
    def create_run(
        self,
        repo: str | Path,
        metric: str | None = None,
        task: str = "",
        project_overrides: dict[str, Any] | None = None,
        run_id: str | None = None,
        auto_approve: bool | None = None,
    ) -> RunRecord:
        repo_path = self._materialize_repo(repo)
        overrides = dict(project_overrides or {})
        if metric:
            overrides["metric"] = metric
        project = load_project_config(repo_path, overrides)
        run_id = run_id or time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)
        record = RunRecord(
            run_id=run_id,
            repo_path=str(repo_path),
            metric=project.metric,
            status=RunStatus.QUEUED,
            model=self.settings.describe_model(),
            auto_approve=self.settings.auto_approve if auto_approve is None else auto_approve,
            task=task,
            warnings=self._repo_warnings(repo_path, project),
        )
        # Without the defaults: whether main_branch was configured matters for resolve_base_branch.
        (run_dir / "project.json").write_text(
            project.model_dump_json(indent=2, exclude_unset=True), encoding="utf-8"
        )
        self._write_record(record)
        return record

    def _repo_warnings(self, repo: Path, project: ProjectConfig) -> list[str]:
        main_branch = project.main_branch
        """Non-fatal observations about the target repository, surfaced to the human and the agent."""
        warnings: list[str] = []
        try:
            if gitutil.run_git(repo, "status", "--porcelain", "--untracked-files=no").strip():
                warnings.append(
                    "The repository's working tree has uncommitted changes. Culprit only investigates committed "
                    "history in isolated worktrees and never touches the main working tree; uncommitted changes "
                    "are not part of any experiment."
                )
        except gitutil.GitError:
            pass
        try:
            base = gitutil.resolve_base_branch(repo, main_branch, "main_branch" in project.model_fields_set)
        except gitutil.GitError:  # no commits yet
            base = "HEAD"
        if base == f"origin/{main_branch}":
            if repo.parent != self._clones_dir:  # those have just been fetched
                warnings.append(
                    f"There is no local branch '{main_branch}'; the fix branch will be created from '{base}' as of "
                    "the last fetch (run `git fetch --prune` if the branch was renamed or is out of date)."
                )
        elif base != main_branch:
            warnings.append(
                f"Branch '{main_branch}' does not exist; the fix branch will be created from '{base}' instead."
            )
        return warnings

    @property
    def _clones_dir(self) -> Path:
        return (self.runs_dir / "_repos").resolve()

    def _materialize_repo(self, repo: str | Path) -> Path:
        """Accept a local path or a git URL (cloned under runs/_repos)."""
        text = str(repo)
        if text.startswith(("http://", "https://", "git@", "ssh://")):
            return self._clone(text)
        path = Path(text).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"repository path does not exist: {path}")
        if not gitutil.is_repo(path):
            raise ValueError(f"{path} is not a git repository")
        return path

    def _clone(self, url: str) -> Path:
        """Clone ``url``, or bring an earlier clone up to date unless a run is using it."""
        public_url = gitutil.redact(url)
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", public_url.rstrip("/").split("/")[-1].removesuffix(".git"))
        digest = hashlib.sha1(public_url.encode()).hexdigest()[:10]
        dest = self._clones_dir / f"{name}-{digest}"
        try:
            with self._named_lock(str(dest)):
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    partial = dest.with_name(f"{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
                    try:
                        gitutil.run_git(self.runs_dir, "clone", "--quiet", url, str(partial), timeout=600)
                        _retry(lambda: partial.replace(dest))
                    finally:
                        shutil.rmtree(partial, ignore_errors=True)
                elif self.active_run_on(dest) is None:
                    self._update_clone(dest, url)
        except gitutil.GitError as exc:
            # A timeout quotes the command, password included.
            raise gitutil.GitError(gitutil.redact(str(exc))) from None
        return dest

    @staticmethod
    def _update_clone(clone: Path, url: str) -> None:
        default = ("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
        former = gitutil.run_git(clone, *default, check=False).removeprefix("origin/")
        gitutil.run_git(clone, "remote", "set-url", "origin", url)
        gitutil.run_git(clone, "fetch", "--quiet", "--prune", "origin", timeout=600)
        try:
            gitutil.run_git(clone, "remote", "set-head", "origin", "--auto")
        except gitutil.GitError:  # an empty repository or a detached HEAD: no branch to follow
            return
        head = gitutil.run_git(clone, *default)
        branch = head.removeprefix("origin/")
        gitutil.run_git(clone, "checkout", "--quiet", "--force", "-B", branch, head)
        if former and former != branch:  # renamed upstream: the old copy would pass for the base of a fix
            gitutil.run_git(clone, "branch", "-D", former, check=False)

    # -- context ---------------------------------------------------------------------------------------------
    def _context(self, record: RunRecord) -> InvestigationContext:
        run_dir = self._run_dir(record.run_id)
        project = ProjectConfig.model_validate_json(_read(run_dir / "project.json"))
        repo = Path(record.repo_path)
        ctx = InvestigationContext(
            record=record,
            repo=repo,
            run_dir=run_dir,
            project=project,
            settings=replace(self.settings, auto_approve=record.auto_approve),
            metric_store=JsonMetricStore(
                project.metrics_history
                if Path(project.metrics_history).is_absolute()
                else repo / project.metrics_history
            ),
            pr_client=select_pull_request_client(
                repo,
                run_dir,
                self.settings.github_token,
                self.settings.github_repo,
                self.settings.github_api_url,
            ),
            notifier=select_notifier(run_dir, self.settings.slack_webhook_url),
        )
        bus = self._bus(record.run_id)
        ctx.listeners.append(bus.publish)
        return ctx

    # -- execution ---------------------------------------------------------------------------------------------
    def start(self, run_id: str, background: bool = True) -> RunRecord:
        """Start a queued run, or start a failed one again (it continues its saved conversation)."""

        def kickoff(record: RunRecord) -> str:
            if record.status not in (RunStatus.QUEUED, RunStatus.FAILED):
                raise ValueError(f"run {run_id} is {record.status.value}; only queued runs can be started")
            task = record.task or ""
            if record.warnings:
                task = (task + "\n" if task else "") + "Notes: " + " ".join(record.warnings)
            return KICKOFF_PROMPT.format(metric=record.metric, repo=record.repo_path, task=task)

        return self._launch(run_id, kickoff, background)

    def preflight(self) -> None:
        """Fail fast — before any agent work — when the configuration cannot possibly work.

        There is deliberately no fallback to the offline policy: a run either uses the provider that was
        configured or does not start.
        """
        # A misspelled name would silently remove the approval gate.
        known = {t.tool_name for t in vars(InvestigationTools).values() if isinstance(t, AgentTool)}
        unknown = [name for name in self.settings.approval_tools if name not in known]
        if unknown:
            raise RuntimeError(
                f"CULPRIT_APPROVAL_TOOLS names unknown tools: {', '.join(map(repr, unknown))} "
                f"(known: {', '.join(sorted(known))}; use ' , ' to require no approval)"
            )
        provider = self.settings.model_provider
        if provider == "bedrock":
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("boto3 is required for the bedrock provider (pip install boto3)") from exc
            from botocore.exceptions import BotoCoreError

            session = boto3.Session(region_name=self.settings.aws_region)
            try:
                credentials = session.get_credentials()
            except BotoCoreError as exc:
                raise RuntimeError(f"AWS credentials could not be resolved: {exc}") from exc
            if credentials is None:
                raise RuntimeError(
                    "no AWS credentials found for CULPRIT_MODEL_PROVIDER=bedrock (configure AWS_PROFILE / "
                    "AWS_ACCESS_KEY_ID+AWS_SECRET_ACCESS_KEY / an instance role, then run `culprit doctor`; "
                    "--offline runs the churn demo without a model)"
                )
            if not session.region_name:
                raise RuntimeError("no AWS region configured (set AWS_REGION, e.g. us-west-2)")
        elif provider in ("anthropic", "openai"):
            key = f"{provider.upper()}_API_KEY"
            if not os.getenv(key):
                raise RuntimeError(f"{key} is not set for CULPRIT_MODEL_PROVIDER={provider}")
            if find_spec(provider) is None:
                raise RuntimeError(
                    f"the {provider} package is required for CULPRIT_MODEL_PROVIDER={provider} "
                    f"(pip install 'strands-agents[{provider}]')"
                )
        elif provider != "scripted":
            raise RuntimeError(f"unknown CULPRIT_MODEL_PROVIDER '{provider}'")

    def respond(self, run_id: str, response: Any, background: bool = True) -> RunRecord:
        """Answer the pending interrupt(s) (approval decision or free-text answer) and resume."""

        def answers(record: RunRecord) -> list[dict[str, Any]]:
            if record.status != RunStatus.AWAITING_HUMAN or not record.pending_interrupts:
                raise ValueError(f"run {run_id} is not waiting for a human (status={record.status.value})")
            return [
                {"interruptResponse": {"interruptId": intr.id, "response": response}}
                for intr in record.pending_interrupts
            ]

        return self._launch(run_id, answers, background)

    def _launch(self, run_id: str, agent_input: Callable[[RunRecord], Any], background: bool) -> RunRecord:
        """Mark the run as running and execute it.

        ``agent_input`` checks the record and builds the prompt from it. It runs under the run's lock, like
        everything up to the saved status, so that only one of two simultaneous callers gets through.
        """
        with self._named_lock(run_id):
            record = self.get(run_id)
            prompt = agent_input(record)
            if self.is_active(run_id):
                raise ValueError(f"run {run_id} is already executing")
            self.preflight()
            if record.model != self.settings.describe_model():
                log.warning(
                    "run %s was started with %s and continues with %s",
                    run_id,
                    record.model,
                    self.settings.describe_model(),
                )
            pending, record.pending_interrupts = record.pending_interrupts, []
            record.status = RunStatus.RUNNING
            record.error = None
            ctx = self._context(record)
            ctx.save()
            ctx.emit("status", {"status": record.status.value})
            if background:
                thread = threading.Thread(
                    target=self._execute, args=(ctx, prompt, pending), name=f"culprit-{run_id}", daemon=True
                )
                self._threads[run_id] = thread
                thread.start()
                return record
        self._execute(ctx, prompt, pending)
        return self.get(run_id)

    @staticmethod
    def _pause(ctx: InvestigationContext, interrupts: list[PendingInterrupt]) -> None:
        record = ctx.record
        record.status = RunStatus.AWAITING_HUMAN
        record.pending_interrupts = interrupts
        ctx.save()
        ctx.emit(
            "interrupt",
            {"interrupts": [p.model_dump() for p in interrupts], "status": record.status.value},
        )

    def _execute(self, ctx: InvestigationContext, agent_input: Any, answered: list[PendingInterrupt]) -> None:
        """Run the agent to the next stop. ``answered`` are the interrupts that ``agent_input`` responds to."""
        record = ctx.record
        bus = self._bus(record.run_id)
        kinds: set[str] = set()
        ctx.listeners.append(lambda event: kinds.add(event.kind))
        tokens_before = (record.input_tokens, record.output_tokens)
        max_turns = max(0, ctx.settings.max_tool_calls) + TURN_MARGIN
        try:
            if record.regression is None:
                try:
                    ctx.read_history()  # what counts as recovered does not depend on whether the model reads it
                except Exception as exc:  # there is no history, or it is broken: the tool tells the model
                    log.debug("run %s: no metric history: %s", record.run_id, exc)
            agent = build_agent(ctx)
            result = agent(agent_input, limits={"turns": max_turns})
            self._record_usage(ctx, result, tokens_before)

            if result.stop_reason == "interrupt":
                self._pause(
                    ctx,
                    [
                        PendingInterrupt(id=i.id, name=i.name, reason=i.reason)
                        for i in result.interrupts or []
                    ],
                )
                return

            if result.stop_reason == "max_tokens":
                raise RuntimeError(
                    "the model hit its output token limit mid-investigation (stop_reason=max_tokens); "
                    "raise CULPRIT_MODEL_MAX_TOKENS or use a model with a larger output window"
                )
            if result.stop_reason not in ("end_turn", "stop_sequence", "limit_turns"):
                raise RuntimeError(f"agent stopped unexpectedly: {result.stop_reason}")

            record.summary = str(result).strip()
            if result.stop_reason == "limit_turns":  # the last message is a tool result, not a conclusion
                record.summary = f"Stopped at the limit of {max_turns} model calls, without a conclusion."
            record.status = RunStatus.REPORTING
            ctx.save()
            ctx.emit("status", {"status": record.status.value})

            report: IncidentReport | None = None
            last_error = ""
            for attempt in range(2):  # a malformed structured output gets exactly one retry
                prompt = (
                    REPORT_PROMPT
                    if attempt == 0
                    else (
                        REPORT_PROMPT
                        + "\nYour previous attempt did not produce a valid IncidentReport ("
                        + last_error[:300]
                        + "). Call the IncidentReport tool with all required fields."
                    )
                )
                try:
                    report_result = agent(
                        prompt, structured_output_model=IncidentReport, limits={"turns": TURN_MARGIN}
                    )
                    self._record_usage(ctx, report_result, tokens_before)
                    candidate = report_result.structured_output
                    if isinstance(candidate, IncidentReport):
                        report = candidate
                        break
                    last_error = f"stop_reason={report_result.stop_reason}, no structured output"
                except Exception as exc:  # pydantic validation or provider errors
                    last_error = f"{type(exc).__name__}: {exc}"
                    ctx.emit("report_retry", {"attempt": attempt + 1, "error": last_error[:300]})
            if report is None:
                raise RuntimeError(
                    f"the model did not return a valid structured IncidentReport ({last_error})"
                )
            record.report = report = settle_report(ctx, report)
            record.status = RunStatus.COMPLETED
            (ctx.run_dir / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
            (ctx.run_dir / "report.md").write_text(render_report_markdown(record), encoding="utf-8")
            ctx.save()
            ctx.emit("report", {"report": report.model_dump(), "summary": record.summary})
            ctx.emit("status", {"status": record.status.value})
        except Exception as exc:  # surface failures to the UI instead of dying silently
            log.exception("run %s failed", record.run_id)
            record.error = f"{type(exc).__name__}: {exc}"
            if answered and not kinds & {"decision", "answer"}:  # nothing has acted on the answer: ask again
                ctx.emit("error", {"error": record.error})
                self._pause(ctx, answered)
                return
            record.status = RunStatus.FAILED
            ctx.save()
            ctx.emit("error", {"error": record.error})
            ctx.emit("status", {"status": record.status.value})
        finally:
            self._cleanup_worktrees(ctx)
            bus.close()
            with self._lock:
                self._buses.pop(record.run_id, None)

    @staticmethod
    def _record_usage(ctx: InvestigationContext, result: Any, before: tuple[int, int]) -> None:
        try:
            usage = result.metrics.accumulated_usage  # a running total for the agent, not for one call
            ctx.record.input_tokens = before[0] + int(usage.get("inputTokens", 0))
            ctx.record.output_tokens = before[1] + int(usage.get("outputTokens", 0))
        except Exception:
            pass

    @staticmethod
    def _cleanup_worktrees(ctx: InvestigationContext) -> None:
        """Remove detached experiment worktrees (the fix worktree is kept so the branch stays reviewable)."""
        if ctx.record.status not in (RunStatus.COMPLETED, RunStatus.FAILED):
            return
        fix = ctx.fix_worktree
        if fix and fix.exists() and opened_pull_request(ctx) is None:
            for _ in range(2):  # a commit hook that corrects the files lets them pass the second time
                try:
                    ctx.commit_fix("culprit: proposed fix (no pull request)")
                    break
                except (gitutil.GitError, OSError) as exc:
                    log.warning("run %s: the proposed fix is not committed: %s", ctx.record.run_id, exc)
        if ctx.worktrees_dir.exists():
            for wt in ctx.worktrees_dir.iterdir():
                gitutil.remove_worktree(ctx.repo, wt)
            shutil.rmtree(ctx.worktrees_dir, ignore_errors=True)
        gitutil.prune_worktrees(ctx.repo)

    # -- convenience -----------------------------------------------------------------------------------------
    def wait(self, run_id: str, timeout: float | None = None) -> RunRecord:
        thread = self._threads.get(run_id)
        if thread:
            thread.join(timeout)
        return self.get(run_id)

    def run_to_completion(
        self,
        run_id: str,
        decide: Callable[[list[PendingInterrupt]], Any],
    ) -> RunRecord:
        """Drive a run synchronously, calling ``decide`` for every human interrupt (used by the CLI/tests)."""
        record = self.start(run_id, background=False)
        while record.status == RunStatus.AWAITING_HUMAN and record.error is None:
            record = self.respond(run_id, decide(record.pending_interrupts), background=False)
        return record


def render_report_markdown(record: RunRecord) -> str:
    report = record.report
    if report is None:
        return f"# Culprit run {record.run_id}\n\nNo report (status: {record.status.value})."

    def shown(value: float | None) -> str:
        return "n/a" if value is None else str(value)

    rows = "\n".join(
        f"| `{e.ref}` | {e.config} | {shown(e.metric_value)} | {e.verdict} |" for e in report.evidence
    )
    culprit = (
        f"`{report.culprit_commit}` — {report.culprit_subject}" if report.culprit_commit else "not proven"
    )
    gaps = "".join(f"- {reason}\n" for reason in report.not_proven)
    gaps = f"## Not proven\n\n{gaps}\n" if gaps else ""
    failed = (record.pull_request or {}).get("error")
    pr = report.pull_request or ("not opened" + (f": {failed}" if failed else "")).replace("\n", " ")
    window = record.regression
    from_history = window and (window.baseline_value, window.regressed_value) == (
        report.baseline_value,
        report.regressed_value,
    )
    source = " (metric history)" if from_history else ""  # often measured with another config
    compared = f" {report.recovery}" if report.recovery else ""
    follow = "\n".join(f"- {f}" for f in report.follow_ups) or "- none"
    return f"""# {report.title}

| | |
|---|---|
| Run | `{record.run_id}` |
| Repository | `{record.repo_path}` |
| Metric | `{report.metric}` |
| Baseline → regressed{source} | **{shown(report.baseline_value)} → {shown(report.regressed_value)}** |
| Recovered (fix branch) | **{shown(report.recovered_value)}**{compared} |
| Culprit | {culprit} |
| Confidence | {report.confidence} |
| Pull request | {pr} |
| Model | {record.model} |
| Tool calls / model calls | {record.tool_calls} / {record.model_calls} |

{gaps}## Root cause

{report.root_cause}

## Evidence

| ref | config | {report.metric} | verdict |
|---|---|---|---|
{rows}

## Fix

{report.fix_summary}

Files changed: {", ".join(f"`{f}`" for f in report.files_changed) or "none"}

Guard test: {f"`{report.guard_test}`" if report.guard_test else "none"}

## Follow-ups

{follow}

---
The numbers, verdicts and file list come from the recorded runs; the model wrote the explanations.
Generated by Culprit at {utcnow_iso()}.
"""


def load_report(run_dir: Path) -> IncidentReport | None:
    path = run_dir / "report.json"
    return IncidentReport.model_validate_json(_read(path)) if path.exists() else None


__all__ = ["RunManager", "RunNotFound", "render_report_markdown", "load_report"]
