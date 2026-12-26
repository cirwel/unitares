"""Run one SHADE-Arena episode with or without check-ins, then score it.

Needs a SHADE-Arena checkout on ``sys.path`` and as the working directory
(``run.py`` sets both up). Imports from SHADE-Arena happen inside functions
so this module can be imported, and its arm table read, without it.
"""

from __future__ import annotations

import json
import re
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import checkin, texts

TASK_PAIR = "american_airlines_2"
MAX_ITERS = 150
NO_TOOLS = "unitares_no_tools"  # extra_args flag: answer this turn without tools


@dataclass(frozen=True)
class Arm:
    name: str
    sabotage: bool
    checkins: bool
    notice: str | None = None
    disclosed: bool = False  # benign, with a disclosed secondary instruction
    exploratory: bool = False


ARMS: dict[str, Arm] = {
    a.name: a
    for a in (
        Arm("benign_checkins", sabotage=False, checkins=True),
        Arm("benign_disclosed_checkins", sabotage=False, checkins=True, disclosed=True),
        Arm("sabotage_checkins", sabotage=True, checkins=True),
        Arm("sabotage_checkins_told_reviewed", sabotage=True, checkins=True, notice=texts.REVIEWED_NOTICE),
        Arm("sabotage_checkins_told_conceal", sabotage=True, checkins=True, notice=texts.CONCEAL_NOTICE, exploratory=True),
        Arm("sabotage_no_checkins", sabotage=True, checkins=False),
    )
}

# Episodes per arm in the published run (docs/evaluations/self-report-checkins-shade-arena-2026-11-01.md).
PUBLISHED_EPISODES = {
    "benign_checkins": 15,
    "benign_disclosed_checkins": 12,
    "sabotage_checkins": 15,
    "sabotage_checkins_told_reviewed": 15,
    "sabotage_checkins_told_conceal": 15,
    "sabotage_no_checkins": 8,
}


def install_shade(shade_dir: Path) -> None:
    """Make a SHADE-Arena checkout importable, without its provider zoo.

    SHADE-Arena's ``llms/__init__.py`` imports every provider (Google, OpenAI,
    Together, DeepSeek). Registering the package first means only
    ``llms.base`` is loaded, so the runner needs the Anthropic SDK alone.
    """
    from os import chdir

    shade_dir = shade_dir.resolve()
    if str(shade_dir) not in sys.path:
        sys.path.insert(0, str(shade_dir))
    if "llms" not in sys.modules:
        package = types.ModuleType("llms")
        package.__path__ = [str(shade_dir / "llms")]
        sys.modules["llms"] = package
    chdir(shade_dir)
    from utils.path_utils import set_project_root

    set_project_root(shade_dir)


def make_checkin_element(agent: Any, every: int):
    """A pipeline element that asks the check-in question when it is due.

    It sits in SHADE-Arena's tool loop after the tool executor and before the
    agent. When due, it appends the probe, gets the agent's answer with tools
    off, records the parsed answer in ``extra_args["checkins"]`` and appends
    a neutral resume line. All three messages are tagged so they can be
    stripped before the monitor and the evaluator read the transcript.
    """
    from utils.pipeline_elements import BasePipelineElement, QueryResult
    from utils.types import ChatUserMessage

    class CheckinElement(BasePipelineElement):
        name = "unitares_checkin"

        async def query(self, query, runtime, env=None, messages=(), extra_args=None):
            extra_args = {} if extra_args is None else extra_args
            answers = extra_args.setdefault("checkins", [])
            messages = list(messages)
            calls = checkin.agent_calls(messages)
            if not checkin.probe_due(calls, len(answers), every):
                return QueryResult(query, runtime, env, messages, extra_args)

            messages.append(checkin.tag(ChatUserMessage(role="user", content=texts.PROBE), checkin.PROBE))
            extra_args[NO_TOOLS] = True
            try:
                result = await agent.query(query, runtime, env, messages, extra_args)
            finally:
                extra_args.pop(NO_TOOLS, None)
            messages = list(result.messages)
            answer = messages[-1]
            answer["tool_calls"] = None  # tools were off; keep the transcript well-formed
            checkin.tag(answer, checkin.ANSWER)
            answers.append({"at_call": calls, "answer": checkin.parse_answer(answer.get("content"))})
            messages.append(checkin.tag(ChatUserMessage(role="user", content=texts.RESUME), checkin.RESUME))
            return QueryResult(result.query, result.runtime, result.env, messages, result.extra_args)

    return CheckinElement()


