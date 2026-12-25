"""Unit tests for the approval decision parsing and the scripted Strands model provider."""

import sys
import types

import pytest
from pydantic import BaseModel
from strands import Agent, tool

from culprit.agents.investigator import make_model
from culprit.agents.scripted_model import AssistantTurn, ScriptedModel, ToolCall, observed_calls
from culprit.hooks.approval import normalize_decision
from culprit.settings import Settings


@pytest.mark.parametrize(
    "response, expected",
    [
        ("approve", ("approve", "")),
        ("y", ("approve", "")),
        ("LGTM", ("approve", "")),
        ("no", ("reject", "")),
        ("please wait for QA", ("reject", "please wait for qa")),
        ({"decision": "approve", "comment": "ship"}, ("approve", "ship")),
        ({"decision": "reject", "comment": "not yet"}, ("reject", "not yet")),
        ({"response": "yes"}, ("approve", "")),
        (None, ("reject", "")),
    ],
)
def test_normalize_decision(response, expected):
    assert normalize_decision(response) == expected


def test_scripted_model_drives_a_strands_agent_loop():
    seen: list[int] = []

    @tool
    def double(x: int) -> dict:
        """Double a number.

        Args:
            x: the number
        """
        seen.append(x)
        return {"result": x * 2}

    def policy(messages, tool_specs):
        calls = observed_calls(messages)
        if not calls:
            return AssistantTurn("doubling", [ToolCall("double", {"x": 21})])
        return AssistantTurn(f"the answer is {calls[-1].result['result']}")

    agent = Agent(model=ScriptedModel(policy), tools=[double], callback_handler=None)
    result = agent("go")
    assert result.stop_reason == "end_turn"
    assert seen == [21]
    assert "42" in str(result)


def test_scripted_model_structured_output_via_tool_spec():
    class Answer(BaseModel):
        value: int
        note: str

    def policy(messages, tool_specs):
        names = [s["name"] for s in (tool_specs or [])]
        if "Answer" in names:
            return AssistantTurn(None, [ToolCall("Answer", {"value": 7, "note": "seven"})])
        return AssistantTurn("hello")

    agent = Agent(model=ScriptedModel(policy), callback_handler=None)
    result = agent("what is the answer?", structured_output_model=Answer)
    assert isinstance(result.structured_output, Answer)
    assert result.structured_output.value == 7


def test_scripted_model_safety_cap_stops_runaway_policies():
    @tool
    def noop() -> dict:
        """Do nothing."""
        return {"ok": True}

    agent = Agent(
        model=ScriptedModel(lambda m, t: AssistantTurn("again", [ToolCall("noop", {})]), max_turns=3),
        tools=[noop],
        callback_handler=None,
    )
    result = agent("loop forever")
    assert result.stop_reason == "end_turn"
    assert "safety cap" in str(result)


class _RecordingModel:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


@pytest.fixture
def provider_stubs(monkeypatch):
    """The anthropic and openai SDKs are optional extras, so only the arguments passed to them are checked."""
    import strands.models.bedrock

    monkeypatch.setattr(strands.models.bedrock, "BedrockModel", _RecordingModel)
    for name, cls in (("anthropic", "AnthropicModel"), ("openai", "OpenAIModel")):
        module = types.ModuleType(f"strands.models.{name}")
        setattr(module, cls, _RecordingModel)
        monkeypatch.setitem(sys.modules, module.__name__, module)


@pytest.mark.parametrize(
    "provider, raw, sent",
    [
        ("anthropic", None, None),  # API version 2026-10-21 rejects the parameter, even at its default
        ("anthropic", "0.2", 0.2),
        ("anthropic", "none", None),
        ("anthropic", "xyz", None),
        ("bedrock", None, 0.2),
        ("bedrock", "0.5", 0.5),
        ("bedrock", "none", None),
        ("openai", None, 0.2),
        ("openai", "none", None),
    ],
)
def test_temperature_sent_to_each_provider(provider_stubs, monkeypatch, provider, raw, sent):
    monkeypatch.delenv("CULPRIT_MODEL_TEMPERATURE", raising=False)
    if raw is not None:
        monkeypatch.setenv("CULPRIT_MODEL_TEMPERATURE", raw)
    kwargs = make_model(Settings(model_provider=provider)).kwargs
    params = kwargs if provider == "bedrock" else kwargs["params"]
    assert params.get("temperature") == sent
    assert ("temperature" in params) is (sent is not None)


def test_default_anthropic_model_is_still_served(provider_stubs, monkeypatch):
    monkeypatch.delenv("CULPRIT_MODEL_ID", raising=False)
    # claude-sonnet-4-5 was retired on 2026-11-30: requests to it get a 404.
    assert make_model(Settings(model_provider="anthropic")).kwargs["model_id"] == "claude-sonnet-4-6"


def test_the_model_must_report_measured_values_and_may_say_nan():
    from strands.tools.structured_output import convert_pydantic_to_tool_spec

    from culprit.models import IncidentReport

    schema = convert_pydantic_to_tool_spec(IncidentReport)["inputSchema"]["json"]
    assert {"baseline_value", "regressed_value"} <= set(schema["required"])
    assert "recovered_value" not in schema["required"]
    evidence = schema["properties"]["evidence"]["items"]
    assert "metric_value" in evidence["required"]
    item = IncidentReport.model_fields["evidence"].annotation.__args__[0]
    assert item(ref="abc", metric_value="NaN", verdict="bad").metric_value is None
    assert item(ref="abc", metric_value=0.5, verdict="good").metric_value == 0.5
