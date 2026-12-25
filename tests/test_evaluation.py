"""The generalization evaluator: scores runs against ground truth and re-verifies fixes itself."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from culprit import evaluation, gitutil
from culprit.evaluation import evaluate_scenario, format_summary, score_run
from culprit.models import IncidentReport, RunStatus
from culprit.settings import Settings
from culprit.tools.investigation import InvestigationTools

REQUIRED_KEYS = {
    "scenario",
    "run_id",
    "status",
    "expected_culprit",
    "predicted_culprit",
    "culprit_correct",
    "experiments",
    "tool_calls",
    "model_calls",
    "input_tokens",
    "output_tokens",
    "duration_s",
    "root_cause",
    "verified",
    "guard_test_added",
    "mechanism_mentioned",
    "success",
    "agent_reported",
}


def test_evaluator_scores_the_churn_golden_path(offline_settings: Settings, tmp_path: Path):
    result = evaluate_scenario("churn", offline_settings, dest=tmp_path / "churn-model")
    assert REQUIRED_KEYS <= set(result)
    assert result["culprit_correct"] is True and result["success"] is True
    v = result["verified"]
    assert v["metric_recovered"] is True and v["tests_pass_on_fix_branch"] is True
    assert v["culprit_file_touched"] is True and result["guard_test_added"] is True
    assert v["culprit_bracketed_by_experiments"] is True  # the culprit and its parent were both measured
    assert ".culprit-metrics" not in " ".join(v["files_changed"])  # experiment outputs never leak into the PR
    assert result["experiments"] == 5 and result["tool_calls"] > 10
    saved_path = Path(offline_settings.runs_dir) / result["run_id"] / "evaluation.json"
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved["success"] is True
    assert "SUCCESS             True" in format_summary(result)


def test_evaluator_is_honest_about_the_offline_policy_on_the_unseen_scenario(
    offline_settings: Settings, tmp_path: Path
):
    """The scripted policy can only bisect: correct culprit, no fix, no success — recorded as such."""
    result = evaluate_scenario("fraud", offline_settings, dest=tmp_path / "fraud-risk")
    assert result["culprit_correct"] is True  # bisection is generic
    assert result["success"] is False  # ...but there is no fix to verify
    v = result["verified"]
    assert v["fix_branch"] is None and v["metric_on_fix_branch"] is None and v["metric_recovered"] is False
    assert result["mechanism_mentioned"] is False
    assert "offline" in (result["root_cause"] or "").lower()


# -- small repository, no model training -----------------------------------------------------------------


@pytest.fixture
def solved_run(tiny_ctx, monkeypatch: pytest.MonkeyPatch):
    """A completed run on the tiny repository (default branch ``master``) and its ground truth."""
    repo = tiny_ctx.repo
    gitutil.run_git(repo, "branch", "-m", "main", "master")
    good, bad = gitutil.resolve_sha(repo, "HEAD~1"), gitutil.resolve_sha(repo, "HEAD")
    tools = InvestigationTools(tiny_ctx)
    tools.run_experiment(good)
    tools.run_experiment(bad)
    tools.start_fix()
    tools.write_file("metrics.json", '{"f1": 0.9}')
    tools.run_experiment("fix")
    tools.write_file("tests/test_guard.py", "def test_guard():\n    assert True\n")
    assert tools.open_pull_request("fix", "body").get("mode") == "local"
    record = tiny_ctx.record
    record.status = RunStatus.COMPLETED
    record.report = IncidentReport(
        title="t",
        metric="f1",
        baseline_value=0.9,
        regressed_value=0.5,
        culprit_commit=bad[:7],
        culprit_subject="f1 0.5",
        root_cause="r",
        fix_summary="s",
        confidence="high",
    )
    (tiny_ctx.run_dir / "project.json").write_text(tiny_ctx.project.model_dump_json(), encoding="utf-8")
    scenario = SimpleNamespace(
        title="tiny", mechanism_keywords=[], culprit_files=["metrics.json"], nightly_schedule=[0, 1]
    )
    monkeypatch.setattr(evaluation, "get_scenario", lambda key: scenario)
    truth = {
        "culprit": bad,
        "culprit_subject": "f1 0.5",
        "metric_good": 0.9,
        "metric_bad": 0.5,
        "commits": [{"sha": good}, {"sha": bad}],
    }
    return record, truth, tiny_ctx.run_dir


def test_score_uses_the_base_branch_of_the_run(solved_run):
    record, truth, run_dir = solved_run
    result = score_run(record, truth, "tiny", run_dir)
    assert result["verified"]["files_changed"] == ["metrics.json", "tests/test_guard.py"]
    assert result["verified"]["metric_recovered"] is True and result["pull_request_opened"] is True
    assert result["success"] is True, result


@pytest.mark.parametrize("pull_request", [None, {"mode": "failed", "error": "push rejected"}])
def test_a_fix_without_a_pull_request_is_not_a_success(solved_run, pull_request):
    record, truth, run_dir = solved_run
    record.pull_request = pull_request
    result = score_run(record, truth, "tiny", run_dir)
    assert result["verified"]["metric_recovered"] is True
    assert result["success"] is False and result["pull_request_opened"] is False


def test_a_timeout_means_not_measured(tiny_repo: Path, tmp_path: Path):
    (tiny_repo / "exp.py").write_text("import time\ntime.sleep(12)\n", encoding="utf-8")
    gitutil.commit_all(tiny_repo, "hang")
    project = {
        "metric": "f1",
        "experiment_command": "python exp.py {config} {out}",
        "default_config": "smoke",
        "experiment_timeout_s": 1,
    }
    started = time.time()
    assert evaluation._measure(tiny_repo, "HEAD", project, tmp_path / "scratch") is None
    assert time.time() - started < 8


def test_hanging_tests_do_not_count_as_passed(
    tiny_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(evaluation, "TEST_TIMEOUT_S", 1, raising=False)
    project = {"test_command": 'python -c "import time; time.sleep(12)"'}
    # None would mean "the project has no tests" and let the run succeed.
    assert evaluation._tests_pass(tiny_repo, "HEAD", project, tmp_path / "scratch") is False


def test_a_nan_metric_is_not_a_measurement(tiny_repo: Path, tmp_path: Path):
    (tiny_repo / "metrics.json").write_text('{"f1": NaN}', encoding="utf-8")
    gitutil.commit_all(tiny_repo, "diverged")
    project = {
        "metric": "f1",
        "experiment_command": "python exp.py {config} {out}",
        "default_config": "smoke",
    }
    assert evaluation._measure(tiny_repo, "HEAD", project, tmp_path / "scratch") is None
