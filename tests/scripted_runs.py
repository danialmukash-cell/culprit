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


def make_repo(path: Path, who: str = "one") -> Path:
    path.mkdir(parents=True)
    gitutil.run_git(path, "init", "-q", "-b", "main")
    (path / ".culprit.yaml").write_text(f'experiment_command: "echo {who}"\n', encoding="utf-8")
    commit_file(path, "who.txt", who)
    return path


def wants_report(tool_specs) -> bool:
    return any(spec["name"] == "IncidentReport" for spec in tool_specs or [])


def fix_policy(messages, tool_specs) -> AssistantTurn:
    """start_fix, write_file, open_pull_request (pauses for approval), then the report."""
    if wants_report(tool_specs):
        return AssistantTurn(None, [ToolCall("IncidentReport", REPORT)])
    done = [call.name for call in observed_calls(messages)]
    if "start_fix" not in done:
        return AssistantTurn(None, [ToolCall("start_fix", {})])
    if "write_file" not in done:
        return AssistantTurn(None, [ToolCall("write_file", {"path": "guard.py", "content": "y = 2\n"})])
    if "open_pull_request" not in done:
        return AssistantTurn(None, [ToolCall("open_pull_request", {"title": "fix: guard", "body": "why"})])
    return AssistantTurn("finished")


def use_policy(monkeypatch, policy=fix_policy, model_class=ScriptedModel) -> None:
    """Run every agent with ``policy`` (no turn cap in the model itself: the service must provide it)."""
    monkeypatch.setattr(
        service, "build_agent", lambda ctx: build_agent(ctx, model=model_class(policy, max_turns=100_000))
    )
