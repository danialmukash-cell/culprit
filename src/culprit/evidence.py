"""What the run's own measurements prove.

The model proposes; this module decides. It reads only what the tools recorded (experiments, test runs, the
git tree each of them ran on), so a pull request, a named commit or a number in the report never rests on the
model's word:

* a pull request holds exactly the files that were measured, and tests that were added since. They are better
  than the code they started from by at least the project's threshold, closer to the good value than to that
  code, and pass the tests;
* a commit is named only if it and all its parents were measured with the same config, the metric got worse by
  at least the threshold and was not good again later, it lies between the last good and the first bad run of
  the history, it is the only such commit, and it explains at least half of the whole drop.

The threshold is the project's own ``regression_threshold``. One run per commit is not statistics: a metric
that is noisier than the threshold can still mislead.
"""

from __future__ import annotations

import math
import re
from functools import lru_cache
from pathlib import Path, PurePosixPath

from culprit import gitutil
from culprit.adapters.metric_store import is_worse
from culprit.context import InvestigationContext
from culprit.models import EvidenceItem, ExperimentResult, IncidentReport, RecordedRegression, Recovery

NO_COMMIT = "No commit is proven by the measurements."
WIP = "+wip"  # marks an experiment on the fix branch, whose changes are not committed yet
# A test that was added after an experiment cannot have changed its result.
TEST_FILE = re.compile(r"(^|/)tests?/(.*/)?[^/]+\.py$|(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$")


# -- measurements ------------------------------------------------------------------------------------------


def _value(ctx: InvestigationContext, experiment: ExperimentResult) -> float | None:
    """The tracked metric: NaN if the run reported no finite number, None if there is no measurement."""
    if experiment.status == "ok":
        return experiment.metrics.get(ctx.project.metric)
    return math.nan if experiment.diverged else None


@lru_cache(maxsize=4096)
def _git(repo: Path, *args: str) -> str:
    """Only for questions about full shas: the answer never changes, and the rules below ask them often."""
    return gitutil.run_git(repo, *args)


