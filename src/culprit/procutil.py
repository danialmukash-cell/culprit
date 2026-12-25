"""Runs a project's shell commands: ``python`` is our interpreter and a timeout kills the whole process tree."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import uuid
from pathlib import Path


def write_python_wrapper(bin_dir: Path) -> None:
    """Put a ``python`` script that runs the current interpreter into ``bin_dir``.

    Not a symlink: CPython looks for ``pyvenv.cfg`` next to the invoked path, so a link outside the
    virtualenv would start the base interpreter without the installed packages.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    tmp = bin_dir / f"python.{uuid.uuid4().hex}"
    tmp.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8", newline="\n")
    tmp.chmod(0o755)
    tmp.replace(bin_dir / "python")  # replaces a symlink itself, never the interpreter it points to


def _python_dir(shim_parent: Path) -> Path:
    """The directory to put first on PATH so that ``python`` means the current interpreter."""
    if os.name == "nt":
        return Path(sys.executable).parent
    write_python_wrapper(shim_parent / "bin")
    return shim_parent / "bin"


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
        if proc.poll() is None:
            proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()


def run_command(command: str, cwd: Path, timeout: float, shim_parent: Path) -> subprocess.CompletedProcess:
    """Run a shell command and capture its output; raises ``TimeoutExpired`` after killing the process tree.

    ``shim_parent`` is a scratch directory outside ``cwd`` that may receive ``bin/python``.
    """
    env = {**os.environ}
    env["PATH"] = f"{_python_dir(shim_parent)}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:  # also Ctrl+C, which does not reach a process in its own session
        _kill_tree(proc)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
