"""The AgentCore entrypoint, with the SDK (an optional extra) replaced by a stub.

The stub only has to accept the handler: routing, streaming and the approval gate are Culprit's own code.
"""

from __future__ import annotations

import importlib
import sys
import types

import pytest
from scripted_runs import make_repo, use_policy

from culprit import settings as settings_module
from culprit.models import RunStatus
from culprit.service import RunManager


@pytest.fixture
def agentcore(offline_settings, monkeypatch):
    class App:
        def entrypoint(self, handler):
            return handler

    package, runtime = types.ModuleType("bedrock_agentcore"), types.ModuleType("bedrock_agentcore.runtime")
    runtime.BedrockAgentCoreApp = App
    monkeypatch.setitem(sys.modules, "bedrock_agentcore", package)
    monkeypatch.setitem(sys.modules, "bedrock_agentcore.runtime", runtime)
    monkeypatch.setattr(settings_module, "_settings", offline_settings)
    monkeypatch.delitem(sys.modules, "culprit.agentcore_app", raising=False)
    yield importlib.import_module("culprit.agentcore_app")
    sys.modules.pop("culprit.agentcore_app", None)


@pytest.fixture
def paused(agentcore, tmp_path, monkeypatch) -> str:
    use_policy(monkeypatch)
    repo = make_repo(tmp_path / "repo")
    messages = list(agentcore.invoke({"action": "investigate", "repo": str(repo)}))
    assert messages[0]["status"] == "running"
    assert [m["event"]["kind"] for m in messages[1:-1]][-1] == "interrupt"
    assert messages[-1]["run"]["status"] == "awaiting_human"
    return messages[-1]["run"]["run_id"]


def test_investigate_then_approve(agentcore, paused):
    assert agentcore.invoke({"action": "status", "run_id": paused})["run"]["status"] == "awaiting_human"
    messages = list(agentcore.invoke({"action": "respond", "run_id": paused, "decision": "approve"}))
    final = messages[-1]["run"]
    assert final["status"] == "completed" and final["pull_request"]["mode"] == "local"
    assert [r["run_id"] for r in agentcore.invoke({"action": "runs"})["runs"]] == [paused]


@pytest.mark.parametrize("payload", [{}, {"descision": "reject"}, {"decision": ""}, {"decision": "maybe"}])
def test_respond_without_a_decision_never_approves(agentcore, paused, payload):
    answer = agentcore.invoke({"action": "respond", "run_id": paused, **payload})
    assert "decision" in answer["error"]
    record = agentcore.manager().get(paused)
    assert record.status == RunStatus.AWAITING_HUMAN and record.human_responses == []


def test_unknown_action_lists_the_known_ones(agentcore):
    answer = agentcore.invoke({"action": "destroy"})
    assert "unknown action" in answer["error"] and "respond" in answer["actions"]


def test_provider_is_checked_before_a_run_is_created(agentcore, tmp_path):
    agentcore.manager().settings.model_provider = "nonsense"
    with pytest.raises(RuntimeError, match="unknown CULPRIT_MODEL_PROVIDER"):
        agentcore.invoke({"action": "investigate", "repo": str(make_repo(tmp_path / "repo"))})
    assert agentcore.invoke({"action": "runs"}) == {"runs": []}


def test_startup_recovers_runs_of_a_dead_process(agentcore, offline_settings, tmp_path):
    before = RunManager(offline_settings)
    record = before.create_run(make_repo(tmp_path / "repo"))
    record.status = RunStatus.RUNNING
    (before.runs_dir / record.run_id / "run.json").write_text(record.model_dump_json(), encoding="utf-8")
    assert agentcore.invoke({"action": "status", "run_id": record.run_id})["run"]["status"] == "failed"


def test_a_demo_whose_build_died_is_built_again(agentcore, monkeypatch):
    from culprit.demo import builder

    def dies(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(builder, "run_evaluation", dies)
        with pytest.raises(KeyboardInterrupt):
            agentcore.ensure_demo_repo()
    demo = agentcore.ensure_demo_repo()
    assert builder.is_built(demo)
    head = (demo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8")
    (demo / "mine.txt").write_text("kept", encoding="utf-8")
    assert (agentcore.ensure_demo_repo() / "mine.txt").exists()
    assert (demo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8") == head
