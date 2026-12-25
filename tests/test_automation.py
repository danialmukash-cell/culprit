"""The autonomous trigger: nightly record → regression → Culprit starts once → human contacted for approval."""

import json
import subprocess
import time
from pathlib import Path

import pytest

from culprit import gitutil
from culprit.adapters.metric_store import JsonMetricStore
from culprit.automation import _state_path, check_and_trigger, record_nightly
from culprit.demo.scenarios import generate_scenario
from culprit.models import MetricRun, RunStatus
from culprit.service import RunManager
from culprit.settings import Settings


def test_record_nightly_appends_a_real_measurement(tmp_path: Path):
    repo = Path(
        generate_scenario("churn", tmp_path / "churn-model", quiet=True, drop_latest_nightly=True)["path"]
    )
    store = JsonMetricStore(repo / "nightly" / "metrics_history.json")
    before = store.list_runs()
    run = record_nightly(repo)
    after = store.list_runs()
    assert len(after) == len(before) + 1
    assert run.config == "full" and run.commit == gitutil.resolve_sha(repo, "HEAD")
    assert abs(run.metrics["f1"] - 0.6624) < 0.02  # HEAD is the broken commit
    assert gitutil.run_git(repo, "status", "--porcelain", "--untracked-files=no") == ""  # repo untouched


def test_trigger_flow_starts_once_and_contacts_the_human_only_for_approval(
    tmp_path: Path, offline_settings: Settings
):
    repo = Path(
        generate_scenario("churn", tmp_path / "churn-model", quiet=True, drop_latest_nightly=True)["path"]
    )

    # Before tonight's nightly run there is nothing to do.
    assert check_and_trigger(repo, offline_settings)["status"] == "no_regression"

    record_nightly(repo)
    outcome = check_and_trigger(repo, offline_settings, channel="#ml-alerts", wait=True)
    assert outcome["status"] == "started" and outcome["run_status"] == "awaiting_human"
    assert "culprit resume" in outcome["approval_command"]
    assert outcome["notification"]["delivered"] is True and outcome["notification"]["mode"] == "local"
    run_id = outcome["run_id"]
    notifications = Path(offline_settings.runs_dir) / run_id / "notifications.jsonl"
    note = json.loads(notifications.read_text(encoding="utf-8").splitlines()[-1])
    assert "needs your approval" in note["text"] and run_id in note["text"]
    assert "The fix: `f1`" in note["text"]  # the measurements, not only the title that the model wrote

    # The same window is never investigated twice.
    again = check_and_trigger(repo, offline_settings)
    assert again["status"] == "already_handled" and again["run_id"] == run_id

    # The human approves later, from another process.
    mgr = RunManager(offline_settings)
    record = mgr.respond(run_id, {"decision": "approve"}, background=False)
    assert record.status == RunStatus.COMPLETED and record.report is not None
    gitutil.run_git(repo, "branch", "-D", record.fix_branch, check=False)


def test_trigger_state_is_per_repository(tmp_path: Path, offline_settings: Settings):
    a = _state_path(Path(offline_settings.runs_dir), tmp_path / "a")
    b = _state_path(Path(offline_settings.runs_dir), tmp_path / "b")
    assert a != b and a.parent == b.parent


# -- small repository, no model training -----------------------------------------------------------------


@pytest.fixture
def regressed_repo(tiny_repo: Path) -> Path:
    """The nightly job has seen both commits of the tiny repository: f1 0.9 -> 0.5."""
    store = JsonMetricStore(tiny_repo / "nightly" / "metrics_history.json")
    for i, (ref, value) in enumerate((("HEAD~1", 0.9), ("HEAD", 0.5)), 1):
        store.append(
            MetricRun(
                run_id=f"n{i}",
                timestamp=f"2026-09-0{i}T02:00:00+00:00",
                commit=gitutil.resolve_sha(tiny_repo, ref),
                metrics={"f1": value},
            )
        )
    return tiny_repo


def test_a_refused_start_does_not_use_up_the_window(regressed_repo: Path, offline_settings: Settings):
    offline_settings.model_provider = "nonsense"
    with pytest.raises(RuntimeError, match="unknown CULPRIT_MODEL_PROVIDER"):
        check_and_trigger(regressed_repo, offline_settings)
    assert RunManager(offline_settings).list_runs() == []  # no orphaned queued run either

    offline_settings.model_provider = "scripted"
    outcome = check_and_trigger(regressed_repo, offline_settings)
    assert outcome["status"] == "started" and outcome["run_status"] == "completed", outcome
    assert check_and_trigger(regressed_repo, offline_settings)["status"] == "already_handled"


