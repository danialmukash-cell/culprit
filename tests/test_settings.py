"""Environment parsing: malformed values, the temperature switch and where .env is looked up."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from culprit import settings as settings_module
from culprit.settings import Settings


@pytest.mark.parametrize(
    "raw, value, explicit",
    [
        (None, 0.2, False),
        ("", 0.2, False),
        ("0.7", 0.7, True),
        ("0", 0.0, True),
        ("none", None, False),
        (" None ", None, False),
        ("xyz", 0.2, False),
        ("nan", 0.2, False),
    ],
)
def test_temperature_values(monkeypatch, caplog, raw, value, explicit):
    monkeypatch.delenv("CULPRIT_MODEL_TEMPERATURE", raising=False)
    if raw is not None:
        monkeypatch.setenv("CULPRIT_MODEL_TEMPERATURE", raw)
    settings = Settings()
    assert settings.model_temperature == value
    assert settings.model_temperature_explicit is explicit
    assert ("CULPRIT_MODEL_TEMPERATURE" in caplog.text) is (raw in ("xyz", "nan"))


def test_malformed_integer_is_logged(monkeypatch, caplog):
    monkeypatch.setenv("CULPRIT_MAX_EXPERIMENTS", "ten")
    assert Settings().max_experiments == 10
    assert "CULPRIT_MAX_EXPERIMENTS" in caplog.text


def test_allowed_hosts_are_a_lower_cased_list(monkeypatch):
    monkeypatch.setenv("CULPRIT_ALLOWED_HOSTS", "Culprit.Example.com, 10.0.0.5,")
    assert Settings().allowed_hosts == ("culprit.example.com", "10.0.0.5")


def _max_experiments(script_dir: Path, cwd: Path, module_dir: Path) -> str:
    # A script file, not `python -c`: python-dotenv searches the CWD on its own when __main__ has no file.
    script = script_dir / "show.py"
    script.write_text("import settings\nprint(settings.Settings().max_experiments)\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CULPRIT_")}
    env["PYTHONPATH"] = str(module_dir)
    done = subprocess.run(
        [sys.executable, str(script)], cwd=cwd, env=env, capture_output=True, encoding="utf-8"
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_dotenv_in_the_working_directory_wins_over_the_checkout(tmp_path: Path):
    checkout, project, elsewhere = (tmp_path / name for name in ("checkout", "project", "elsewhere"))
    for directory in (checkout / "src", project, elsewhere):
        directory.mkdir(parents=True)
    shutil.copy(settings_module.__file__, checkout / "src" / "settings.py")
    (checkout / ".env").write_text("CULPRIT_MAX_EXPERIMENTS=3\n", encoding="utf-8")
    (project / ".env").write_text("CULPRIT_MAX_EXPERIMENTS=7\n", encoding="utf-8")
    assert _max_experiments(elsewhere, project, checkout / "src") == "7"
    assert _max_experiments(elsewhere, elsewhere, checkout / "src") == "3"
