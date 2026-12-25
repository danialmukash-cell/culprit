"""Shared fixtures: a generated demo repository and an offline (scripted) Culprit configuration."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from culprit.demo.generator import generate
from culprit.settings import Settings


@pytest.fixture(scope="session")
def demo_repo(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Generate the demo repository once per test session (it trains a few tiny models)."""
    dest = tmp_path_factory.mktemp("repo") / "churn-model"
    return generate(dest, quiet=True)


@pytest.fixture
def offline_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings that never touch the network: scripted model, local PR/notification adapters."""
    monkeypatch.setenv("CULPRIT_MODEL_PROVIDER", "scripted")
    monkeypatch.setenv("CULPRIT_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("CULPRIT_AUTO_APPROVE", raising=False)
    monkeypatch.delenv("CULPRIT_MAX_EXPERIMENTS", raising=False)
    return Settings()


@pytest.fixture
def manager(offline_settings: Settings):
    from culprit.service import RunManager

    return RunManager(offline_settings)


@pytest.fixture
def tiny_repo(tmp_path: Path) -> Path:
    """A two-commit repository whose "experiment" copies ``metrics.json``: no model training, f1 0.9 -> 0.5."""
    from culprit import gitutil

    repo = tmp_path / "tiny"
    repo.mkdir()
    gitutil.run_git(repo, "init", "-q", "-b", "main")
    gitutil.run_git(repo, "config", "core.autocrlf", "false")
    (repo / ".culprit.yaml").write_text(
        'metric: f1\nexperiment_command: "python exp.py {config} {out}"\n', encoding="utf-8"
    )
    (repo / "exp.py").write_text(
        'import shutil, sys\nshutil.copy("metrics.json", sys.argv[2])\n', encoding="utf-8"
    )
    for value in (0.9, 0.5):
        (repo / "metrics.json").write_text(json.dumps({"f1": value}), encoding="utf-8")
        gitutil.commit_all(repo, f"f1 {value}")
    return repo


@pytest.fixture
def tiny_ctx(tiny_repo: Path, offline_settings: Settings, tmp_path: Path):
    from culprit.adapters.github import LocalPullRequests
    from culprit.adapters.metric_store import JsonMetricStore
    from culprit.adapters.slack import LocalNotifier
    from culprit.context import InvestigationContext, load_project_config
    from culprit.models import RunRecord

    project = load_project_config(tiny_repo)
    run_dir = tmp_path / "run"
    return InvestigationContext(
        record=RunRecord(run_id="tiny", repo_path=str(tiny_repo), metric=project.metric),
        repo=tiny_repo,
        run_dir=run_dir,
        project=project,
        settings=offline_settings,
        metric_store=JsonMetricStore(tiny_repo / project.metrics_history),
        pr_client=LocalPullRequests(run_dir),
        notifier=LocalNotifier(run_dir),
    )


@pytest.fixture(autouse=True)
def _quiet_strands_logs():
    import logging

    logging.getLogger("strands").setLevel(logging.WARNING)
    yield


def pytest_configure(config: pytest.Config) -> None:
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