def test_a_crash_in_start_does_not_use_up_the_window(
    regressed_repo: Path, offline_settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    def crash(self, run_id, background=True):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(RunManager, "start", crash)
        with pytest.raises(OSError, match="disk full"):
            check_and_trigger(regressed_repo, offline_settings)
    assert check_and_trigger(regressed_repo, offline_settings)["status"] == "started"


@pytest.mark.parametrize(
    ("recorded", "expected"), [(RunStatus.QUEUED, "started"), (RunStatus.FAILED, "already_handled")]
)
def test_only_a_run_that_never_started_is_not_handled(
    regressed_repo: Path, offline_settings: Settings, recorded: RunStatus, expected: str
):
    """State files written by earlier versions may name a run that was created but never started."""
    mgr = RunManager(offline_settings)
    record = mgr.create_run(regressed_repo)
    record.status = recorded
    (mgr.runs_dir / record.run_id / "run.json").write_text(record.model_dump_json(), encoding="utf-8")
    good, bad = (gitutil.resolve_sha(regressed_repo, ref)[:12] for ref in ("HEAD~1", "HEAD"))
    state = _state_path(mgr.runs_dir, regressed_repo.resolve())
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"handled": {f"{good}..{bad}": record.run_id}}), encoding="utf-8")

    outcome = check_and_trigger(regressed_repo, offline_settings)
    assert outcome["status"] == expected
    assert (outcome["run_id"] == record.run_id) is (expected == "already_handled")


def test_record_nightly_refuses_a_nan_metric(tiny_repo: Path):
    (tiny_repo / "metrics.json").write_text('{"f1": NaN, "auc": 0.7}', encoding="utf-8")
    gitutil.commit_all(tiny_repo, "diverged")
    with pytest.raises(RuntimeError, match="'f1' is NaN"):
        record_nightly(tiny_repo)
    assert not (tiny_repo / "nightly").exists()  # nothing was recorded

    (tiny_repo / "metrics.json").write_text('{"f1": 0.8, "val_loss": NaN}', encoding="utf-8")
    gitutil.commit_all(tiny_repo, "only the loss diverged")
    assert record_nightly(tiny_repo).metrics == {"f1": 0.8}


def test_record_nightly_timeout_is_enforced(tiny_repo: Path):
    with (tiny_repo / ".culprit.yaml").open("a", encoding="utf-8") as fh:
        fh.write("experiment_timeout_s: 1\n")
    (tiny_repo / "exp.py").write_text("import time\ntime.sleep(12)\n", encoding="utf-8")
    gitutil.commit_all(tiny_repo, "hang")
    started = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        record_nightly(tiny_repo)
    assert time.time() - started < 8


def test_record_nightly_reports_undecodable_output(tiny_repo: Path):
    (tiny_repo / "exp.py").write_text(
        "import sys\nsys.stderr.buffer.write(b'\\xff boom')\nsys.exit(1)\n", encoding="utf-8"
    )
    gitutil.commit_all(tiny_repo, "crash")
    with pytest.raises(RuntimeError, match="boom"):
        record_nightly(tiny_repo)


def test_a_nan_night_leaves_a_run_that_can_be_read_back(tiny_repo: Path, offline_settings: Settings):
    store = JsonMetricStore(tiny_repo / "nightly" / "metrics_history.json")
    shas = gitutil.run_git(tiny_repo, "log", "--reverse", "--format=%H").splitlines()
    for sha, value in zip(shas, (0.9, float("nan"))):
        run = MetricRun(run_id=f"n-{sha[:7]}", timestamp="2026-01-01", commit=sha, metrics={"f1": value})
        store.append(run)

    run_id = check_and_trigger(tiny_repo, offline_settings)["run_id"]
    manager = RunManager(offline_settings)
    record = manager.get(run_id)
    assert record.status == RunStatus.COMPLETED, record.error
    assert (record.report.baseline_value, record.report.regressed_value) == (0.9, None)
    assert [r.run_id for r in manager.list_runs()] == [run_id]
    assert "**0.9 → n/a**" in manager.report_markdown(run_id)
