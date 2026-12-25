"""The one place where Culprit runs a project's shell commands."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from culprit import procutil


def test_python_is_the_current_interpreter_including_its_virtualenv(tmp_path: Path):
    command = 'python -c "import sys; print(sys.prefix)"'
    proc = procutil.run_command(command, cwd=tmp_path, timeout=60, shim_parent=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert Path(proc.stdout.strip()) == Path(sys.prefix)


def test_timeout_kills_the_children_too(tmp_path: Path):
    marker = tmp_path / "survived.txt"
    (tmp_path / "slow.py").write_text(
        f"import time\ntime.sleep(4)\nopen({str(marker)!r}, 'w').close()\n", encoding="utf-8"
    )
    started = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        procutil.run_command("python slow.py", cwd=tmp_path, timeout=1, shim_parent=tmp_path)
    assert time.time() - started < 4
    time.sleep(max(0.0, 5 - (time.time() - started)))
    assert not marker.exists()


def test_interrupt_does_not_leave_the_command_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The command runs in its own session, so Ctrl+C in the terminal does not reach it."""
    started: list[subprocess.Popen] = []
    communicate = subprocess.Popen.communicate

    def interrupted_once(self, *args, **kwargs):
        if not started:
            started.append(self)
            raise KeyboardInterrupt
        return communicate(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted_once)
    with pytest.raises(KeyboardInterrupt):
        procutil.run_command(
            'python -c "import time; time.sleep(30)"', cwd=tmp_path, timeout=60, shim_parent=tmp_path
        )
    assert started[0].poll() is not None


# The wrapper is only used on POSIX, but writing it (and running it with any ``sh``) works everywhere.


def test_wrapper_is_a_script_that_replaces_an_old_symlink(tmp_path: Path):
    target = tmp_path / "interpreter"
    target.write_text("must not be overwritten through the link", encoding="utf-8")
    link = tmp_path / "bin" / "python"
    link.parent.mkdir()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("creating symlinks is not permitted here")
    procutil.write_python_wrapper(tmp_path / "bin")
    assert not link.is_symlink() and link.read_bytes().startswith(b"#!/bin/sh\nexec ")
    assert target.read_text(encoding="utf-8") == "must not be overwritten through the link"
    assert [p.name for p in link.parent.iterdir()] == ["python"]  # no temporary files left


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
def test_wrapper_keeps_the_virtualenv(tmp_path: Path):
    procutil.write_python_wrapper(tmp_path / "bin")
    proc = subprocess.run(
        [shutil.which("sh"), str(tmp_path / "bin" / "python"), "-c", "import sys; print(sys.prefix)"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert Path(proc.stdout.strip()) == Path(sys.prefix)
