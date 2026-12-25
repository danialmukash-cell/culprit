"""What the run's own measurements prove.

The model proposes; this module decides. It reads only what the tools recorded (experiments, edits, test
runs), so a pull request, a named commit or a number in the report never rests on the model's word:

* a pull request needs a fix that was measured after its last edit, is better than the code it started from
  by at least the project's threshold, is back near the good value where that is known, and passes the tests;
* a commit is named only if it and all its parents were measured with the same config and the metric got
  worse by at least the threshold.

The threshold is the project's own ``regression_threshold``. One run per commit is not statistics: a metric
that is noisier than the threshold can still mislead.
"""

from __future__ import annotations

import math
import re
from pathlib import PurePosixPath

from culprit import gitutil
from culprit.adapters.metric_store import is_worse
from culprit.context import InvestigationContext
from culprit.models import EvidenceItem, ExperimentResult, IncidentReport

NO_COMMIT = "No commit is proven by the measurements."
WIP = "+wip"  # marks an experiment on the fix branch, whose changes are not committed yet
# Python tests do not change what an experiment measures, so adding one does not outdate a measurement.
TEST_FILE = re.compile(r"(^|/)tests?/(.*/)?[^/]+\.py$|(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$")


# -- measurements ------------------------------------------------------------------------------------------


def _value(ctx: InvestigationContext, experiment: ExperimentResult) -> float | None:
    """The tracked metric: NaN if the run reported no finite number, None if there is no measurement."""
    if experiment.status == "ok":
        return experiment.metrics.get(ctx.project.metric)
    return math.nan if experiment.diverged else None


def _sha(ctx: InvestigationContext, ref: str) -> str | None:
    try:
        return gitutil.resolve_sha(ctx.repo, ref)
    except gitutil.GitError:
        return None


def _measured(ctx: InvestigationContext, ref: str | None, config: str) -> float | None:
    sha = _sha(ctx, ref) if ref else None
    values = [_value(ctx, e) for e in ctx.record.experiments if e.sha == sha and e.config == config]
    return next((v for v in reversed(values) if v is not None), None)


def _worse(ctx: InvestigationContext, before: float, after: float) -> bool:
    project = ctx.project
    return math.isfinite(before) and is_worse(
        before, after, project.higher_is_better, project.regression_threshold
    )


def _shown(value: float | None) -> str:
    return "n/a" if value is None else "NaN" if math.isnan(value) else str(value)


# -- the commit --------------------------------------------------------------------------------------------


