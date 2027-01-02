#!/usr/bin/env python3
"""Fail when a setup loses something nobody decided it may lose.

UNITARES runs with parts left out: no Redis, no AGE, no lease plane, no
check-in scores, or several at once, as the `unitares` command does. This asks
one running server for each ability in ABILITIES, by behaviour, and compares
what is missing with setup_losses.json, which names every accepted loss and its reason. It fails on

- an ability that is missing and not listed for that setup;
- a listed loss that works after all, so the list cannot go stale;
- a listed loss of a core ability: those may be missing nowhere.

Run it, restart the server, then run it again with --after-restart:

    setup_loss_check.py --url http://127.0.0.1:8767 --setup no-age --state s.json
    setup_loss_check.py --url http://127.0.0.1:8767 --setup no-age --state s.json --after-restart

It vouches for the abilities it asks about and no others. OAuth sign-ins,
provider cooldowns, file claims, agent messages and search by meaning are not
among them. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

LOSSES = Path(__file__).with_name("setup_losses.json")


def first(value: Any, key: str) -> Any:
    """First value for `key` anywhere in a nested reply."""
    if isinstance(value, dict):
        if value.get(key) is not None:
            return value[key]
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found = first(item, key)
            if found is not None:
                return found
    return None


class Server:
    def __init__(self, url: str, state: dict[str, Any]):
        self.url, self.state = url.rstrip("/"), state
        # In the summaries searched for, so this run's rows rank above an earlier run's.
        state.setdefault("run", uuid.uuid4().hex[:12])

    def http(self, path: str, body: dict | None = None) -> tuple[int, Any]:
        request = urllib.request.Request(
            self.url + path, data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                raw, code = reply.read(), reply.status
        except urllib.error.HTTPError as exc:
            raw, code = exc.read(), exc.code
        try:
            return code, json.loads(raw)
        except ValueError:
            return code, raw.decode(errors="replace")[:300]

    def call(self, tool: str, agent: str | None = "a", **arguments: Any) -> dict[str, Any]:
        """A tool's result; raises when the tool refuses or fails."""
        if agent:
            arguments["client_session_id"] = self.state[f"session_{agent}"]
        code, body = self.http("/v1/tools/call", {"name": tool, "arguments": arguments})
        result = body.get("result") if isinstance(body, dict) else None
        if code != 200 or not isinstance(result, dict) or result.get("success") is False \
                or first(result, "refused") is True:
            raise AssertionError(f"{tool}: HTTP {code} {json.dumps(body)[:300]}")
        return result


def need(condition: Any, message: str) -> None:
    if not condition:
        raise AssertionError(message)


# --- abilities ----------------------------------------------------------------

ABILITIES: list[tuple[str, bool, bool, Callable[[Server], None]]] = []


def ability(name: str, *, core: bool = False, after_restart: bool = False):
    def add(check: Callable[[Server], None]) -> Callable[[Server], None]:
        ABILITIES.append((name, core, after_restart, check))
        return check
    return add


def same_agent(s: Server, agent: str) -> None:
    got = first(s.call("get_governance_metrics", agent), "agent_uuid")
    need(got and got == s.state.get(f"uuid_{agent}"), f"agent {agent} came back as {got}")


@ability("each agent keeps its own identity", core=True)
def identity(s: Server) -> None:
    for agent in "ab":
        reply = s.call("start_session", None, name=f"setup-loss-{agent}", force_new=True)
        s.state[f"uuid_{agent}"] = first(reply, "uuid") or first(reply, "agent_uuid")
        s.state[f"session_{agent}"] = first(reply, "client_session_id")
        need(s.state[f"uuid_{agent}"] and s.state[f"session_{agent}"], f"agent {agent} got no identity or session")
    need(s.state["uuid_a"] != s.state["uuid_b"], "two agents share an identity")
    for agent in "ab":
        same_agent(s, agent)


@ability("a check-in is recorded", core=True)
def check_in(s: Server) -> None:
    reply = s.call("sync_state", response_text="Edited the parser and ran its tests", complexity=0.3,
                   confidence=0.8, response_mode="full")
    s.state["prediction"] = first(reply, "prediction_id")
    need(first(reply, "checkpoint_id"), "no checkpoint in the receipt")


