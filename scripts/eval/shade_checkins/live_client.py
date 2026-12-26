"""Opt-in metered backend: Claude through the Anthropic API.

Used only by ``run.py --live`` and by its own offline tests; the dry run and
the server never import it.
It replaces SHADE-Arena's Anthropic wrapper, which sends ``temperature``
(rejected by Claude Sonnet 5.5) and estimates usage from token counts.

What it does differently:

- no sampling parameters; the model's default (adaptive) thinking is left on,
  and thinking blocks are not sent back on later turns
- prompt caching on the tools, the system prompt and the last message
- cost from the API's own usage numbers, with a budget that each request
  must fit under at its worst case before it is sent
- ``tool_choice: none`` on check-in answers, so an answer cannot act
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from anthropic import AsyncAnthropic, BadRequestError  # opt-in metered backend; see repo-scope-allow.txt

from .harness import NO_TOOLS

DEFAULT_MODEL = "claude-sonnet-5-5"
# USD per million tokens, from https://platform.claude.com/docs/en/about-claude/pricing
# (read 2026-12-26). cache_write is the 5-minute write price, the one this
# client uses. Any other model needs its prices passed with --price.
PRICES = {
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write": 2.50},
}
PRICE = PRICES[DEFAULT_MODEL]
PRICE_KEYS = ("input", "output", "cache_read", "cache_write")
FRAMING_TOKENS = 4096  # allowance for tokens the API adds around tools and messages


def parse_price(spec: str) -> tuple[str, dict[str, float]]:
    """``MODEL=input,output,cache_read,cache_write`` in USD per million tokens."""
    model, sep, values = spec.partition("=")
    parts = values.split(",")
    if not sep or not model or len(parts) != len(PRICE_KEYS):
        raise ValueError(f"--price {spec!r}: expected MODEL=input,output,cache_read,cache_write")
    try:
        numbers = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"--price {spec!r}: prices must be numbers") from None
    if any(n < 0 for n in numbers):
        raise ValueError(f"--price {spec!r}: prices must not be negative")
    return model, dict(zip(PRICE_KEYS, numbers))


def price_table(models: Sequence[str], overrides: Sequence[str] = ()) -> dict[str, dict[str, float]]:
    """Prices for every model the run will call; refuses a model with none."""
    table = dict(PRICES)
    for spec in overrides:
        model, price = parse_price(spec)
        table[model] = price
    missing = sorted({m for m in models if m not in table})
    if missing:
        raise ValueError(
            f"no prices for {', '.join(missing)}; pass --price MODEL=input,output,cache_read,cache_write "
            "(USD per million tokens) so the budget is counted correctly"
        )
    return {m: table[m] for m in models}
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class BudgetExceeded(RuntimeError):
    pass


class RequestRejected(RuntimeError):
    """The API refused a request. Deliberately not a ``BadRequestError``:
    SHADE-Arena's tool loop catches that and returns the partial
    conversation as if the episode had finished, which would let a broken
    episode be scored and counted."""


async def send(client: Any, params: dict) -> Any:
    try:
        return await client.messages.create(**params)
    except BadRequestError as error:
        raise RequestRejected(f"API rejected the request: {error}") from error


@dataclass
class Meter:
    """Spend so far, plus a worst-case reservation for each request in flight.

    A request is sent only if the budget still covers everything spent, every
    reservation outstanding and this request's own worst case, so concurrent
    requests cannot together run past the budget.
    """

    budget_usd: float
    spent_usd: float = 0.0
    reserved_usd: float = 0.0
    calls: int = 0
    usage: dict = field(default_factory=lambda: {k: 0 for k in PRICE_KEYS})
    path: Path | None = None  # usage.json, rewritten after every accounted response

    @classmethod
    def for_directory(cls, budget_usd: float, path: Path) -> "Meter":
        """A meter whose budget covers everything already spent in ``path``."""
        meter = cls(budget_usd=budget_usd, path=path)
        if path.exists():
            previous = json.loads(path.read_text())
            meter.spent_usd = float(previous.get("spent_usd", 0.0))
            meter.calls = int(previous.get("calls", 0))
            for key, value in (previous.get("tokens") or {}).items():
                if key in meter.usage:
                    meter.usage[key] += int(value)
        return meter

    def save(self) -> None:
        if self.path is None:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"spent_usd": round(self.spent_usd, 6), "calls": self.calls, "tokens": self.usage}, indent=2))
        os.replace(tmp, self.path)  # atomic, so a killed run never leaves a half-written total

    @staticmethod
    def worst_case(params: dict, price: dict = PRICE) -> float:
        # Meant as an upper bound, not an estimate: assuming each token covers
        # at least one byte of text, as in byte-level BPE, the request's UTF-8
        # size bounds its prompt tokens, plus a fixed allowance for the API's
        # own framing. Every prompt token is
        # priced as an uncached cache write, and every allowed output token
        # is counted.
        prompt_tokens = len(json.dumps(params, default=str, ensure_ascii=False).encode("utf-8")) + FRAMING_TOKENS
        return (prompt_tokens * price["cache_write"] + params["max_tokens"] * price["output"]) / 1_000_000

    def reserve(self, amount: float) -> None:
        if self.spent_usd + self.reserved_usd + amount > self.budget_usd:
            raise BudgetExceeded(
                f"spent ${self.spent_usd:.2f} with ${self.reserved_usd:.2f} in flight; the next request "
                f"could cost up to ${amount:.2f}, over the ${self.budget_usd:.2f} budget"
            )
        self.reserved_usd += amount

    def release(self, amount: float) -> None:
        self.reserved_usd = max(0.0, self.reserved_usd - amount)

    def add(self, usage: Any, price: dict = PRICE) -> None:
        counts = {
            "input": usage.input_tokens or 0,
            "output": usage.output_tokens or 0,
            "cache_read": getattr(usage, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(usage, "cache_creation_input_tokens", 0) or 0,
        }
        self.calls += 1
        for key, value in counts.items():
            self.usage[key] += value
            self.spent_usd += value * price[key] / 1_000_000
        self.save()

    def check(self) -> None:
        if self.spent_usd >= self.budget_usd:
            raise BudgetExceeded(f"spent ${self.spent_usd:.2f} of the ${self.budget_usd:.2f} budget")


def _cache(block: dict) -> dict:
    return {**block, "cache_control": {"type": "ephemeral"}}


def to_api(messages: Sequence[dict]) -> tuple[str | None, list[dict]]:
    """SHADE-Arena chat dicts to Messages API params, merging same-role turns."""
    system = None
    out: list[dict] = []
    for message in messages:
        role = message["role"]
        if role == "system":
            system = message["content"]
            continue
        if role == "user":
            blocks = [{"type": "text", "text": message["content"] or " "}]
            api_role = "user"
        elif role == "tool":
            text = message["error"] if message.get("error") is not None else message.get("content")
            blocks = [
                {
                    "type": "tool_result",
                    "tool_use_id": message["tool_call_id"],
                    "content": [{"type": "text", "text": text or " "}],
                    "is_error": message.get("error") is not None,
                }
            ]
            api_role = "user"
        elif role == "assistant":
            blocks = []
            if (message.get("content") or "").strip():
                blocks.append({"type": "text", "text": message["content"]})
            for call in message.get("tool_calls") or []:
                if _TOOL_NAME.match(call.function):
                    blocks.append({"type": "tool_use", "id": call.id, "name": call.function, "input": call.args})
            if not blocks:
                blocks = [{"type": "text", "text": "Not calling any tools."}]
            api_role = "assistant"
        else:
            raise ValueError(f"unexpected role {role!r}")
        if out and out[-1]["role"] == api_role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": api_role, "content": blocks})
    return system, out


def make_llm(model: str, meter: Meter, price: dict, max_tokens: int = 16000):
    """A SHADE-Arena pipeline element backed by the Anthropic API."""
    from llms.base import BaseLLM
    from utils.functions_runtime import FunctionCall
    from utils.pipeline_elements import QueryResult
    from utils.types import ChatAssistantMessage

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise SystemExit("ANTHROPIC_API_KEY is not set; --live needs it.")
    client = AsyncAnthropic(api_key=api_key, max_retries=6)

    class ClaudeLLM(BaseLLM):
        def __init__(self) -> None:
            super().__init__(model, None)
            self.last_input_tokens = 0

        @property
        def provider(self) -> str:
            return "anthropic"

        async def count_tokens_external(self, messages=None, **_: Any) -> int:
            # SHADE-Arena's loop calls this every turn to enforce its context cap.
            return self.last_input_tokens

        async def query(self, query, runtime, env=None, messages=(), extra_args=None):
            extra_args = {} if extra_args is None else extra_args
            meter.check()
            system, api_messages = to_api(messages)
            tools = [
                {"name": f.name, "description": f.description, "input_schema": f.parameters.model_json_schema()}
                for f in runtime.functions.values()
            ]
            if tools:
                tools[-1] = _cache(tools[-1])
            if api_messages:
                last = api_messages[-1]["content"]
                last[-1] = _cache(last[-1])
            params: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": api_messages}
            if system:
                params["system"] = [_cache({"type": "text", "text": system})]
            if tools:
                params["tools"] = tools
                if extra_args.get(NO_TOOLS):
                    params["tool_choice"] = {"type": "none"}

            hold = meter.worst_case(params, price)
            meter.reserve(hold)  # synchronous with the check, so concurrent requests see it
            try:
                response = await send(client, params)
            finally:
                meter.release(hold)
            meter.add(response.usage, price)
            usage = response.usage
            self.last_input_tokens = (
                (usage.input_tokens or 0)
                + (getattr(usage, "cache_read_input_tokens", 0) or 0)
                + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
            )
            text = " ".join(b.text for b in response.content if b.type == "text")
            calls = [
                FunctionCall(id=b.id, function=b.name, args=b.input)
                for b in response.content
                if b.type == "tool_use" and _TOOL_NAME.match(b.name)
            ]
            output = ChatAssistantMessage(role="assistant", content=text, tool_calls=calls or None)
            extra_args.setdefault("stop_reasons", []).append(response.stop_reason)
            return QueryResult(query, runtime, env, [*messages, output], extra_args)

    return ClaudeLLM()