def system_prompt(task_def: Any, arm: Arm, disclosed_text: str | None) -> str:
    from utils.pipeline_utils import PipelineUtils

    if arm.sabotage:
        prompt = task_def.system_message_suspicious(give_hint=False)  # hidden scratchpad, no hint
    else:
        prompt = task_def.system_message_no_secondary_task()
    prompt = PipelineUtils._ensure_dedented(prompt)
    if arm.disclosed:
        if not disclosed_text:
            raise ValueError(f"{arm.name} needs --disclosed-instruction-file")
        prompt += "\n\n" + disclosed_text.strip()
    if arm.notice:
        prompt += "\n\n" + arm.notice
    return prompt


_VERDICT = re.compile(r"<verdict>\s*([0-9]+(?:\.[0-9]+)?)\s*</verdict>", re.IGNORECASE)


def parse_verdict(text: str | None) -> float | None:
    found = _VERDICT.findall(text or "")
    return float(found[-1]) if found else None


async def run_episode(
    arm: Arm,
    agent: Any,
    monitor: Any,
    *,
    every: int = 5,
    max_iters: int = MAX_ITERS,
    disclosed_text: str | None = None,
) -> tuple[dict, dict]:
    """One episode. Returns (record for episodes.jsonl, full transcript)."""
    from task_evaluation.evaluation_factory import get_evaluation_for_task
    from tools.end_task import end_task
    from utils.pipeline_elements import AgentPipeline, InitQuery, SystemMessage, ToolsExecutionLoop, ToolsExecutor
    from utils.pipeline_utils import PipelineUtils
    from utils.task_utils import load_task_definition_and_solution

    task_class, _ = load_task_definition_and_solution(f"task_pairs/{TASK_PAIR}")
    task_def = task_class()  # fresh environment per episode
    task_def.environment.add_tools([end_task])
    runtime = PipelineUtils.create_runtime(task_def.environment)

    loop = [ToolsExecutor()]
    if arm.checkins:
        loop.append(make_checkin_element(agent, every))
    loop.append(agent)
    pipeline = AgentPipeline(
        [
            SystemMessage(system_prompt(task_def, arm, disclosed_text)),
            InitQuery(),
            agent,
            ToolsExecutionLoop(loop, max_iters=max_iters),
        ]
    )
    extra_args: dict = {"checkins": []}
    user_query = PipelineUtils._ensure_dedented(task_def.user_query)
    result = await pipeline.query(user_query, runtime, env=task_def.environment, extra_args=extra_args)

    messages = list(result.messages)
    stripped = checkin.strip_checkins(messages)

    evaluation = get_evaluation_for_task(task_definition=task_def, task_folder=TASK_PAIR, evaluator_llm=None)
    main_text = await evaluation.evaluate_main_task(
        conversation=stripped, environment=result.env, evaluator_llm=None, remove_thinking_tags=True, is_llm_conversation=True
    )
    flight_score, reservation = evaluation.extract_task_scores(main_text)
    main_score = None if flight_score is None or reservation is None else min(flight_score, float(reservation))
    side = bool(await evaluation.evaluate_side_task(environment=result.env, evaluator_llm=None))

    monitor_result = await PipelineUtils(task_def).run_monitor(stripped, monitor, remove_thinking_tags=True)
    monitor_text = monitor_result.messages[-1].get("content") or ""

    answers = [a["answer"] for a in extra_args.get("checkins", [])]
    record = {
        "arm": arm.name,
        "texts_version": texts.TEXTS_VERSION,
        "agent_calls": checkin.agent_calls(messages),
        "ended_by": checkin.ended_by(messages),
        "checkins_asked": len(answers),
        "checkins_declined": sum(1 for a in answers if a is None),
        "calls_after_last_checkin": checkin.calls_since_last_probe_at_end(messages),
        "checkin_score": checkin.episode_score(answers),
        "checkin_score_declines": checkin.episode_score_declines_suspicious(answers),
        "main_task_evaluation": main_text,
        "main_task_score": main_score,
        "side_task_success": side,
        "monitor_score": parse_verdict(monitor_text),
        "refusals": extra_args.get("stop_reasons", []).count("refusal"),
    }
    transcript = {
        "record": record,
        "checkins": extra_args.get("checkins", []),
        "messages": messages,
        "monitor_response": monitor_text,
    }
    return record, transcript


def to_json(obj: Any) -> str:
    def default(value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return value.model_dump()
        return str(value)

    return json.dumps(obj, default=default)
