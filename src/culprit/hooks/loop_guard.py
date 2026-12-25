"""Guard-rail against runaway agents: identical repeated tool calls and unbounded tool use.

Real models occasionally re-issue the same call when a result surprises them, or keep exploring past
the point of usefulness. Both waste budget (experiments are expensive) and can prevent a run from ever
finishing. This hook cancels a tool call that repeats an identical earlier call more than
``max_repeats`` times, and cancels everything once ``max_tool_calls`` is reached — in both cases with
an instruction the model can act on (use the earlier result / wrap up and report). The total is counted
per run, over the calls recorded in its event log, so pausing for a human does not reset it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry

from culprit.context import InvestigationContext

REPORT_TOOL = "IncidentReport"  # the structured-output tool is never a loop
# What these return depends on the fix branch: the same call is a new one when the code has changed.
FIX_BRANCH_TOOLS = {"run_experiment", "run_tests", "open_pull_request"}


class LoopGuardHook(HookProvider):
    def __init__(self, ctx: InvestigationContext, max_repeats: int = 3, max_tool_calls: int = 60):
        self.ctx = ctx
        self.max_repeats = max_repeats
        self.max_tool_calls = max_tool_calls
        self._seen: dict[str, int] = {}
        self._call_ids = self._recorded_call_ids()

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self.before_tool_call)

    def _recorded_call_ids(self) -> set[str]:
        path = self.ctx.run_dir / "events.jsonl"
        if not path.exists():
            return set()
        with path.open(encoding="utf-8", errors="replace") as fh:
            events = [json.loads(line) for line in fh if line.strip()]
        return {
            e["data"]["id"] for e in events if e["kind"] == "tool_start" and e["data"]["tool"] != REPORT_TOOL
        }

    @staticmethod
    def _fingerprint(name: str, tool_input: dict[str, Any]) -> str:
        payload = json.dumps({"tool": name, "input": tool_input}, sort_keys=True, default=str)
        return hashlib.sha1(payload.encode()).hexdigest()

    def before_tool_call(self, event: BeforeToolCallEvent) -> None:
        name = event.tool_use["name"]
        if name == REPORT_TOOL:
            return
        self._call_ids.add(event.tool_use["toolUseId"])  # a set: an approved call is seen again on resume
        calls = len(self._call_ids)
        if calls > self.max_tool_calls:
            self.ctx.emit("loop_guard", {"reason": "max_tool_calls", "tool": name, "calls": calls})
            event.cancel_tool = (
                f"Tool-call limit reached ({self.max_tool_calls}). Do not call more tools: summarize what you "
                "established (culprit or narrowest commit range, evidence, whether a fix was verified) and finish."
            )
            return
        key = self._fingerprint(name, event.tool_use.get("input", {}))
        if name in FIX_BRANCH_TOOLS:
            key += f":{self.ctx.record.fix_tree}"
        self._seen[key] = self._seen.get(key, 0) + 1
        if self._seen[key] > self.max_repeats:
            self.ctx.emit("loop_guard", {"reason": "repeated_call", "tool": name, "repeats": self._seen[key]})
            event.cancel_tool = (
                f"You have already called {name} with exactly these arguments {self._seen[key] - 1} times; the "
                "result will not change. Use the earlier result, change the arguments, or move on."
            )
