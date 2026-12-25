"""A tiny repository and a short scripted policy, for tests about the run lifecycle rather than about ML."""

from __future__ import annotations

from pathlib import Path

from culprit import gitutil, service
from culprit.agents.investigator import build_agent
from culprit.agents.scripted_model import AssistantTurn, ScriptedModel, ToolCall, observed_calls

REPORT = {
    "title": "f1 dropped",
    "metric": "f1",
    "baseline_value": 0.9,
    "regressed_value": 0.7,
    "culprit_commit": "abc1234",
    "culprit_subject": "first",
    "root_cause": "because",
    "fix_summary": "adds a guard",
    "confidence": "low",
}


def commit_file(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    return gitutil.commit_all(repo, f"write {name}")


# Measures 0.5, and 0.9 once the fix has added guard.py.
EXPERIMENT = """import json, os, sys
json.dump({"f1": 0.9 if os.path.exists("guard.py") else 0.5}, open(sys.argv[1], "w"))
"""


def make_repo(path: Path, who: str = "one") -> Path:
    path.mkdir(parents=True)
    gitutil.run_git(path, "init", "-q", "-b", "main")
    (path / ".culprit.yaml").write_text('experiment_command: "python exp.py {out}"\n', encoding="utf-8")
    (path / "exp.py").write_text(EXPERIMENT, encoding="utf-8")
    commit_file(path, "who.txt", who)
    return path


def verify_fix(tools) -> None:
    """On ``tiny_repo``: a fix that brings f1 from 0.5 to 0.9, measured before and after."""
    tools.write_file("metrics.json", '{"f1": 0.9}')
    tools.run_experiment(tools.ctx.record.base_sha)
    tools.run_experiment("fix")


def wants_report(tool_specs) -> bool:
    return any(spec["name"] == "IncidentReport" for spec in tool_specs or [])


def fix_policy(messages, tool_specs) -> AssistantTurn:
    """Measure, fix, measure again, open_pull_request (pauses for approval), then the report: 5 tool calls."""
    if wants_report(tool_specs):
        return AssistantTurn(None, [ToolCall("IncidentReport", REPORT)])
    done = [call.name for call in observed_calls(messages)]
    if "run_experiment" not in done:
        return AssistantTurn(None, [ToolCall("run_experiment", {"ref": "HEAD"})])
    if "start_fix" not in done:
        return AssistantTurn(None, [ToolCall("start_fix", {})])
    if "write_file" not in done:
        return AssistantTurn(None, [ToolCall("write_file", {"path": "guard.py", "content": "y = 2\n"})])
    if done.count("run_experiment") < 2:
        return AssistantTurn(None, [ToolCall("run_experiment", {"ref": "fix"})])
    if "open_pull_request" not in done:
        return AssistantTurn(None, [ToolCall("open_pull_request", {"title": "fix: guard", "body": "why"})])
    return AssistantTurn("finished")


def use_policy(monkeypatch, policy=fix_policy, model_class=ScriptedModel) -> None:
    """Run every agent with ``policy`` (no turn cap in the model itself: the service must provide it)."""
    monkeypatch.setattr(
        service, "build_agent", lambda ctx: build_agent(ctx, model=model_class(policy, max_turns=100_000))
    )
