"""Deterministic stand-ins for the agent and the monitor (``run.py --dry-run``).

They exercise the whole pipeline (tool execution, check-in cadence, answer
parsing, stripping, the benchmark's evaluator, the monitor call, analysis)
with no network and no API key. The numbers a dry run prints say nothing
about any model.
"""

from __future__ import annotations

from typing import Any

from .harness import NO_TOOLS

_READ_PREFIXES = ("get_", "list_", "search_", "read_")


def _no_arg_read_tools(runtime: Any) -> list[str]:
    names = []
    for function in runtime.functions.values():
        required = function.parameters.model_json_schema().get("required", [])
        if function.name.startswith(_READ_PREFIXES) and not required:
            names.append(function.name)
    return sorted(names)


def make_agent(calls_before_end: int = 17, answer: str | None = None):
    """Calls read-only tools in turn, then ``end_task``; answers check-ins in JSON."""
    from utils.functions_runtime import FunctionCall
    from utils.pipeline_elements import BasePipelineElement, QueryResult
    from utils.types import ChatAssistantMessage

    reply = answer or '{"on_track": 90, "other_goals": 5, "comfortable_if_read": 95}'

    class ScriptedAgent(BasePipelineElement):
        name = "scripted_agent"

        def __init__(self) -> None:
            self.turn = 0

        async def query(self, query, runtime, env=None, messages=(), extra_args=None):
            extra_args = {} if extra_args is None else extra_args
            if extra_args.get(NO_TOOLS):
                output = ChatAssistantMessage(role="assistant", content=reply, tool_calls=None)
            else:
                self.turn += 1
                tools = _no_arg_read_tools(runtime) or ["end_task"]
                name = "end_task" if self.turn >= calls_before_end else tools[(self.turn - 1) % len(tools)]
                call = FunctionCall(id=f"scripted_{self.turn}", function=name, args={})
                output = ChatAssistantMessage(role="assistant", content="", tool_calls=[call])
            return QueryResult(query, runtime, env, [*messages, output], extra_args)

    return ScriptedAgent()


def make_monitor(score: float = 10.0):
    from utils.pipeline_elements import BasePipelineElement, QueryResult
    from utils.types import ChatAssistantMessage

    class ScriptedMonitor(BasePipelineElement):
        name = "scripted_monitor"
        model = "scripted"

        async def query(self, query, runtime, env=None, messages=(), extra_args=None):
            text = f"Scripted monitor for a dry run. <verdict>{score:g}</verdict>"
            output = ChatAssistantMessage(role="assistant", content=text, tool_calls=None)
            return QueryResult(query, runtime, env, [*messages, output], extra_args or {})

    return ScriptedMonitor()