@ability("a check-in gets scores")
def scores(s: Server) -> None:
    reply = s.call("sync_state", response_text="Wrote the docs", complexity=0.2, confidence=0.7,
                   response_mode="full")
    missing = [name for name in ("E", "I", "S", "V", "risk_score") if first(reply, name) is None]
    need(not missing, f"the reply has no {missing}")


@ability("calibration and the other score tools answer")
def score_tools(s: Server) -> None:
    s.call("calibration", action="check")


def outcome_binds(s: Server, prediction: str | None) -> None:
    need(prediction, "the check-in gave no prediction id")
    reply = s.call("record_result", outcome_type="test_passed", prediction_id=prediction)
    need(first(reply, "outcome_id"), "no outcome id")
    # Every other value is a fallback: the outcome is kept, but not matched.
    binding = first(reply, "prediction_binding")
    need(binding == "registry", f"not matched to its prediction: {binding}")


@ability("a result is recorded", core=True)
def result_recorded(s: Server) -> None:
    need(first(s.call("record_result", outcome_type="task_completed"), "outcome_id"), "no outcome id")


@ability("a result is matched to its prediction")
def result_matched(s: Server) -> None:
    outcome_binds(s, s.state.get("prediction"))


@ability("a finding is saved under its author", core=True)
def finding_saved(s: Server) -> None:
    s.state["findings"] = ids = []
    for summary, tags in (
        (f"Parser pool exhausted under retry storm {s.state['run']}", ["parser", "database"]),
        (f"Parser retry storm fixed by backoff {s.state['run']}", ["parser"]),
        # Shares no word or tag with any search below, so finding it means the search did not filter.
        ("Login cookies vanish at sign-out", ["browser"]),
    ):
        reply = s.call("knowledge", action="store", summary=summary, details="setup loss check",
                       discovery_type="insight", tags=tags)
        ids.append(first(reply, "discovery_id"))
        need(ids[-1], "no id for a saved finding")
        saved = s.call("knowledge", "b", action="details", discovery_id=ids[-1]).get("discovery") or {}
        need(saved.get("agent_id") == s.state["uuid_a"], f"saved under {saved.get('agent_id')}")


def found(s: Server, which: int, **query: Any) -> None:
    rows = s.call("knowledge", "b", action="search", limit=20, **query).get("discoveries") or []
    ids = {row.get("discovery_id") or row.get("id") for row in rows}
    need(s.state["findings"][which] in ids, f"not in the results for {query}")
    need(s.state["findings"][2] not in ids, f"an unrelated finding is in the results for {query}")


@ability("another agent finds it by its words", core=True)
def found_by_words(s: Server) -> None:
    found(s, 0, query=f"pool exhausted {s.state['run']}")


@ability("another agent finds it by its tag", core=True)
def found_by_tag(s: Server) -> None:
    found(s, 0, tags=["database"])


def links(s: Server) -> int | None:
    return first(s.call("knowledge", action="list"), "total_edges")


@ability("replies to a finding are followed", core=True)
def replies(s: Server) -> None:
    s.state["links_before"] = links(s)
    parent = s.state["findings"][0]
    for summary, agent in (("First reply in the chain", "b"), ("Second reply in the chain", "a")):
        reply = s.call("knowledge", agent, action="store", summary=summary, discovery_type="insight",
                       response_to={"discovery_id": parent, "response_type": "extend"})
        parent = first(reply, "discovery_id")
    chain = json.dumps(s.call("knowledge", action="details", discovery_id=s.state["findings"][0],
                              include_response_chain=True))
    for summary in ("First reply in the chain", "Second reply in the chain"):
        need(summary in chain, f"'{summary}' is not in the chain")


@ability("a replaced finding names its replacement", core=True)
def replaced(s: Server) -> None:
    old, new = s.state["findings"][:2]
    s.call("knowledge", action="supersede", discovery_id=new, supersedes_id=old)
    details = s.call("knowledge", action="details", discovery_id=old)
    need(new in json.dumps(details), "the old finding does not name the new one")


