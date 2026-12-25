"""What the run's own measurements prove.

The model proposes; this module decides. It reads only what the tools recorded (experiments, edits, test
runs), so a pull request, a named commit or a number in the report never rests on the model's word:

* a pull request needs a fix that was measured after its last edit, is better than the code it started from
  by at least the project's threshold, is closer to the good value than to that code, and passes the tests;
* a commit is named only if it and all its parents were measured with the same config, the metric got worse by
  at least the threshold, and it lies between the last good and the first bad run of the history.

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


def _failed(ctx: InvestigationContext, ref: str, config: str) -> bool:
    """The commit was run with this config and gave no measurement."""
    sha = _sha(ctx, ref)
    tried = any(e.sha == sha and e.config == config for e in ctx.record.experiments)
    return tried and _measured(ctx, ref, config) is None


def _worse(ctx: InvestigationContext, before: float, after: float) -> bool:
    project = ctx.project
    return math.isfinite(before) and is_worse(
        before, after, project.higher_is_better, project.regression_threshold
    )


def _shown(value: float) -> str:
    return "NaN" if math.isnan(value) else str(value)


def _threshold(ctx: InvestigationContext) -> str:
    return f"the regression_threshold of {ctx.project.regression_threshold} or more"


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


def _in_window(ctx: InvestigationContext, sha: str) -> bool:
    """Can the commit have caused the regression that the history shows?"""
    window = ctx.record.regression
    if window is None:
        return True
    good, bad = _sha(ctx, window.last_good_commit), _sha(ctx, window.first_bad_commit)
    if good is None or bad is None:  # not in this clone
        return True
    return sha in gitutil.run_git(ctx.repo, "rev-list", f"{good}..{bad}").split()


def proven_commits(ctx: InvestigationContext) -> list[str]:
    """Commits whose own measurement is worse than that of every parent."""
    measured = dict.fromkeys(e.sha for e in ctx.record.experiments if not e.sha.endswith(WIP))
    return [sha for sha in measured if _first_drop(ctx, sha) and _in_window(ctx, sha)]


def _subject(ctx: InvestigationContext, sha: str) -> str:
    return gitutil.run_git(ctx.repo, "show", "-s", "--format=%s", sha)


def commit_problem(ctx: InvestigationContext, ref: str) -> str | None:
    """Why the measurements do not single out this commit, or None if they do."""
    sha = _sha(ctx, ref)
    if sha is None:
        return "it is not a commit of this repository"
    if not _in_window(ctx, sha):
        return "it is not among the commits between the last good and the first bad run"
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
                f"parent (config `{config}`), not worse by {_threshold(ctx)}"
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


def _is_test(ctx: InvestigationContext, path: str) -> bool:
    """A new file with the name of a test, or an existing one that holds tests: train_test.py may be model code."""
    if not TEST_FILE.search(path):
        return False
    base = ctx.record.base_sha
    before = gitutil.run_git(ctx.repo, "show", f"{base}:{path}", check=False) if base else ""
    return not before or "def test" in before


def _changed_code(ctx: InvestigationContext, after_edits: int) -> list[str]:
    edited = set(ctx.record.fix_edits[after_edits:])
    return sorted(path for path in edited if not _is_test(ctx, path))


def _final_runs(ctx: InvestigationContext) -> list[ExperimentResult]:
    """One experiment per config that ran the fix branch as it is now.

    A crash counts until a later run works. Of several measurements the worst counts: running a noisy experiment
    until it passes proves nothing.
    """
    runs: dict[str, list[ExperimentResult]] = {}
    for e in ctx.record.experiments:
        if e.sha.endswith(WIP) and e.after_edits is not None and not _changed_code(ctx, e.after_edits):
            runs.setdefault(e.config, []).append(e)
    sign = 1 if ctx.project.higher_is_better else -1

    def rank(run: ExperimentResult) -> float:
        value = _value(ctx, run)
        return math.inf if value is None else -math.inf if math.isnan(value) else sign * value

    return [same[-1] if _value(ctx, same[-1]) is None else min(same, key=rank) for same in runs.values()]


def _base(ctx: InvestigationContext, run: ExperimentResult) -> str:
    return ctx.record.base_sha or run.sha.removesuffix(WIP)  # older records do not hold the base


def _judge(ctx: InvestigationContext) -> tuple[ExperimentResult | None, tuple[str, str] | None]:
    """(the experiment that shows that the fix works, None) or
    (None, (why nothing shows it, what the model can do about it))"""
    record, metric = ctx.record, ctx.project.metric
    again = f'Call run_experiment(ref="{record.fix_branch}").'
    ran = [e for e in record.experiments if e.sha.endswith(WIP)]
    if not ran:
        base = f' Compare it with run_experiment(ref="{record.base_sha[:12]}").' if record.base_sha else ""
        return None, ("The fix was never measured.", again + base)
    runs = _final_runs(ctx)
    if not runs:
        if ran[-1].after_edits is None:
            return None, ("It is not known which code the fix was measured with.", again)
        changed = ", ".join(_changed_code(ctx, ran[-1].after_edits))
        return None, (f"The fix changed after it was measured ({changed}).", again)

    accepted, missing = None, None
    for run in runs:
        config, base_ref = run.config, _base(ctx, run)
        fixed, base = _value(ctx, run), _measured(ctx, base_ref, config)
        good, _ = _good_and_bad(ctx, config)
        without_fix = f'run_experiment(ref="{base_ref[:12]}", config="{config}")'
        if _failed(ctx, base_ref, config):
            if fixed is None:  # the config itself does not work: it says nothing about the fix
                missing = f"Config `{config}` fails with and without the fix.", "Use a config that runs."
                continue
            base = math.nan  # no better than a metric that is not a number
        if fixed is None or math.isnan(fixed):
            why = f"The last experiment on the fix branch failed with config `{config}`: {run.stderr_tail[-300:]}"
            advice = f'Call run_experiment(ref="{record.fix_branch}", config="{config}").'
            if base is None:
                advice += f" If it fails without the fix too, show that: {without_fix}."
            return None, (why, advice)
        measures = f"`{metric}` is {_shown(fixed)} on the fix branch with config `{config}`"
        if base is None:
            missing = (
                f"{measures}, but the code without the fix was not measured with that config.",
                f"Call {without_fix}.",
            )
            continue
        if good is not None and not _worse(ctx, good, base) and not _worse(ctx, base, fixed):
            missing = (
                f"There is nothing to fix here: with config `{config}`, `{metric}` is {_shown(base)} without the "
                f"fix and {_shown(good)} at the good commit.",
                "Measure the fix and the code without it with a fuller config, or report that the measurements "
                "do not show the regression.",
            )
            continue
        if not _worse(ctx, fixed, base):
            return None, (f"{measures} and {_shown(base)} without it: not better by {_threshold(ctx)}.", "")
        if good is None and (record.regression or math.isnan(base)):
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
            why = f"The metric did not recover: {measures} and {_shown(good)} at the good commit."
            return None, (why, "")
        accepted = run
    return (accepted, None) if accepted else (None, missing)


def _tests_problem(ctx: InvestigationContext) -> tuple[str, str] | None:
    if not ctx.project.test_command:
        return None
    tests = ctx.record.fix_tests
    if tests is None or tests.after_edits != len(ctx.record.fix_edits):
        return "The project's tests did not run on the final code.", "Call run_tests."
    if tests.passed:
        return None
    return (
        "The project's tests failed on the fix branch.",
        "Fix the code, not the tests. If they fail without the fix too, leave them alone and report that.",
    )


def fix_problems(ctx: InvestigationContext) -> list[tuple[str, str]]:
    """What is still missing before the fix counts as verified: (reason, advice for the model)."""
    return [problem for problem in (_judge(ctx)[1], _tests_problem(ctx)) if problem]


def opened_pull_request(ctx: InvestigationContext) -> dict | None:
    result = ctx.record.pull_request
    return result if result and result.get("mode") != "failed" else None


def pull_request_refusal(ctx: InvestigationContext) -> str | None:
    """Why no pull request may be opened now, in words the model can act on; None if it may."""
    record, worktree = ctx.record, ctx.fix_worktree
    if not record.fix_branch or worktree is None or not worktree.exists():
        return "no fix branch: call start_fix and make changes first"
    if opened := opened_pull_request(ctx):
        return f"the pull request is open already: {opened['url']}. Finish and report."
    # Older records do not hold the base; the tool compares the branches itself before it opens anything.
    untouched = record.base_sha and gitutil.resolve_sha(worktree, "HEAD") == record.base_sha
    if untouched and not gitutil.run_git(worktree, "status", "--porcelain"):
        return "the fix branch has no changes compared to the main branch; make and verify a fix first"
    if problems := fix_problems(ctx):
        steps = " ".join(f"{reason} {advice}".strip() for reason, advice in problems)
        return (
            f"No pull request without a verified fix. {steps} If that is not possible, do not try again: "
            "finish and report what you measured."
        )
    return None


# -- what people read --------------------------------------------------------------------------------------


def _changed_files(ctx: InvestigationContext) -> list[str]:
    """What a pull request holds: the difference between the fix and the commit it started from."""
    record, worktree = ctx.record, ctx.fix_worktree
    if not record.base_sha or worktree is None or not worktree.exists():
        return sorted(set(record.fix_edits))
    names = gitutil.run_git(
        worktree, "diff", "--cached", "--name-only", "--no-renames", "-z", record.base_sha
    )
    return [name for name in names.split("\0") if name]


def measured_lines(ctx: InvestigationContext) -> list[str]:
    """The facts behind a pull request, for the person who decides on it."""
    metric, lines = ctx.project.metric, []
    files, runs = _changed_files(ctx), _final_runs(ctx)

    def shown(value: float | None, ref: str, config: str) -> str:
        return (
            _shown(value) if value is not None else "failed" if _failed(ctx, ref, config) else "not measured"
        )

    for run in runs:
        config, base = run.config, _base(ctx, run)
        good, _ = _good_and_bad(ctx, config)
        lines.append(
            f"The fix: `{metric}` {shown(_measured(ctx, base, config), base, config)} → "
            f"{shown(_value(ctx, run), run.sha, config)} with config `{config}`"
            + (f" (good commit: {_shown(good)})" if good is not None else "")
        )
    if files:
        lines.append(f"Files changed: {', '.join(files)}")
    if (files or runs) and ctx.project.test_command:
        lines.append(f"Tests on this code: {'not passed' if _tests_problem(ctx) else 'passed'}")
    elif files or runs:
        lines.append("Tests: not run, the project has no test command")
    proven = proven_commits(ctx)
    for sha in proven:
        before, after = _first_drop(ctx, sha)
        lines.append(
            f"Commit `{sha[:7]}` ({_subject(ctx, sha)}): `{metric}` {_shown(before)} → {_shown(after)}"
        )
    return lines if proven else [*lines, f"{NO_COMMIT} Any commit named elsewhere is a guess."]


def measured_section(ctx: InvestigationContext) -> str:
    facts = "\n".join(f"- {line}" for line in measured_lines(ctx))
    return f"## Measured by Culprit\n\nTaken from the recorded runs, not written by the model.\n\n{facts}\n"


def team_note(ctx: InvestigationContext) -> str:
    """What the run recorded, for a message whose text the model wrote."""
    lines, opened = measured_lines(ctx), opened_pull_request(ctx)
    if _changed_files(ctx):
        lines += [f"The fix is not verified: {reason}" for reason, _ in fix_problems(ctx)]
    lines.append(f"Pull request: {opened['url'] if opened else 'not opened'}")
    return "\n- ".join(["Measured by Culprit:", *lines])


def _evidence(ctx: InvestigationContext) -> list[EvidenceItem]:
    """Every measurement of the run, also those that contradict each other."""
    items = []
    for e in ctx.record.experiments:
        value, on_fix = _value(ctx, e), e.sha.endswith(WIP)
        if value is None:
            continue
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


def _name_commit(ctx: InvestigationContext, suggested: str | None) -> tuple[str | None, str | None]:
    """(the commit that the measurements single out, why it is not simply the one that the model suggested)"""
    ref = next(iter((suggested or "").split()), None)  # "abc1234 (its subject)" means abc1234
    problem = commit_problem(ctx, ref) if ref else None
    if ref and not problem:
        return _sha(ctx, ref), None
    doubt = f"The model suggested `{suggested}`, but {problem}." if ref else "The model named no commit."
    proven = proven_commits(ctx)
    if not proven:
        return None, f"{NO_COMMIT} {doubt}"
    commits = " and ".join(f"`{sha[:7]}`" for sha in proven)
    return proven[0] if len(proven) == 1 else None, f"{doubt} The measurements point to {commits}."


def settle_report(ctx: InvestigationContext, draft: IncidentReport) -> IncidentReport:
    """Replace every claim of the model that the run recorded, and mark what the measurements do not show."""
    window, metric = ctx.record.regression, ctx.project.metric

    sha, doubt = _name_commit(ctx, draft.culprit_commit)
    not_proven = [doubt] if doubt else []
    if sha is None and (same := _same_at_both_ends(ctx)):
        not_proven.append(same)
    subject = _subject(ctx, sha) if sha else None
    before, after = (_first_drop(ctx, sha) if sha else None) or (None, None)

    files, fix_summary, recovered = _changed_files(ctx), draft.fix_summary, None
    if not files:
        fix_summary = f"No files were changed. {fix_summary}"
    else:
        if problems := fix_problems(ctx):
            not_proven += [reason for reason, _ in problems]
            fix_summary = f"Not verified: {fix_summary}"
        if run := _judge(ctx)[0]:
            recovered, (good, _) = _value(ctx, run), _good_and_bad(ctx, run.config)
            if good is not None and _worse(ctx, good, recovered):
                not_proven.append(
                    f"The recovery is partial: `{metric}` is {_shown(recovered)} with the fix and {_shown(good)} "
                    "at the good commit."
                )

    cause = f" caused by {sha[:7]}: {subject}" if sha else ": no commit is singled out"
    # "tests/test_x.py::test_order" is a test in tests/test_x.py
    guard = str(PurePosixPath((draft.guard_test or "").split("::")[0].replace("\\", "/")))
    return draft.model_copy(
        update={
            "title": f"{metric} regression{cause}",
            "metric": metric,
            "baseline_value": window.baseline_value if window else before,
            "regressed_value": window.regressed_value if window else after,
            "recovered_value": recovered,
            "culprit_commit": sha[:7] if sha else None,
            "culprit_subject": subject,
            "root_cause": f"Not proven by measurements: {draft.root_cause}" if doubt else draft.root_cause,
            "evidence": _evidence(ctx),
            "fix_summary": fix_summary,
            "files_changed": files,
            "guard_test": guard if guard in files and TEST_FILE.search(guard) else None,
            "pull_request": (opened_pull_request(ctx) or {}).get("url"),
            "confidence": "low" if doubt else draft.confidence,
            "not_proven": not_proven,
        }
    )
