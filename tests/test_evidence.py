"""Claims need measurements: what the code itself refuses, whatever the model says."""

import json
from pathlib import Path

import pytest
from scripted_runs import use_policy, wants_report

from culprit import gitutil
from culprit.agents.scripted_model import AssistantTurn, ToolCall, observed_calls
from culprit.context import InvestigationContext
from culprit.evidence import settle_report
from culprit.models import IncidentReport, RunRecord, RunStatus
from culprit.tools.investigation import InvestigationTools

PASS, FAIL = 'python -c "raise SystemExit(0)"', 'python -c "raise SystemExit(1)"'


def commit_value(repo: Path, value: float, subject: str = "") -> str:
    (repo / "metrics.json").write_text(json.dumps({"f1": value}), encoding="utf-8")
    (repo / "log.txt").write_text(subject or str(value), encoding="utf-8")  # two commits may measure the same
    return gitutil.commit_all(repo, subject or f"f1 {value}")


def record_history(repo: Path, **nights: float) -> None:
    """``sha=value`` pairs, oldest first."""
    runs = [
        {"run_id": f"n{i}", "timestamp": f"2026-12-0{i + 1}", "commit": sha, "metrics": {"f1": value}}
        for i, (sha, value) in enumerate(nights.items())
    ]
    (repo / "nightly").mkdir(exist_ok=True)
    (repo / "nightly" / "metrics_history.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")


def start_fix(tools: InvestigationTools, value: float | None = 0.9) -> str:
    branch = tools.start_fix()["branch"]
    if value is not None:
        tools.write_file("metrics.json", json.dumps({"f1": value}))
    return branch


def draft(**claims) -> IncidentReport:
    """What a model that invents everything would send."""
    invented = {
        "title": "f1 restored",
        "metric": "f1",
        "baseline_value": 0.99,
        "regressed_value": 0.11,
        "recovered_value": 0.95,
        "culprit_commit": None,
        "culprit_subject": "invented subject",
        "root_cause": "an invented cause",
        "evidence": [{"ref": "abc1234", "metric_value": 0.42, "verdict": "bad"}],
        "fix_summary": "an invented fix",
        "files_changed": ["invented.py"],
        "guard_test": "tests/invented.py",
        "pull_request": "https://example.invalid/pull/1",
        "confidence": "high",
    }
    return IncidentReport(**{**invented, **claims})


@pytest.fixture
def tools(tiny_ctx: InvestigationContext) -> InvestigationTools:
    return InvestigationTools(tiny_ctx)


def head(ctx: InvestigationContext, ref: str = "HEAD") -> str:
    return gitutil.resolve_sha(ctx.repo, ref)


# -- pull request ----------------------------------------------------------------------------------------


def refused(tools: InvestigationTools) -> str:
    """The reason for the refusal. Nothing may have been committed or opened."""
    ctx = tools.ctx
    before = gitutil.resolve_sha(ctx.fix_worktree, "HEAD")
    result = tools.open_pull_request("fix: f1 restored", "f1 0.5 -> 0.95, verified")
    assert "error" in result and ctx.record.pull_request is None, result
    assert gitutil.resolve_sha(ctx.fix_worktree, "HEAD") == before
    return result["error"]


def test_an_unmeasured_fix_gets_no_pull_request(tools: InvestigationTools):
    branch = start_fix(tools)
    reason = refused(tools)
    assert "never measured" in reason and branch in reason


def test_a_fix_needs_the_unfixed_code_to_compare_with(tools: InvestigationTools):
    branch = start_fix(tools)
    tools.run_experiment(branch)
    base = head(tools.ctx)[:12]
    assert base in refused(tools)  # tells the model what to measure
    tools.run_experiment(base)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


@pytest.mark.parametrize("value", [0.5, 0.52, 0.3])
def test_a_fix_that_does_not_improve_the_metric_gets_no_pull_request(tools: InvestigationTools, value):
    tools.run_experiment("HEAD")
    branch = start_fix(tools, value)
    tools.write_file("model.py", "x = 1\n")
    tools.run_experiment(branch)
    assert f"{value}" in refused(tools)


