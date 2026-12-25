"""Command-line behaviour around the run lifecycle (the investigation itself is covered elsewhere)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from scripted_runs import fix_policy, make_repo, use_policy
from typer.testing import CliRunner

from culprit import gitutil
from culprit import settings as settings_module
from culprit.cli import app
from culprit.models import RunStatus
from culprit.service import RunManager


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "repo")


@pytest.fixture(autouse=True)
def _restore_cached_settings(monkeypatch):
    monkeypatch.setattr(settings_module, "_settings", None)


def test_investigate_checks_the_provider_before_creating_a_run(manager, repo, monkeypatch):
    monkeypatch.setenv("CULPRIT_MODEL_PROVIDER", "nonsense")
    result = CliRunner().invoke(app, ["investigate", str(repo)])
    assert result.exit_code == 1 and "unknown CULPRIT_MODEL_PROVIDER" in str(result.exception)
    assert manager.list_runs() == []


def test_offline_flag_selects_the_scripted_model(manager, repo, monkeypatch):
    use_policy(monkeypatch)
    monkeypatch.setenv("CULPRIT_MODEL_PROVIDER", "nonsense")
    result = CliRunner().invoke(app, ["investigate", str(repo), "--offline", "--no-input"])
    assert result.exit_code == 3, result.output
    record = manager.list_runs()[0]
    assert record.status == RunStatus.AWAITING_HUMAN and record.model.startswith("scripted")
    assert "--offline" in result.output.split("Resume with")[1]

    result = CliRunner().invoke(app, ["resume", record.run_id, "--approve", "--offline"])
    assert result.exit_code == 0, result.output
    assert manager.get(record.run_id).status == RunStatus.COMPLETED


def test_serve_offline_reaches_the_web_app(offline_settings, monkeypatch):
    import uvicorn

    monkeypatch.setenv("CULPRIT_MODEL_PROVIDER", "bedrock")
    providers = []
    monkeypatch.setattr(
        uvicorn, "run", lambda *a, **k: providers.append(settings_module.get_settings().model_provider)
    )
    assert CliRunner().invoke(app, ["serve", "--offline"]).exit_code == 0
    assert CliRunner().invoke(app, ["serve"]).exit_code == 0
    assert providers == ["scripted", "bedrock"]


def test_resume_can_restart_a_failed_run(manager, repo, monkeypatch):
    def broken(messages, tool_specs):
        raise RuntimeError("ThrottlingException")

    use_policy(monkeypatch, broken)
    record = manager.start(manager.create_run(repo).run_id, background=False)
    assert record.status == RunStatus.FAILED
    use_policy(monkeypatch, fix_policy)
    result = CliRunner().invoke(app, ["resume", record.run_id, "--retry"])
    assert result.exit_code == 0, result.output
    assert manager.get(record.run_id).status == RunStatus.AWAITING_HUMAN


def test_failed_answer_is_reported_with_a_failing_exit_code(manager, repo, monkeypatch):
    use_policy(monkeypatch)
    record = manager.start(manager.create_run(repo).run_id, background=False)

    def broken(ctx):
        raise ImportError("no such provider package")

    monkeypatch.setattr("culprit.service.build_agent", broken)
    result = CliRunner().invoke(app, ["resume", record.run_id, "--approve"])
    assert result.exit_code == 1 and "no such provider package" in result.output
    assert manager.get(record.run_id).status == RunStatus.AWAITING_HUMAN


def test_clean_keeps_an_uncommitted_fix_unless_forced(manager: RunManager, repo, monkeypatch):
    use_policy(monkeypatch)
    record = manager.start(manager.create_run(repo).run_id, background=False)
    guard = Path(record.fix_worktree) / "guard.py"
    result = CliRunner().invoke(app, ["clean", record.run_id])
    assert result.exit_code == 1 and "--force" in result.output
    assert guard.exists()
    assert CliRunner().invoke(app, ["clean", record.run_id, "--force"]).exit_code == 0
    assert not guard.exists()


def test_unusable_nightly_result_is_a_message_not_a_traceback(tiny_repo: Path):
    (tiny_repo / "exp.py").write_text(
        "import sys\nsys.exit('ValueError: bad shape [/8, 3] in [/opt/ml/train.py]')\n", encoding="utf-8"
    )
    gitutil.commit_all(tiny_repo, "break the experiment")
    result = CliRunner().invoke(app, ["record-nightly", str(tiny_repo)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), result.exception
    # The brackets in the output are not Rich markup (the console wraps long lines).
    assert "bad shape [/8, 3] in [/opt/ml/train.py]" in " ".join(result.output.split())


TEXT = "make: *** [/build/train.mk:12: train] Error 1"  # Rich reads [/build...] as a closing tag


@pytest.mark.parametrize(
    "kind, data",
    [
        ("thought", {"text": TEXT}),
        ("tool_start", {"tool": "notify", "input": {"message": TEXT}}),
        ("tool_end", {"status": "error", "result_preview": TEXT}),
        ("tool_end", {"status": "error", "cancelled": TEXT}),
        ("experiment", {"status": "failed", "stderr_tail": TEXT}),
        ("pull_request", {"mode": "failed", "error": TEXT}),
        ("decision", {"decision": "reject", "tool": "notify", "comment": TEXT}),
        ("error", {"error": TEXT}),
        ("report", {"report": {"title": TEXT, "root_cause": "x", "fix_summary": "x"}}),
        ("report", {"report": {"title": "x", "root_cause": TEXT, "fix_summary": "x"}}),
        ("report", {"report": {"title": "x", "root_cause": "x", "fix_summary": TEXT}}),
    ],
)
def test_text_from_outside_is_printed_as_it_is(capsys, monkeypatch, kind, data):
    from rich.console import Console

    from culprit import cli
    from culprit.models import TraceEvent

    monkeypatch.setattr(cli, "console", Console(width=200))
    if kind == "report":
        rest = {"metric": "f1", "culprit_commit": None, "culprit_subject": None, "confidence": "low"}
        data = {"report": {**rest, **data["report"]}}
    cli._render(TraceEvent(seq=1, kind=kind, data=data))
    assert "[/build/train.mk:12: train]" in capsys.readouterr().out


def test_show_prints_the_report_as_it_is(manager, repo, monkeypatch):
    monkeypatch.setattr(RunManager, "report_markdown", lambda self, run_id: f"# {TEXT}")
    result = CliRunner().invoke(app, ["show", "some-run"])
    assert result.exit_code == 0, result.output
    assert "[/build/train.mk:12: train]" in result.output


def test_output_survives_a_console_that_cannot_encode_it(tmp_path: Path):
    env = {**os.environ, "PYTHONIOENCODING": "ascii:strict", "CULPRIT_MODEL_PROVIDER": "scripted"}
    done = subprocess.run(
        [sys.executable, "-m", "culprit.cli", "doctor"], cwd=tmp_path, env=env, capture_output=True
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")


def test_clean_refuses_a_run_that_is_executing(manager: RunManager, repo):
    record = manager.create_run(repo)
    record.status = RunStatus.RUNNING
    manager._write_record(record)
    result = CliRunner().invoke(app, ["clean", record.run_id])
    assert result.exit_code == 1 and "running" in result.output
    assert CliRunner().invoke(app, ["clean", record.run_id, "--force"]).exit_code == 0


def test_clean_mentions_an_uncommitted_fix_of_a_run_that_looks_alive(manager: RunManager, repo, monkeypatch):
    use_policy(monkeypatch)
    record = manager.start(manager.create_run(repo).run_id, background=False)
    record.status = RunStatus.RUNNING  # as after a crash
    manager._write_record(record)
    output = " ".join(CliRunner().invoke(app, ["clean", record.run_id]).output.split())
    assert "is running" in output and "uncommitted changes" in output


def test_clean_when_the_target_repository_is_gone(manager: RunManager, repo, tmp_path, monkeypatch):
    use_policy(monkeypatch)
    record = manager.start(manager.create_run(repo).run_id, background=False)
    repo.rename(tmp_path / "moved")
    result = CliRunner().invoke(app, ["clean", record.run_id])
    assert result.exit_code == 1 and "only copy" in " ".join(result.output.split())
    assert Path(record.fix_worktree).exists()
    result = CliRunner().invoke(app, ["clean", record.run_id, "--force", "--delete-branch"])
    assert result.exit_code == 0, result.exception
    assert "removed 2 worktree" in result.output and not Path(record.fix_worktree).exists()
