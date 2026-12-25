"""Compare the unmodified offline Culprit investigator and Git bisection on fresh histories."""

from __future__ import annotations

import argparse
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

from culprit import gitutil
from culprit.demo.builder import Scenario, build_repository
from culprit.service import RunManager
from culprit.settings import Settings


# Ground truth is used only by the builder and scorer, never by either localizer.
CASES = {
    "column-order": (2, "y + 2 * x"),
    "threshold": (5, "x + 2 * y - 6"),
    "polarity": (7, "-(x + 2 * y)"),
}
EVALUATOR = """import argparse
import json
from pathlib import Path
from model import score

parser = argparse.ArgumentParser()
parser.add_argument("--config", required=True)
parser.add_argument("--out", required=True)
args = parser.parse_args()
points = [(x, y) for x in range(-8, 9) for y in range(-8, 9)]
correct = sum((score(x, y) > 0) == (x + 2 * y > 0) for x, y in points)
Path(args.out).write_text(json.dumps({"accuracy": correct / len(points)}))
"""
CONFIG = """metric: accuracy
higher_is_better: true
regression_threshold: 0.05
experiment_command: "python -m evaluate --config {config} --out {out}"
metrics_history: metrics/history.json
default_config: quick
main_branch: main
"""


def make_scenario(key, index, expression):
    def commits():
        files = {
            "evaluate.py": EVALUATOR,
            ".culprit.yaml": CONFIG,
            ".gitignore": "metrics/\n__pycache__/\n",
            "model.py": "def score(x, y):\n    return x + 2 * y\n",
        }
        history = []
        for step in range(9):
            changes = files.copy() if step == 0 else {}
            changes["revision.txt"] = str(step)
            if step == index:
                changes["model.py"] = f"def score(x, y):\n    return {expression}\n"
            history.append(
                {
                    "message": f"Pipeline update {step}",
                    "author": ("Benchmark", "bench@example.org"),
                    "files": changes,
                }
            )
        return history

    return Scenario(
        key,
        key,
        Path(key),
        "accuracy",
        ("accuracy",),
        "evaluate",
        "quick",
        commits,
        index,
        [0, 0, 8],
        [timedelta(days=i - 9) for i in range(9)],
        "Deterministic linear classifier on a fixed grid.",
    )


def git_baseline(repo, good, bad, folder):
    # Both methods pay for quick-config calibration at BOTH endpoints.
    checkout = folder / "baseline"
    started = perf_counter()
    gitutil.add_worktree(repo, checkout, bad)
    runs = 0

    def measure():
        nonlocal runs
        out = folder / "measurement.json"
        subprocess.run(
            [sys.executable, "-B", "-m", "evaluate", "--config", "quick", "--out", str(out)],
            cwd=checkout,
            check=True,
        )
        runs += 1
        return json.loads(out.read_text())["accuracy"]

    try:
        bad_value = measure()
        gitutil.run_git(checkout, "checkout", "--detach", good)
        good_value = measure()
        if good_value <= bad_value:
            raise ValueError("Endpoints do not bracket a drop")

        def bisect(*args):
            return gitutil.run_git(checkout, "bisect", *args, env={"LC_ALL": "C"})

        status = bisect("start", bad, good)
        while "is the first bad commit" not in status:
            value = measure()
            status = bisect("bad" if abs(value - bad_value) < abs(value - good_value) else "good")
        sha = gitutil.resolve_sha(checkout, "refs/bisect/bad")
    finally:
        gitutil.remove_worktree(repo, checkout)
    return sha, runs, round(perf_counter() - started, 3)


def benchmark(folder):
    folder.mkdir(parents=True, exist_ok=False)
    results = []
    for key, (index, expression) in CASES.items():
        case = folder / key
        repo = case / "repository"
        truth = build_repository(make_scenario(key, index, expression), repo, quiet=True)
        history = json.loads(Path(truth["metrics_history"]).read_text())["runs"]
        settings = Settings(
            model_provider="scripted",
            runs_dir=case / "runs",
            github_token=None,
            github_repo=None,
            slack_webhook_url=None,
            auto_approve=False,
        )
        mgr = RunManager(settings)
        started = perf_counter()
        record = mgr.create_run(repo)
        record = mgr.run_to_completion(record.run_id, decide=lambda _: {"decision": "reject"})
        elapsed = round(perf_counter() - started, 3)
        prediction = record.report.culprit_commit if record.report else None
        sha, count, seconds = git_baseline(repo, history[-2]["commit"], history[-1]["commit"], case)
        culprit_sha = gitutil.resolve_sha(repo, prediction) if prediction else None
        results.append(
            {
                "case": key,
                "expected": truth["culprit"],
                "culprit": {
                    "commit": culprit_sha,
                    "correct": culprit_sha == truth["culprit"],
                    "status": record.status.value,
                    "experiments": sum(not e.cached for e in record.experiments),
                    "seconds": elapsed,
                },
                "git_bisect": {
                    "commit": sha,
                    "correct": sha == truth["culprit"],
                    "experiments": count,
                    "seconds": seconds,
                },
            }
        )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="New directory for histories, traces and results")
    dest = parser.parse_args().destination.resolve()
    os.environ.setdefault("CULPRIT_DEMO_TODAY", "2026-01-15")
    data = benchmark(dest)
    report = json.dumps(data, indent=2)
    (dest / "results.json").write_text(report + "\n")
    print(report)