def test_lower_is_better_metrics_are_compared_the_right_way(tools: InvestigationTools):
    tools.ctx.project.higher_is_better = False
    tools.run_experiment("HEAD")
    branch = start_fix(tools, 0.9)
    tools.run_experiment(branch)
    refused(tools)
    tools.write_file("metrics.json", '{"f1": 0.2}')
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_partial_recovery_gets_no_pull_request(tools: InvestigationTools):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    tools.run_experiment(good)
    tools.run_experiment(bad)
    tools.run_experiment(start_fix(tools, 0.6))
    reason = refused(tools)
    assert "0.6" in reason and "0.9" in reason


def test_a_fix_for_something_that_is_not_broken_gets_no_pull_request(tools: InvestigationTools):
    """Main has recovered since: the fix branch measures well because its starting point already does."""
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    commit_value(tools.ctx.repo, 0.9, "somebody else fixed it")
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    for ref in (good, bad, "HEAD"):
        tools.run_experiment(ref)
    tools.run_experiment(start_fix(tools, 0.95))
    assert "nothing to fix" in refused(tools)


def test_the_measurement_must_be_of_the_final_code(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools.write_file("model.py", "x = 1\n")
    assert "model.py" in refused(tools)
    tools.run_experiment(branch)
    tools.write_file("tests/test_guard.py", "def test_guard():\n    assert True\n")  # changes no metric
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_file_that_only_sounds_like_a_test_counts_as_code(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    tools.write_file("latest_model.py", "x = 1\n")
    tools.write_file("tests/data.json", "{}\n")
    reason = refused(tools)
    assert "latest_model.py" in reason and "tests/data.json" in reason


def test_a_crash_on_the_fix_branch_is_not_a_measurement(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    (tools.ctx.fix_worktree / "metrics.json").unlink()
    tools.run_experiment(branch)
    assert "failed" in refused(tools)


def test_every_config_that_was_compared_must_improve(tools: InvestigationTools):
    tools.run_experiment("HEAD", config="smoke")
    tools.run_experiment("HEAD", config="full")
    branch = start_fix(tools)
    tools.run_experiment(branch, config="smoke")
    tools.write_file("tests/test_guard.py", "")
    (tools.ctx.fix_worktree / "metrics.json").write_text('{"f1": 0.5}', encoding="utf-8")
    tools.run_experiment(branch, config="full")
    assert "full" in refused(tools)


def test_failing_missing_or_outdated_tests_block_the_pull_request(tools: InvestigationTools):
    tools.ctx.project.test_command = FAIL
    tools.run_tests()  # on the main checkout: says nothing about the fix
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    assert "run_tests" in refused(tools)
    tools.run_tests()
    assert "failed" in refused(tools)
    tools.ctx.project.test_command = PASS
    tools.run_tests()
    tools.write_file("tests/test_guard.py", "def test_guard():\n    assert False\n")
    assert "run_tests" in refused(tools)
    tools.run_tests()
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_refusal_names_everything_that_is_missing(tools: InvestigationTools):
    tools.ctx.project.test_command = PASS
    start_fix(tools)
    reason = refused(tools)
    assert "run_experiment" in reason and "run_tests" in reason


def test_a_metric_that_became_nan_needs_the_good_value_to_judge_the_fix(tools: InvestigationTools):
    good = head(tools.ctx)
    bad = commit_value(tools.ctx.repo, float("nan"), "diverges")
    record_history(tools.ctx.repo, **{good: 0.5, bad: float("nan")})
    tools.get_metric_history()
    tools.run_experiment(bad)
    branch = start_fix(tools, 0.1)
    tools.run_experiment(branch)
    assert good[:12] in refused(tools)
    tools.run_experiment(good)
    assert "0.1" in refused(tools)  # a number again, but far from the good one
    tools.write_file("metrics.json", '{"f1": 0.49}')
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_the_pull_request_carries_the_measurements(tools: InvestigationTools):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    tools.run_experiment(bad)
    tools.run_experiment(start_fix(tools))
    path = Path(tools.open_pull_request("fix", "Broken by deadbeef, f1 is 0.99 now.")["path"])
    text = path.read_text(encoding="utf-8")
    assert "0.5" in text and "0.9" in text and "no test command" in text.lower()
    assert "No commit is proven" in text  # the parent was not measured
    assert good[:7] not in text


def test_the_loop_guard_lets_a_changed_fix_be_tested_again(tools: InvestigationTools):
    from types import SimpleNamespace

    from culprit.hooks import LoopGuardHook

    guard = LoopGuardHook(tools.ctx, max_repeats=1)
    start_fix(tools)

    def call(name: str, **tool_input):
        event = SimpleNamespace(
            tool_use={"name": name, "toolUseId": "x", "input": tool_input}, cancel_tool=None
        )
        guard.before_tool_call(event)
        return event.cancel_tool

    assert call("run_tests") is None
    assert call("run_tests")
    tools.write_file("model.py", "x = 1\n")
    assert call("run_tests") is None  # other code: the result can change
    assert call("write_file", path="a", content="b") is None
    tools.write_file("a", "b")
    assert call("write_file", path="a", content="b")  # writing the same again is still a loop


# -- culprit ---------------------------------------------------------------------------------------------


def settle(tools: InvestigationTools, ref: str | None) -> IncidentReport:
    return settle_report(tools.ctx, draft(culprit_commit=ref))


def test_a_measured_drop_from_the_parent_names_the_commit(tools: InvestigationTools):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    tools.run_experiment(good)
    tools.run_experiment(bad)
    report = settle(tools, bad)
    assert (report.culprit_commit, report.culprit_subject) == (bad[:7], "f1 0.5")
    assert report.title == "f1 restored" and report.confidence == "high" and report.not_proven == []
    assert report.root_cause == "an invented cause"  # the explanation stays the model's own


@pytest.mark.parametrize("measure", [[], ["HEAD"], ["HEAD~1"]], ids=["nothing", "commit", "parent"])
def test_an_unmeasured_commit_is_not_named(tools: InvestigationTools, measure):
    for ref in measure:
        tools.run_experiment(ref)
    bad = head(tools.ctx)
    report = settle(tools, bad)
    assert report.culprit_commit is None and report.culprit_subject is None
    assert report.confidence == "low"
    assert bad[:7] in report.not_proven[0] and "measured" in report.not_proven[0]
    assert "no commit" in report.title.lower()
    assert report.root_cause.startswith("Not proven")


@pytest.mark.parametrize("value", [0.5, 0.48, 0.9])
def test_a_commit_without_a_drop_is_not_named(tools: InvestigationTools, value):
    commit_value(tools.ctx.repo, value, "innocent")
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    report = settle(tools, "HEAD")
    assert report.culprit_commit is None
    assert "0.5" in report.not_proven[0] and str(value) in report.not_proven[0]


def test_commits_measured_with_different_configs_are_not_compared(tools: InvestigationTools):
    tools.run_experiment("HEAD~1", config="full")
    tools.run_experiment("HEAD", config="smoke")
    assert settle(tools, "HEAD").culprit_commit is None


def test_a_merge_is_only_blamed_when_every_parent_is_good(tools: InvestigationTools):
    repo = tools.ctx.repo
    gitutil.run_git(repo, "checkout", "-q", "-b", "feature", "HEAD~1")
    side = commit_value(repo, 0.5, "breaks it")
    gitutil.run_git(repo, "checkout", "-q", "-b", "trunk", "HEAD~1")
    commit_value(repo, 0.9, "innocent")
    gitutil.run_git(
        repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "-q", "-X", "theirs",
        "-m", "merge feature", "feature",
    )  # fmt: skip
    for ref in ("HEAD", "HEAD^1"):
        tools.run_experiment(ref)
    assert settle(tools, "HEAD").culprit_commit is None  # the other parent is not measured
    tools.run_experiment("HEAD^2")
    assert settle(tools, "HEAD").culprit_commit is None  # it was broken before the merge
    tools.run_experiment(f"{side}^")
    assert settle(tools, side).culprit_commit == side[:7]


def test_a_commit_that_makes_the_metric_nan_can_be_named(tools: InvestigationTools):
    bad = commit_value(tools.ctx.repo, float("nan"), "diverges")
    after = commit_value(tools.ctx.repo, float("nan"), "innocent")
    for ref in ("HEAD~2", bad, after):
        tools.run_experiment(ref)
    assert settle(tools, bad).culprit_commit == bad[:7]
    assert settle(tools, after).culprit_commit is None


def test_a_crash_is_not_a_drop(tools: InvestigationTools):
    (tools.ctx.repo / "metrics.json").unlink()
    broken = gitutil.commit_all(tools.ctx.repo, "does not run")
    tools.run_experiment("HEAD~1")
    tools.run_experiment(broken)
    assert settle(tools, broken).culprit_commit is None


@pytest.mark.parametrize("ref", ["deadbeef", "--output=x", "not a commit"])
def test_something_that_is_not_a_commit_is_not_named(tools: InvestigationTools, ref):
    assert settle(tools, ref).culprit_commit is None


def test_the_first_commit_of_a_repository_has_nothing_to_compare_with(tools: InvestigationTools):
    tools.run_experiment("HEAD~1")
    assert settle(tools, "HEAD~1").culprit_commit is None


def test_a_message_to_the_team_says_when_no_commit_is_proven(tools: InvestigationTools):
    tools.notify("#ml-alerts", "deadbeef broke it")
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    tools.notify("#ml-alerts", "found it")
    first, second = (n["message"] for n in tools.ctx.record.notifications)
    assert first.startswith("deadbeef broke it") and "No commit is proven" in first
    assert second == "found it"


# -- report ----------------------------------------------------------------------------------------------


def test_the_report_holds_measurements_not_claims(tools: InvestigationTools):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    record_history(tools.ctx.repo, **{good: 0.91, bad: 0.51})
    tools.get_metric_history()
    tools.run_experiment(good)
    tools.run_experiment(bad)
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools.write_file("tests/test_guard.py", "")
    pr = tools.open_pull_request("fix", "body")
    report = settle_report(tools.ctx, draft(culprit_commit=bad, guard_test="tests/test_guard.py"))
    assert [(e.ref, e.metric_value, e.verdict) for e in report.evidence] == [
        (good[:7], 0.9, "good"),
        (bad[:7], 0.5, "bad"),
        (branch, 0.9, "fixed"),
    ]
    assert (report.baseline_value, report.regressed_value, report.recovered_value) == (0.91, 0.51, 0.9)
    assert report.files_changed == ["metrics.json", "tests/test_guard.py"]
    assert report.guard_test == "tests/test_guard.py"
    assert report.pull_request == pr["url"]
    assert report.not_proven == []


def test_a_report_without_any_measurement_claims_nothing(tools: InvestigationTools):
    report = settle(tools, None)
    assert report.evidence == [] and report.files_changed == []
    assert report.baseline_value is report.regressed_value is report.recovered_value is None
    assert report.guard_test is None and report.pull_request is None
    assert not any("run_" in reason for reason in report.not_proven)
    assert report.confidence == "low" and report.not_proven
    assert report.fix_summary.startswith("No files were changed")


def test_an_unverified_fix_is_reported_as_such(tools: InvestigationTools):
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools, 0.52))
    report = settle(tools, "HEAD")
    assert report.culprit_commit and report.recovered_value is None
    assert any("0.52" in reason for reason in report.not_proven)
    assert not any("run_experiment" in reason for reason in report.not_proven)  # that is advice for the model
    assert report.fix_summary.startswith("Not verified")


def test_the_model_does_not_see_the_fields_it_cannot_fill():
    from strands.tools.structured_output import convert_pydantic_to_tool_spec

    schema = convert_pydantic_to_tool_spec(IncidentReport)["inputSchema"]["json"]
    assert "not_proven" not in schema["properties"]
    assert "culprit_commit" not in schema["required"]  # naming a commit must be optional


def test_older_reports_still_load():
    old = draft(culprit_commit="abc1234").model_dump()
    del old["not_proven"]
    assert IncidentReport.model_validate(old).culprit_commit == "abc1234"


# -- whole runs ------------------------------------------------------------------------------------------


def test_a_run_that_measures_nothing_ends_without_a_pull_request(tiny_repo, manager, monkeypatch):
    with (tiny_repo / ".culprit.yaml").open("a", encoding="utf-8") as fh:
        fh.write(f"test_command: '{FAIL}'\n")
    gitutil.commit_all(tiny_repo, "tests")

    def invents(messages, tool_specs):
        if wants_report(tool_specs):
            claim = draft(culprit_commit=head_sha).model_dump(exclude={"not_proven"})
            return AssistantTurn(None, [ToolCall("IncidentReport", claim)])
        steps = [
            ("start_fix", {}),
            ("write_file", {"path": "note.txt", "content": "does nothing\n"}),
            ("run_tests", {}),
            ("open_pull_request", {"title": "fix: f1 restored", "body": "0.5 -> 0.95, verified"}),
        ]
        done = [call.name for call in observed_calls(messages)]
        return next(
            (AssistantTurn(None, [ToolCall(*s)]) for s in steps if s[0] not in done), AssistantTurn("x")
        )

    head_sha = gitutil.resolve_sha(tiny_repo, "HEAD")
    use_policy(monkeypatch, invents)
    run_id = manager.create_run(tiny_repo).run_id
    record = manager.run_to_completion(run_id, lambda pending: pytest.fail("a human was asked to approve it"))
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.pull_request is None and record.report.culprit_commit is None
    text = manager.report_markdown(run_id)
    assert "## Not proven" in text and "0.95" not in text and "0.42" not in text


def test_a_cause_outside_the_code_blames_no_commit(tiny_repo, manager):
    """The history says 0.9 -> 0.5, but today every commit measures 0.5."""
    shas = [commit_value(tiny_repo, 0.5, f"change {i}") for i in range(8)]
    record_history(tiny_repo, **{shas[0]: 0.9, shas[-1]: 0.5})
    record = manager.start(manager.create_run(tiny_repo).run_id, background=False)
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.report.culprit_commit is None and record.report.confidence == "low"
    assert len(record.experiments) == 2  # nothing to bisect: both ends measure the same
    assert not any(sha[:7] in record.report.title + record.summary for sha in shas[1:-1])
    assert "both" in record.summary
    assert "outside the code" in record.report.not_proven[1] and "0.5" in record.report.not_proven[1]


def test_the_human_sees_the_measurements_before_approving(tiny_repo, manager, monkeypatch):
    def measures(messages, tool_specs):
        if wants_report(tool_specs):
            claim = draft().model_dump(exclude={"not_proven"})
            return AssistantTurn(None, [ToolCall("IncidentReport", claim)])
        calls = observed_calls(messages)
        steps = [
            ToolCall("run_experiment", {"ref": "HEAD"}),
            ToolCall("start_fix", {}),
            ToolCall("write_file", {"path": "metrics.json", "content": '{"f1": 0.9}'}),
            ToolCall("run_experiment", {"ref": "fix"}),
            ToolCall("open_pull_request", {"title": "fix", "body": "trust me"}),
        ]
        return AssistantTurn(None, [steps[len(calls)]]) if len(calls) < len(steps) else AssistantTurn("done")

    use_policy(monkeypatch, measures)
    record = manager.start(manager.create_run(tiny_repo).run_id, background=False)
    assert record.status == RunStatus.AWAITING_HUMAN, record.error
    measured = "\n".join(record.pending_interrupts[0].reason["measured"])
    assert "0.5" in measured and "0.9" in measured and "No commit is proven" in measured
    record = manager.respond(record.run_id, {"decision": "approve"}, background=False)
    assert record.pull_request and record.report.recovered_value == 0.9


def test_records_from_before_this_check_still_load(tiny_ctx: InvestigationContext):
    InvestigationTools(tiny_ctx).run_experiment("HEAD")
    stored = json.loads((tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8"))
    for name in ("regression", "base_sha", "fix_edits", "fix_tests"):
        del stored[name]
    for name in ("after_edits", "diverged"):
        del stored["experiments"][0][name]
    record = RunRecord.model_validate(stored)
    assert record.fix_edits == [] and record.experiments[0].metrics == {"f1": 0.5}