def _sha(ctx: InvestigationContext, ref: str) -> str | None:
    try:
        if re.fullmatch(r"[0-9a-f]{40}", ref):
            return _git(ctx.repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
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


def _not_tried(ctx: InvestigationContext, ref: str, config: str) -> bool:
    """The commit is in this clone, but it was never run with this config."""
    sha = _sha(ctx, ref)
    return sha is not None and not any(e.sha == sha and e.config == config for e in ctx.record.experiments)


def _worse(ctx: InvestigationContext, before: float, after: float) -> bool:
    project = ctx.project
    return math.isfinite(before) and is_worse(
        before, after, project.higher_is_better, project.regression_threshold
    )


def _is_back(ctx: InvestigationContext, value: float, good: float, bad: float) -> bool:
    """Is a value like the good one rather than like the bad one?"""
    return not _worse(ctx, good, value) if math.isnan(bad) else abs(value - good) < abs(value - bad)


def _shown(value: float) -> str:
    return "NaN" if math.isnan(value) else str(value)


def _threshold(ctx: InvestigationContext) -> str:
    return f"the regression_threshold of {ctx.project.regression_threshold} or more"


# -- the commit --------------------------------------------------------------------------------------------


def _parents(ctx: InvestigationContext, sha: str) -> list[str]:
    return _git(ctx.repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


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


def _range(ctx: InvestigationContext, before: str, last: str) -> list[str]:
    """The commits that lead from one commit to another, without the first."""
    return _git(ctx.repo, "rev-list", "--ancestry-path", f"{before}..{last}").split()


def _commits(ctx: InvestigationContext) -> list[str]:
    """The commits that experiments ran on."""
    return list(dict.fromkeys(e.sha for e in ctx.record.experiments if not e.sha.endswith(WIP)))


def _dropped(ctx: InvestigationContext) -> list[str]:
    return [sha for sha in _commits(ctx) if _first_drop(ctx, sha)]


def _is_large(drop: tuple[float, float], good: float, bad: float) -> bool:
    """Does the drop make up at least half of the way from good to bad?"""
    before, after = drop
    return math.isnan(after) or (not math.isnan(bad) and 2 * abs(before - after) >= abs(good - bad))


def _in_window(ctx: InvestigationContext, window: RecordedRegression | None, sha: str) -> bool:
    """Can the commit have caused the regression that the history shows?"""
    good, bad = (
        (_sha(ctx, window.last_good_commit), _sha(ctx, window.first_bad_commit)) if window else (None, None)
    )
    if good is None or bad is None:  # no history, or not in this clone
        return True
    return sha in _git(ctx.repo, "rev-list", f"{good}..{bad}").split()


def _window(ctx: InvestigationContext) -> RecordedRegression | None:
    """The regression of the history, unless the run is about a later one.

    The nightly runs may have ended before the commits that the user asks about. The run is about a later drop
    if it measured one, and neither the drop of the history itself nor a commit that may have caused that.
    Whoever reads the result is told: see _earlier_drop.
    """
    window = ctx.record.regression
    bad = _sha(ctx, window.first_bad_commit) if window else None
    if bad is None:
        return window
    dropped = _dropped(ctx)
    if _saw_drop(ctx, window) or any(_in_window(ctx, window, sha) for sha in dropped):
        return window
    return None if any(_range(ctx, bad, sha) for sha in dropped) else window


def _saw_drop(ctx: InvestigationContext, window: RecordedRegression) -> bool:
    """Did the run measure both commits of the history, and the drop between them?"""
    for config in _configs(ctx):
        good, bad = (
            _measured(ctx, ref, config) for ref in (window.last_good_commit, window.first_bad_commit)
        )
        if good is not None and bad is not None and _worse(ctx, good, bad):
            return True
    return False


def _earlier_drop(ctx: InvestigationContext) -> str | None:
    """What to tell the people who read about another drop than the one that the metric history shows."""
    history = ctx.record.regression
    if history is None or _window(ctx) is not None:
        return None
    before, after = (
        "NaN" if value is None else value for value in (history.baseline_value, history.regressed_value)
    )
    return (
        f"The metric history shows an earlier drop, {before} → {after} between {_ends(history)}. This run is "
        "about a later one."
    )


def _later(ctx: InvestigationContext, sha: str) -> list[str]:
    """The commits after this one, the newest first: up to the bad one of the history, or to the measured ones."""
    window = _window(ctx)
    bad = _sha(ctx, window.first_bad_commit) if window else None
    if bad:
        return _range(ctx, sha, bad)
    # Not up to HEAD: the user may commit or switch branches while the run goes on.
    return _git(ctx.repo, "rev-list", "--topo-order", "--ancestry-path", *_commits(ctx), f"^{sha}").split()


def _good_again(ctx: InvestigationContext, sha: str) -> str | None:
    """A later commit that measures as well as the code before the drop: something else broke it since."""
    for config in _configs(ctx):
        if drop := _drop(ctx, sha, config):
            before, after = drop
            for commit in _later(ctx, sha):
                value = _measured(ctx, commit, config)
                if value is None or _worse(ctx, before, value):
                    continue
                if _is_back(ctx, value, before, after):
                    return commit
    return None


def _small_part(ctx: InvestigationContext, sha: str) -> str | None:
    """Most of the drop lies, or may lie, before or after this commit: naming it could hide the real cause."""
    window, later = _window(ctx), _later(ctx, sha)
    first_bad = _sha(ctx, window.first_bad_commit) if window else None
    if first_bad:
        later = [first_bad, *(commit for commit in _commits(ctx) if _range(ctx, first_bad, commit))]
    not_known, large = None, False
    for config in _configs(ctx):
        if not (drop := _drop(ctx, sha, config)):
            continue
        good = _measured(ctx, window.last_good_commit, config) if window else None
        good = drop[0] if good is None or math.isnan(good) else good
        # Where the first bad commit was not measured, later code that is still bad tells as much.
        values = [
            value
            for commit in later
            if (value := _measured(ctx, commit, config)) is not None
            and (first_bad in (None, commit) or _worse(ctx, good, value))
        ]
        missing = None
        if window and _not_tried(ctx, window.last_good_commit, config):
            missing = window.last_good_commit
        elif window and not values and _not_tried(ctx, window.first_bad_commit, config):
            missing = window.first_bad_commit
        if missing:
            not_known = (
                f"the metric history shows its drop between {_ends(window)}, and `{missing[:7]}` was not measured "
                f"with config `{config}`, so nobody knows how much of that drop it explains"
            )
            continue
        bad = values[0] if values else drop[1]
        if not _is_large(drop, good, bad):
            return (
                f"it explains only {_shown(drop[0])} → {_shown(drop[1])} of the drop from {_shown(good)} to "
                f"{_shown(bad)} (config `{config}`)"
            )
        large = True
    return None if large else not_known


def proven_commits(ctx: InvestigationContext) -> list[str]:
    """Commits whose own measurement is worse than that of every parent, and that nothing has repaired since."""
    window = _window(ctx)
    proven = [sha for sha in _dropped(ctx) if _in_window(ctx, window, sha) and not _good_again(ctx, sha)]
    # Several are listed, and none of them is named. A single one is named, so it has to be the main cause.
    return [] if len(proven) == 1 and _small_part(ctx, proven[0]) else proven


def _subject(ctx: InvestigationContext, sha: str) -> str:
    return _git(ctx.repo, "show", "-s", "--format=%s", sha)


def _ends(window: RecordedRegression) -> str:
    return f"`{window.last_good_commit[:7]}` and `{window.first_bad_commit[:7]}`"


def commit_problem(ctx: InvestigationContext, ref: str) -> str | None:
    """Why the measurements do not show that this commit made the metric worse, or None if they do."""
    sha = _sha(ctx, ref)
    if sha is None:
        return "it is not a commit of this repository"
    window = _window(ctx)
    if not _in_window(ctx, window, sha):
        return f"it is not among the commits between the last good and the first bad run ({_ends(window)})"
    if _first_drop(ctx, sha):
        if good := _good_again(ctx, sha):
            return f"`{ctx.project.metric}` was good again at `{good[:7]}`, a later commit"
        return _small_part(ctx, sha)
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
    window, same = _window(ctx), None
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
    window = _window(ctx)
    good = _measured(ctx, window.last_good_commit, config) if window else None
    bad = _measured(ctx, window.first_bad_commit, config) if window else None
    if good is None or bad is None:
        drops = (_drop(ctx, sha, config) for sha in _dropped(ctx) if _in_window(ctx, window, sha))
        before, after = next((drop for drop in drops if drop), (None, None))
        # The parent of a drop may lie halfway down already, so it does not replace a good commit that can be run.
        if good is None and not (window and _not_tried(ctx, window.last_good_commit, config)):
            good = before
        bad = after if bad is None else bad
    return good, bad


def _changed_since(ctx: InvestigationContext, tree: str | None) -> list[str] | None:
    """Files of the fix that differ from what an experiment ran on, except tests that were added since.

    None if that is not known: an older version did not record it, or `git gc` has deleted it since.
    """
    assert ctx.record.fix_tree is not None
    if tree is None:
        return None
    try:
        changes = gitutil.changed_paths(ctx.repo, tree, ctx.record.fix_tree)
    except gitutil.GitError:
        return None
    return [path for status, path in changes if not (status == "A" and TEST_FILE.search(path))]


def _final_runs(ctx: InvestigationContext) -> list[ExperimentResult]:
    """One experiment per config that ran the code of the fix as it is now.

    A crash counts until a later run works. Of several measurements the worst counts: running a noisy experiment
    until it passes proves nothing.
    """
    runs: dict[str, list[ExperimentResult]] = {}
    for e in ctx.record.experiments:
        if e.tree and _changed_since(ctx, e.tree) == []:
            runs.setdefault(e.config, []).append(e)
    sign = 1 if ctx.project.higher_is_better else -1

    def rank(run: ExperimentResult) -> float:
        value = _value(ctx, run)
        return math.inf if value is None else -math.inf if math.isnan(value) else sign * value

    return [same[-1] if _value(ctx, same[-1]) is None else min(same, key=rank) for same in runs.values()]


def _judge(ctx: InvestigationContext) -> tuple[ExperimentResult | None, tuple[str, str] | None]:
    """(the experiment that shows that the fix works, None) or
    (None, (why nothing shows it, what the model can do about it))"""
    record, metric = ctx.record, ctx.project.metric
    again = f'Call run_experiment(ref="{record.fix_branch}").'
    base_ref = record.base_sha
    assert base_ref is not None
    ran = [e for e in record.experiments if e.sha.endswith(WIP)]
    if not ran:
        compare = f' Compare it with run_experiment(ref="{base_ref[:12]}").'
        return None, ("The fix was never measured.", again + compare)
    runs = _final_runs(ctx)
    if not runs:
        changed = _changed_since(ctx, ran[-1].tree)
        if changed is None:
            return None, ("It is not known which code the fix was measured with.", again)
        return None, (f"The fix changed after it was measured ({', '.join(changed)}).", again)

    window = _window(ctx)
    good_ref = window.last_good_commit[:12] if window else "<a commit where the metric was fine>"
    if window is None:
        other_drop = ""
    elif _saw_drop(ctx, window):
        other_drop = (
            f" This run measured the drop between {_ends(window)} itself, so the fix is judged by that."
        )
    else:
        other_drop = (
            f" But if this run is about a later drop than the one between {_ends(window)} that the metric "
            "history shows, measure the commit that caused it and its parent instead."
        )
    accepted, missing = None, None
    for run in runs:
        config = run.config
        fixed, base = _value(ctx, run), _measured(ctx, base_ref, config)
        good, _ = _good_and_bad(ctx, config)
        without_fix = f'run_experiment(ref="{base_ref[:12]}", config="{config}")'
        good_run = f'run_experiment(ref="{good_ref}", config="{config}")'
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
            if good is not None and _worse(ctx, good, fixed):  # leaving out the comparison must not help
                return None, missing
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
            unknown = window and good is None
            advice = f"If this config does not show the regression, prove it: {good_run}." if unknown else ""
            why = f"{measures} and {_shown(base)} without it: not better by {_threshold(ctx)}."
            return None, (why, advice)
        if good is None and (window or math.isnan(base)):
            missing = (
                f"{measures}, but it is not known what a good value is with that config.",
                f"Call {good_run}.{other_drop}",
            )
            continue
        if good is not None and not _is_back(ctx, fixed, good, base):
            why = f"The metric did not recover: {measures} and {_shown(good)} at the good commit."
            return None, (why, other_drop.strip())
        accepted = run
    return (accepted, None) if accepted else (None, missing)


def recovery(ctx: InvestigationContext) -> Recovery | None:
    """The experiment that shows that the fix works, if there is one."""
    run = _judge(ctx)[0] if _changed_files(ctx) else None
    if run is None:
        return None
    return Recovery(
        value=_value(ctx, run),
        config=run.config,
        without_fix=_measured(ctx, ctx.record.base_sha, run.config),
        good=_good_and_bad(ctx, run.config)[0],
    )


def _tests(ctx: InvestigationContext) -> str:
    tests = ctx.record.fix_tests
    if tests is None or tests.tree != ctx.record.fix_tree:
        return "not run"
    return "passed" if tests.passed else "failed"


def _tests_problem(ctx: InvestigationContext) -> tuple[str, str] | None:
    if not ctx.project.test_command or (result := _tests(ctx)) == "passed":
        return None
    if result == "not run":
        return "The project's tests did not run on the final code.", "Call run_tests."
    return (
        "The project's tests failed on the fix branch, in a fresh checkout.",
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
    record = ctx.record
    if not record.fix_branch or ctx.fix_worktree is None:
        return "no fix branch: call start_fix and make changes first"
    if opened := opened_pull_request(ctx):
        return f"the pull request is open already: {opened['url']}. Finish and report."
    if not _changed_files(ctx):
        return "the fix branch has no changes compared to the main branch; make and verify a fix first"
    if ctx.fix_branch_moved():
        return f"{record.fix_branch} was changed outside this run, and that code was not measured. Finish and report."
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
    record = ctx.record
    if not record.fix_tree:
        return []
    return [path for _, path in gitutil.changed_paths(ctx.repo, record.base_sha, record.fix_tree)]


def measured_lines(ctx: InvestigationContext) -> list[str]:
    """The facts behind a pull request, for the person who decides on it."""
    metric, base = ctx.project.metric, ctx.record.base_sha
    lines = [earlier] if (earlier := _earlier_drop(ctx)) else []
    files = _changed_files(ctx)
    runs = _final_runs(ctx) if files else []

    def shown(value: float | None, ref: str, config: str) -> str:
        return (
            _shown(value) if value is not None else "failed" if _failed(ctx, ref, config) else "not measured"
        )

    for run in runs:
        config = run.config
        good, _ = _good_and_bad(ctx, config)
        lines.append(
            f"The fix: `{metric}` {shown(_measured(ctx, base, config), base, config)} → "
            f"{shown(_value(ctx, run), run.sha, config)} with config `{config}`"
            + (f" (good commit: {_shown(good)})" if good is not None else "")
        )
    if files:
        lines.append(f"Files changed: {', '.join(files)}")
        has_tests = ctx.project.test_command
        lines.append(
            f"Tests on this code: {_tests(ctx) if has_tests else 'not run, the project has no test command'}"
        )
    proven = proven_commits(ctx)
    for sha in proven:
        before, after = _first_drop(ctx, sha)
        lines.append(
            f"Commit `{sha[:7]}` ({_subject(ctx, sha)}): `{metric}` {_shown(before)} → {_shown(after)}"
        )
    if not proven:
        lines.append(f"{NO_COMMIT} Any commit named elsewhere is a guess.")
    elif len(proven) > 1:
        lines.append("More than one commit made the metric worse, so none is singled out.")
    return lines


def measured_section(ctx: InvestigationContext) -> str:
    facts = "\n".join(f"- {line}" for line in measured_lines(ctx))
    return f"## Measured by Culprit\n\nTaken from the recorded runs, not written by the model.\n\n{facts}\n"


def team_facts(ctx: InvestigationContext) -> list[str]:
    """What the run recorded, for a message whose text the model wrote."""
    lines, opened = measured_lines(ctx), opened_pull_request(ctx)
    if _changed_files(ctx):
        lines += [f"The fix is not verified: {reason}" for reason, _ in fix_problems(ctx)]
    failed = (ctx.record.pull_request or {}).get("error")
    pull_request = opened["url"] if opened else f"not opened ({failed})" if failed else "not opened"
    return [*lines, f"Pull request: {pull_request}"]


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
        elif math.isnan(value) or not _is_back(ctx, value, good, bad):
            verdict = "bad"
        else:
            verdict = "fixed" if on_fix else "good"
        ref = ctx.record.fix_branch if on_fix and ctx.record.fix_branch else e.sha[:7]
        items.append(EvidenceItem(ref=ref, metric_value=value, verdict=verdict, config=e.config))
    return items


def _name_commit(ctx: InvestigationContext, suggested: str | None) -> tuple[str | None, str | None]:
    """(the commit that the measurements single out, why it is not simply the one that the model suggested)"""
    proven, said = proven_commits(ctx), (suggested or "").strip()
    sha = re.search(r"\b[0-9a-f]{7,40}\b", said)  # "commit abc1234: its subject" means abc1234
    ref = sha.group() if sha else next(iter(said.split()), None)
    problem = commit_problem(ctx, ref) if ref else None
    if ref and not problem and len(proven) == 1:
        return proven[0], None
    doubt = f"The model suggested `{said}`" if ref else "The model named no commit"
    doubt += f", but {problem}." if problem else "."
    if not proven:
        return None, f"{NO_COMMIT} {doubt}"
    commits = " and ".join(f"`{sha[:7]}`" for sha in proven)
    return proven[0] if len(proven) == 1 else None, f"{doubt} The measurements point to {commits}."


def settle_report(ctx: InvestigationContext, draft: IncidentReport) -> IncidentReport:
    """Replace every claim of the model that the run recorded, and mark what the measurements do not show."""
    window, metric, earlier = _window(ctx), ctx.project.metric, _earlier_drop(ctx)

    sha, doubt = _name_commit(ctx, draft.culprit_commit)
    not_proven = [doubt] if doubt else []
    if sha is None and (same := _same_at_both_ends(ctx)):
        not_proven.append(same)
    if earlier:
        not_proven.append(earlier)
    subject = _subject(ctx, sha) if sha else None
    before, after = (_first_drop(ctx, sha) if sha else None) or (None, None)

    files, fix_summary, recovered = _changed_files(ctx), draft.fix_summary, recovery(ctx)
    if not files:
        fix_summary = f"No files were changed. {fix_summary}"
    else:
        if problems := fix_problems(ctx):
            not_proven += [reason for reason, _ in problems]
            fix_summary = f"Not verified: {fix_summary}"
        if recovered and recovered.good is not None and _worse(ctx, recovered.good, recovered.value):
            not_proven.append(f"The recovery is partial: `{metric}` is {recovered.value} {recovered}.")

    sure = draft.confidence == "high"
    cause = f" caused by {sha[:7]}: {subject}" if sha else ": no commit is singled out"
    # "tests/test_x.py::test_order" is a test in tests/test_x.py
    guard = str(PurePosixPath((draft.guard_test or "").split("::")[0].replace("\\", "/")))
    return draft.model_copy(
        update={
            "title": f"{metric} regression{cause}",
            "metric": metric,
            "baseline_value": window.baseline_value if window else before,
            "regressed_value": window.regressed_value if window else after,
            "recovered_value": recovered.value if recovered else None,
            "recovery": recovered,
            "culprit_commit": sha[:7] if sha else None,
            "culprit_subject": subject,
            "root_cause": f"Not proven by measurements: {draft.root_cause}" if doubt else draft.root_cause,
            "evidence": _evidence(ctx),
            "fix_summary": fix_summary,
            "files_changed": files,
            "guard_test": guard if guard in files and TEST_FILE.search(guard) else None,
            "pull_request": (opened_pull_request(ctx) or {}).get("url"),
            "confidence": "low" if doubt else "medium" if earlier and sure else draft.confidence,
            "not_proven": not_proven,
        }
    )