def _parents(ctx: InvestigationContext, sha: str) -> list[str]:
    return gitutil.run_git(ctx.repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


def _drop(ctx: InvestigationContext, sha: str, config: str) -> tuple[float, float] | None:
    """(value at the parent, value at the commit) if the commit made the metric worse than every parent."""
    after = _measured(ctx, sha, config)
    before = [_measured(ctx, parent, config) for parent in _parents(ctx, sha)]
    if after is None or not before:
        return None
    drops = [value for value in before if value is not None and _worse(ctx, value, after)]
    return (drops[0], after) if len(drops) == len(before) else None


def _configs(ctx: InvestigationContext) -> list[str]:
    return list(dict.fromkeys(e.config for e in ctx.record.experiments))


def _first_drop(ctx: InvestigationContext, sha: str) -> tuple[float, float] | None:
    return next((drop for config in _configs(ctx) if (drop := _drop(ctx, sha, config))), None)


def proven_commits(ctx: InvestigationContext) -> list[str]:
    """Commits whose own measurement is worse than that of every parent."""
    measured = dict.fromkeys(e.sha for e in ctx.record.experiments if not e.sha.endswith(WIP))
    return [sha for sha in measured if _first_drop(ctx, sha)]


def commit_problem(ctx: InvestigationContext, ref: str) -> str | None:
    """Why the measurements do not single out this commit, or None if they do."""
    sha = _sha(ctx, ref)
    if sha is None:
        return "it is not a commit of this repository"
    if _first_drop(ctx, sha):
        return None
    parents = _parents(ctx, sha)
    if not parents:
        return "it has no parent to compare it with"
    metric = ctx.project.metric
    for config in _configs(ctx):
        after = _measured(ctx, sha, config)
        before = [_measured(ctx, parent, config) for parent in parents]
        if after is not None and None not in before:
            return (
                f"`{metric}` measures {_shown(after)} there and {' and '.join(map(_shown, before))} at its "
                f"parent (config `{config}`), not worse by {ctx.project.regression_threshold} or more"
            )
    return "it and its parent were not both measured with the same config"


def _same_at_both_ends(ctx: InvestigationContext) -> str | None:
    """The regression of the history does not show when its two commits are measured today."""
    window, same = ctx.record.regression, None
    for config in _configs(ctx) if window else []:
        good, bad = (
            _measured(ctx, ref, config) for ref in (window.last_good_commit, window.first_bad_commit)
        )
        if good is not None and bad is not None:
            if _worse(ctx, good, bad):
                return None
            same = (
                f"With config `{config}`, `{ctx.project.metric}` is {_shown(good)} at the last good commit and "
                f"{_shown(bad)} at the first bad one. The cause may lie outside the code (data, environment), or "
                "this config does not show it."
            )
    return same


# -- the fix -----------------------------------------------------------------------------------------------


def _good_and_bad(ctx: InvestigationContext, config: str) -> tuple[float | None, float | None]:
    """What this config measures before and after the regression."""
    window = ctx.record.regression
    good = _measured(ctx, window.last_good_commit, config) if window else None
    bad = _measured(ctx, window.first_bad_commit, config) if window else None
    if good is None or bad is None:
        drops = (_drop(ctx, sha, config) for sha in proven_commits(ctx))
        before, after = next((drop for drop in drops if drop), (None, None))
        good, bad = before if good is None else good, after if bad is None else bad
    return good, bad


def _changed_code(ctx: InvestigationContext, after_edits: int) -> list[str]:
    edited = ctx.record.fix_edits[after_edits:]
    return sorted({path for path in edited if not TEST_FILE.search(path)})


def _final_runs(ctx: InvestigationContext) -> list[ExperimentResult]:
    """The last experiment per config that ran the fix branch as it is now."""
    runs = [
        e for e in ctx.record.experiments if e.sha.endswith(WIP) and not _changed_code(ctx, e.after_edits)
    ]
    return list({e.config: e for e in runs}.values())


def _base(ctx: InvestigationContext, run: ExperimentResult) -> str:
    return ctx.record.base_sha or run.sha.removesuffix(WIP)  # older records do not hold the base


def _metric_problem(ctx: InvestigationContext) -> tuple[str, str] | None:
    """(why the metric does not show that the fix works, what the model can do about it)"""
    record, metric = ctx.record, ctx.project.metric
    again = f'Call run_experiment(ref="{record.fix_branch}").'
    ran = [e for e in record.experiments if e.sha.endswith(WIP)]
    if not ran:
        base = f' Compare it with run_experiment(ref="{record.base_sha[:12]}").' if record.base_sha else ""
        return "The fix was never measured.", again + base
    runs = _final_runs(ctx)
    if not runs:
        changed = ", ".join(_changed_code(ctx, max(e.after_edits for e in ran)))
        return f"The fix changed after it was measured ({changed}).", again

    compared, missing = False, ("", "")
    for run in runs:
        config, base_ref = run.config, _base(ctx, run)
        fixed, base = _value(ctx, run), _measured(ctx, base_ref, config)
        good, _ = _good_and_bad(ctx, config)
        if fixed is None or math.isnan(fixed):
            why = run.stderr_tail[-300:]
            return f"The last experiment on the fix branch failed with config `{config}`: {why}", again
        measures = f"`{metric}` is {_shown(fixed)} on the fix branch with config `{config}`"
        if base is None:
            missing = (
                f"{measures}, but the code without the fix was not measured with that config.",
                f'Call run_experiment(ref="{base_ref[:12]}", config="{config}").',
            )
            continue
        if good is not None and not _worse(ctx, good, base):
            return (
                f"There is nothing to fix here: with config `{config}`, `{metric}` is {_shown(base)} without the "
                f"fix and {_shown(good)} at the good commit.",
                "Try a fuller config, or report that the measurements do not show the regression.",
            )
        if not _worse(ctx, fixed, base):
            threshold = ctx.project.regression_threshold
            return f"{measures} and {_shown(base)} without it: not better by {threshold} or more.", ""
        if good is None and math.isnan(base):
            window = record.regression
            ref = window.last_good_commit[:12] if window else "<a commit where the metric was fine>"
            missing = (
                f"{measures}, but it is not known what a good value is with that config.",
                f'Call run_experiment(ref="{ref}", config="{config}").',
            )
            continue
        if good is not None and (
            _worse(ctx, good, fixed) if math.isnan(base) else abs(fixed - good) >= abs(fixed - base)
        ):
            return f"The metric did not recover: {measures} and {_shown(good)} at the good commit.", ""
        compared = True
    return None if compared else missing


def _tests_problem(ctx: InvestigationContext) -> tuple[str, str] | None:
    if not ctx.project.test_command:
        return None
    tests = ctx.record.fix_tests
    if tests is None or tests.after_edits != len(ctx.record.fix_edits):
        return "The project's tests did not run on the final code.", "Call run_tests."
    return None if tests.passed else ("The project's tests failed on the fix branch.", "Make them pass.")


def fix_problems(ctx: InvestigationContext) -> list[tuple[str, str]]:
    """What is still missing before the fix counts as verified: (reason, advice for the model)."""
    return [problem for problem in (_metric_problem(ctx), _tests_problem(ctx)) if problem]


def pull_request_refusal(ctx: InvestigationContext) -> str | None:
    """Why no pull request may be opened now, in words the model can act on; None if it may."""
    record, worktree = ctx.record, ctx.fix_worktree
    if not record.fix_branch or worktree is None or not worktree.exists():
        return "no fix branch: call start_fix and make changes first"
    committed = record.base_sha and gitutil.resolve_sha(worktree, "HEAD") != record.base_sha
    if not committed and not gitutil.run_git(worktree, "status", "--porcelain"):
        return "the fix branch has no changes compared to the main branch; make and verify a fix first"
    if problems := fix_problems(ctx):
        steps = " ".join(f"{reason} {advice}".strip() for reason, advice in problems)
        return (
            f"No pull request without a verified fix. {steps} If that is not possible, do not try again: "
            "finish and report what you measured."
        )
    return None


# -- what people read --------------------------------------------------------------------------------------


def measured_lines(ctx: InvestigationContext) -> list[str]:
    """The facts behind a pull request, for the person who decides on it."""
    metric, lines = ctx.project.metric, []
    for run in _final_runs(ctx):
        base, (good, _) = _measured(ctx, _base(ctx, run), run.config), _good_and_bad(ctx, run.config)
        lines.append(
            f"The fix: `{metric}` {_shown(base)} → {_shown(_value(ctx, run))} with config `{run.config}`"
            + (f" (good commit: {_shown(good)})" if good is not None else "")
        )
    if ctx.project.test_command:
        lines.append(f"Tests on this code: {'not passed' if _tests_problem(ctx) else 'passed'}")
    else:
        lines.append("Tests: not run, the project has no test command")
    for sha in proven_commits(ctx):
        before, after = _first_drop(ctx, sha) or (None, None)
        subject = gitutil.run_git(ctx.repo, "show", "-s", "--format=%s", sha)
        lines.append(f"Commit `{sha[:7]}` ({subject}): `{metric}` {_shown(before)} → {_shown(after)}")
    return lines if proven_commits(ctx) else [*lines, f"{NO_COMMIT} Any commit named elsewhere is a guess."]


def measured_section(ctx: InvestigationContext) -> str:
    facts = "\n".join(f"- {line}" for line in measured_lines(ctx))
    return f"## Measured by Culprit\n\nTaken from the recorded runs, not written by the model.\n\n{facts}\n"


def _evidence(ctx: InvestigationContext) -> list[EvidenceItem]:
    latest = {}
    for e in ctx.record.experiments:
        if _value(ctx, e) is not None:
            latest[e.sha, e.config, e.after_edits] = e
    items = []
    for e in latest.values():
        value, on_fix = _value(ctx, e), e.sha.endswith(WIP)
        good, bad = _good_and_bad(ctx, e.config)
        if good is None or bad is None or not _worse(ctx, good, bad):
            verdict = "unclear"
        elif math.isnan(value) or (
            _worse(ctx, good, value) if math.isnan(bad) else abs(value - bad) < abs(value - good)
        ):
            verdict = "bad"
        else:
            verdict = "fixed" if on_fix else "good"
        ref = ctx.record.fix_branch if on_fix and ctx.record.fix_branch else e.sha[:7]
        items.append(EvidenceItem(ref=ref, metric_value=value, verdict=verdict, config=e.config))
    return items


def settle_report(ctx: InvestigationContext, draft: IncidentReport) -> IncidentReport:
    """Replace every claim of the model that the run recorded, and mark what the measurements do not show."""
    record, window = ctx.record, ctx.record.regression
    not_proven: list[str] = []

    sha = subject = None
    if draft.culprit_commit is None:
        not_proven.append(f"{NO_COMMIT} The model named none.")
    elif problem := commit_problem(ctx, draft.culprit_commit):
        not_proven.append(f"{NO_COMMIT} The model suggested `{draft.culprit_commit}`, but {problem}.")
    else:
        sha = _sha(ctx, draft.culprit_commit)
        subject = gitutil.run_git(ctx.repo, "show", "-s", "--format=%s", sha)
    if sha is None and (same := _same_at_both_ends(ctx)):
        not_proven.append(same)
    before, after = (_first_drop(ctx, sha) if sha else None) or (None, None)

    fix_summary, recovered = draft.fix_summary, None
    if not record.fix_edits:
        fix_summary = f"No files were changed. {fix_summary}"
    else:
        if problems := fix_problems(ctx):
            not_proven += [reason for reason, _ in problems]
            fix_summary = f"Not verified: {fix_summary}"
        if _metric_problem(ctx) is None:
            recovered = _value(ctx, _final_runs(ctx)[-1])

    files = sorted(set(record.fix_edits))
    guard = str(PurePosixPath(draft.guard_test.replace("\\", "/"))) if draft.guard_test else None
    pull_request = record.pull_request or {}
    return draft.model_copy(
        update={
            "title": draft.title if sha else f"{ctx.project.metric} regression: no commit is proven",
            "metric": ctx.project.metric,
            "baseline_value": window.baseline_value if window else before,
            "regressed_value": window.regressed_value if window else after,
            "recovered_value": recovered,
            "culprit_commit": sha[:7] if sha else None,
            "culprit_subject": subject,
            "root_cause": draft.root_cause if sha else f"Not proven by measurements: {draft.root_cause}",
            "evidence": _evidence(ctx),
            "fix_summary": fix_summary,
            "files_changed": files,
            "guard_test": guard if guard in files else None,
            "pull_request": None if pull_request.get("mode") == "failed" else pull_request.get("url"),
            "confidence": draft.confidence if sha else "low",
            "not_proven": not_proven,
        }
    )