@ability("a review can be asked for", core=True)
def review(s: Server) -> None:
    reply = s.call("dialectic", action="request", issue_description="setup loss check", reason="setup loss check")
    need(first(reply, "session_id"), "no review session")


@ability("the dashboard links agents whose findings share tags")
def flow_view(s: Server) -> None:
    s.call("knowledge", "b", action="store", summary="Parser pool size raised", discovery_type="insight",
           tags=["parser", "database"])
    pair = {s.state["uuid_a"], s.state["uuid_b"]}
    for _ in range(10):
        code, body = s.http("/v1/knowledge/flow?limit=100")
        flows = body.get("flows") or [] if isinstance(body, dict) else []
        if any({row.get("builder"), row.get("source")} == pair for row in flows):
            return
        time.sleep(1)
    raise AssertionError(f"no link from one agent to the other: HTTP {code} {json.dumps(body)[:200]}")


@ability("the knowledge overview counts links")
def link_count(s: Server) -> None:
    # The replies and the replacement above are links, and are written in the background.
    for _ in range(10):
        count, before = links(s), s.state.get("links_before") or 0
        if count and count > before:
            return
        time.sleep(1)
    raise AssertionError(f"total_edges was {before} before the replies and is {count}")


@ability("a session is still known after a restart", core=True, after_restart=True)
def session_survives(s: Server) -> None:
    for agent in "ab":
        same_agent(s, agent)


@ability("findings are still found after a restart", core=True, after_restart=True)
def finding_survives(s: Server) -> None:
    found(s, 1, query=f"retry storm backoff {s.state['run']}")


@ability("a result is matched to a prediction from before a restart", after_restart=True)
def prediction_survives(s: Server) -> None:
    outcome_binds(s, s.state.get("prediction_kept"))


# --- the verdict --------------------------------------------------------------


def judge(setup: str, outcomes: dict[str, str | None], losses: dict[str, dict[str, str]]) -> list[str]:
    """What is wrong, given each ability asked for and its error (None: it works)."""
    core = {name for name, is_core, _, _ in ABILITIES if is_core}
    known = {name for name, *_ in ABILITIES}
    if setup not in losses:
        return [f"setup '{setup}' is not in {LOSSES.name}"]
    accepted = losses[setup]
    problems = [f"{LOSSES.name} names an unknown ability for {setup}: {name}" for name in accepted if name not in known]
    problems += [f"core ability cannot be an accepted loss ({setup}): {name}" for name in accepted if name in core]
    problems += [f"no reason given for the loss ({setup}): {name}" for name, why in accepted.items() if not why.strip()]
    for name, error in outcomes.items():
        if error and name not in accepted:
            problems.append(f"{setup} lost: {name} ({error})")
        elif not error and name in accepted:
            problems.append(f"{setup} has it after all, remove it from {LOSSES.name}: {name}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True)
    parser.add_argument("--setup", required=True)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--after-restart", action="store_true")
    args = parser.parse_args()

    server = Server(args.url, json.loads(args.state.read_text()) if args.after_restart else {})
    outcomes: dict[str, str | None] = {}
    problems: list[str] = []
    for name, _, after_restart, check in ABILITIES:
        if after_restart != args.after_restart:
            continue
        try:
            check(server)
            outcomes[name] = None
        except Exception as exc:  # noqa: BLE001 - one lost ability must not hide the next
            outcomes[name] = f"{type(exc).__name__}: {exc}"[:400]
        print(f"{'ok  ' if outcomes[name] is None else 'LOST'} {name}")
    if not args.after_restart:
        try:
            reply = server.call("sync_state", response_text="About to restart", complexity=0.3, confidence=0.8,
                                response_mode="full")
            server.state["prediction_kept"] = first(reply, "prediction_id")
            need(server.state["prediction_kept"], "no prediction id")
            time.sleep(1)
        except Exception as exc:  # noqa: BLE001 - a problem here, or an accepted loss after the restart would hide it
            problems.append(f"{args.setup}: no prediction to try after the restart ({exc})")
        args.state.write_text(json.dumps(server.state))

    problems += judge(args.setup, outcomes, json.loads(LOSSES.read_text(encoding="utf-8")))
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
