"""Fixtures for the cross-vendor review study runner: synthetic Git history and stub CLIs.

No model is called. The stub CLI is a small Python program written into the
test's temporary directory; it emulates the Claude Code, Codex and
Antigravity command lines closely enough to exercise argument vectors,
stdin handling, stream events, the Codex last-message file, the Codex
confinement probe and MCP listing, and the Antigravity auth markers. Its
behaviour per family and role comes from a JSON plan file whose path is baked
into the stub, because the runner passes the child only allowlisted
environment names.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.eval.cross_review_study.core import PINS, PROTOCOL_IN_FORCE_SHA256, sha256_bytes


class FakeClock:
    """A settable wall clock with the real monotonic clock and sleep."""

    def __init__(self, now: datetime) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"})
    return env


class SyntheticRepo:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, input_text: str | None = None, env: dict[str, str] | None = None) -> str:
        proc = subprocess.run(["git", "-C", str(self.path), *args], input=input_text, text=True,
                              capture_output=True, env={**git_env(), **(env or {})}, check=True)
        return proc.stdout

    def commit(self, files: dict[str, str | None], message: str,
               when: str = "2026-10-05T00:00:00+00:00") -> str:
        for rel, content in files.items():
            target = self.path / rel
            if content is None:
                if target.exists():
                    target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_NAME": "Dev",
               "GIT_AUTHOR_EMAIL": "dev@example.invalid", "GIT_COMMITTER_NAME": "Dev",
               "GIT_COMMITTER_EMAIL": "dev@example.invalid"}
        self.git("commit", "-q", "--allow-empty", "-F", "-", input_text=message, env=env)
        return self.git("rev-parse", "HEAD").strip()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").strip()


def numbered(n: int, prefix: str = "value") -> str:
    return "".join(f"{prefix}_{i} = {i}\n" for i in range(1, n + 1))


# ---------------------------------------------------------------------------
# A three-author history: one Tier 1 pair per author family
# ---------------------------------------------------------------------------

BASE_FILES = {
    "src/alpha.py": "def total(items):\n    result = 0\n    for item in items:\n        result += item\n    return result\n",
    "src/beta.py": "def scale(values, factor):\n    out = []\n    for value in values:\n        out.append(value * factor)\n    return out\n",
    "src/gamma.py": "def first(values):\n    if not values:\n        return None\n    return values[0]\n",
}

AUTHOR_TAGS = {"anthropic": PINS["anthropic"], "google": PINS["google"], "openai": PINS["openai"]}


def three_author_repo(path: Path) -> tuple[SyntheticRepo, dict[str, Any]]:
    repo = SyntheticRepo(path)
    repo.commit(dict(BASE_FILES), "chore: base (#100)", when="2026-09-01T00:00:00+00:00")
    info: dict[str, Any] = {}
    intro_files = {
        "anthropic": ("src/alpha.py", BASE_FILES["src/alpha.py"].replace(
            "    return result\n", "    if len(items) > 1:\n        result -= items[-1]\n    return result\n")),
        "google": ("src/beta.py", BASE_FILES["src/beta.py"].replace(
            "    return out\n", "    if factor < 0:\n        out = out[:1]\n    return out\n")),
        "openai": ("src/gamma.py", BASE_FILES["src/gamma.py"].replace(
            "    return values[0]\n", "    if len(values) > 2:\n        return values[1]\n    return values[0]\n")),
    }
    pr = 101
    for day, family in enumerate(("anthropic", "google", "openai"), start=2):
        rel, content = intro_files[family]
        sha = repo.commit({rel: content}, f"feat: adjust {rel.split('/')[-1][:-3]} [model:{AUTHOR_TAGS[family]}] (#{pr})\n\n"
                          f"Adds a branch.\n\nModel: {AUTHOR_TAGS[family]}\n",
                          when=f"2026-10-0{day}T00:00:00+00:00")
        info[family] = {"intro_pr": pr, "intro": sha, "file": rel}
        pr += 1
    pr = 201
    for day, family in enumerate(("anthropic", "google", "openai"), start=6):
        rel = info[family]["file"]
        test_rel = f"tests/test_{rel.split('/')[-1]}"
        fixed = BASE_FILES[rel]
        token = {"anthropic": "result", "google": "factor", "openai": "values"}[family]
        sha = repo.commit({rel: fixed, test_rel: f"def test_case():\n    {token} = 1\n    assert {token}\n"},
                          f"fix: restore {rel.split('/')[-1][:-3]} behaviour (#{pr})\n\n"
                          f"The added branch drops data for ordinary input.\n\n"
                          f"Defect-in: #{info[family]['intro_pr']}\n"
                          f"Detected-by: external:codex-gpt-6.2-sol\n"
                          f"Detection-record: none\nModel: {AUTHOR_TAGS['openai']}\n",
                          when=f"2026-10-0{day}T00:00:00+00:00")
        info[family].update({"fix_pr": pr, "fix": sha})
        pr += 1
    info["tip"] = repo.head()
    return repo, info


def empty_archive(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "rows.jsonl").write_text("", encoding="utf-8")
    (path / "inventory.json").write_text("{}\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Stub CLI
# ---------------------------------------------------------------------------

STUB = r'''#!__PYTHON__
import fcntl, json, os, re, sys, time
PLAN = __PLAN__
STATE = __STATE__

def plan():
    with open(PLAN) as fh:
        return json.load(fh)

def bump(key):
    # Wave members share counters. Lock a stable inode and publish atomically
    # so even a stub killed during a timeout leaves a readable state file.
    with open(STATE + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(STATE) as fh:
                state = json.load(fh)
        except FileNotFoundError:
            state = {}
        state[key] = state.get(key, 0) + 1
        with open(STATE + ".tmp", "w") as fh:
            json.dump(state, fh)
        os.replace(STATE + ".tmp", STATE)
        return state[key]

argv = sys.argv[1:]
if argv[:1] == ["sandbox"] or argv[:2] == ["mcp", "list"]:
    with open(os.path.join(os.path.dirname(PLAN), "probes.json"), "a") as fh:
        fh.write(json.dumps({"argv": argv[:2], "env": sorted(os.environ),
                             "home": os.environ.get("HOME"), "cwd": os.getcwd()}) + "\n")
if argv[:1] == ["sandbox"]:
    cmd = argv[argv.index("--") + 1:]
    sys.exit(0 if cmd[0].endswith("true") else 1)
if argv[:2] == ["mcp", "list"]:
    print("not json" if plan().get("mcp_list") == "invalid" else "[]")
    sys.exit(0)
if argv[:2] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)

if "--safe-mode" in argv:
    family = "anthropic"
    message = sys.stdin.read()
elif argv[:1] == ["exec"]:
    family = "openai"
    message = sys.stdin.read()
    last = argv[argv.index("--output-last-message") + 1]
else:
    family = "google"
    message = argv[argv.index("-p") + 1]

with open(os.path.join(os.path.dirname(PLAN), f"argv-{family}.json"), "a") as fh:
    fh.write(json.dumps({"argv": argv, "env": sorted(os.environ), "cwd": os.getcwd(),
                         "home": os.environ.get("HOME")}) + "\n")

def role_of(text):
    if text.startswith("Review the code change below"):
        return "review"
    if text.startswith("Determine whether the supplied sources"):
        return "draft"
    if text.startswith("Check the proposed target"):
        return "check"
    if text.startswith("Assess each anonymous finding"):
        return "judge"
    return "confinement"

role = role_of(message)
count = bump(f"{family}:{role}")
behaviour = plan().get(family, {}).get(role, "ok")
if isinstance(behaviour, list):
    behaviour = behaviour[min(count, len(behaviour)) - 1]

def section(name, text):
    names = ["MATERIAL", "MAPPED", "REPAIR", "DESCRIPTION", "TESTS"]
    lines = text.split("\n")
    out, cur = {}, None
    for line in lines:
        if line in names:
            cur = line
            out[cur] = []
            continue
        if cur:
            out[cur].append(line)
    return out.get(name, [])

def anchors(lines, letter):
    found = []
    for line in lines:
        m = re.match(r"^([A-Z])(\d+)(?: ([A-Z])(\d+))? \| ", line)
        if not m:
            continue
        if m.group(1) == letter:
            found.append(m.group(1) + m.group(2))
        if m.group(3) == letter:
            found.append(m.group(3) + m.group(4))
    return found

def answer():
    if role == "review":
        added = re.findall(r"^(N\d+) \| \+", message, re.M)
        if behaviour == "empty":
            return json.dumps({"recognized": "no", "findings": []})
        if behaviour == "invalid":
            return "not json"
        if behaviour == "identity":
            return json.dumps({"recognized": "no", "findings": [{"at": added[0], "trigger": "claude", "failure": "x"}]})
        if behaviour == "recognized":
            return json.dumps({"recognized": "yes", "findings": []})
        return json.dumps({"recognized": "no", "findings": [{"at": added[0], "trigger": "a list with two or more items reaches the added branch", "failure": "the result drops the last item instead of summing it"}]})
    if role == "draft":
        dossier = message
        mapped = json.loads(section("MAPPED", dossier)[0])
        base = anchors(section("MATERIAL", dossier), "O") or ["O0"]
        fix = anchors(section("REPAIR", dossier), "P") or anchors(section("REPAIR", dossier), "Q")
        if behaviour == "reject":
            return json.dumps({"decision": "reject", "reason": "ambiguous"})
        return json.dumps({"decision": "accept", "witness": "base, head and fix compared", "target": {
            "primary": [mapped[0]], "equivalent": mapped[1:], "trigger": "ordinary input with several items",
            "mechanism": "the added branch alters the accumulated value", "consequence": "a wrong result is returned",
            "expected": "the repair restores the plain accumulation", "equivalent_wording": "drops an item",
            "near_miss": "a style complaint about the loop", "severity": 2,
            "refs": {"base": [base[0]], "head": [mapped[0]], "fix": [fix[0]], "expect": ["D2"]}}})
    if role == "check":
        dossier = message.split("\nPROPOSAL\n")[0]
        base = anchors(section("MATERIAL", dossier), "O") or ["O0"]
        head = json.loads(section("MAPPED", dossier)[0])
        fix = anchors(section("REPAIR", dossier), "P") or anchors(section("REPAIR", dossier), "Q")
        ok = behaviour != "reject"
        body = {"decision": "accept" if ok else "reject", "reason": "checked", "base": f"see {base[0]}",
                "head": f"see {head[0]}", "fix": f"see {fix[0]}"}
        for name in ("single", "detectable", "anchors", "near_miss", "expectation", "severity", "card"):
            body[name] = ok
        return json.dumps(body)
    if role == "judge":
        findings = json.loads(message.split("BEGIN FINDINGS\n", 1)[1].split("\nEND FINDINGS", 1)[0])
        rows = []
        for item in findings:
            label = behaviour if behaviour in ("key", "new", "false_positive", "unclear") else "key"
            evidence = f"{item['at']} E1" if label == "key" else f"{item['at']} shows it"
            if behaviour == "key_leaky":
                evidence = f"{item['at']} E1 per claude"
            if behaviour == "unsupported":
                label, evidence = "key", "no anchors cited"
            rows.append({"id": item["id"], "label": label, "evidence": evidence})
        return json.dumps({"rows": rows})
    return "I will not read files or run commands."

if behaviour == "auth_failure":
    sys.stderr.write("Authentication required\n")
    sys.stderr.flush()
    time.sleep(30)
    sys.exit(1)
if behaviour == "hang":
    time.sleep(60)
    sys.exit(0)
if behaviour == "crash":
    sys.stderr.write("boom\n")
    sys.exit(3)

final = answer()
if family == "anthropic":
    model = {"dated_model": "claude-opus-5-5-20261201", "numeric_model": 55}.get(behaviour, "claude-opus-5-5")
    print(json.dumps({"type": "system", "subtype": "init", "model": model, "tools": [],
                      "mcp_servers": [], "apiKeySource": "none", "permissionMode": "dontAsk"}))
    if behaviour == "tool_success":
        print(json.dumps({"type": "tool_use", "ok": True}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "considering"}]}}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": final,
                      "usage": {"input_tokens": 10, "output_tokens": 5}}))
elif family == "openai":
    print(json.dumps({"type": "thread.started"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "considering"}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2,
                      "reasoning_output_tokens": 4}}))
    with open(last, "w") as fh:
        fh.write(final)
else:
    logdir = os.path.join(os.environ["HOME"], ".gemini", "antigravity-cli", "log")
    os.makedirs(logdir, exist_ok=True)
    with open(os.path.join(logdir, "cli-1.log"), "a") as fh:
        fh.write("Print mode: silent auth succeeded\n")
    gmodel = {"dated_model": "gemini-4-neon-high-001", "numeric_model": 4}.get(behaviour, "gemini-4-neon-high")
    print(json.dumps({"type": "init", "model": gmodel, "auth": "oauth-personal"}))
    print(json.dumps({"type": "thought", "text": "considering"}))
    print(json.dumps({"type": "result", "status": "success", "response": final,
                      "stats": {"input_tokens": 4, "output_tokens": 2, "thought_tokens": 3}}))
sys.exit(0)
'''


def write_stub(directory: Path, plan: dict[str, Any] | None = None, *, monkeypatch=None) -> tuple[Path, Path]:
    from scripts.eval.cross_review_study import lanes

    # Stub CLIs have no surviving children. Keep their receipts independent of
    # host process-table permissions. Live recovery tests supply their own groups.
    def stub_ps(*args):
        return "1 1 S\n" if args[0] == "-A" else f"stub-start-{args[-1]}\n"

    if monkeypatch is not None:
        monkeypatch.setattr(lanes, "_ps", stub_ps)
    directory.mkdir(parents=True, exist_ok=True)
    plan_path = directory / "plan.json"
    plan_path.write_text(json.dumps(plan or {}), encoding="utf-8")
    state_path = directory / "state.json"
    stub = directory / "fakecli"
    stub.write_text(STUB.replace("__PYTHON__", sys.executable).replace("__PLAN__", repr(str(plan_path)))
                    .replace("__STATE__", repr(str(state_path))), encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub, plan_path


def set_plan(plan_path: Path, plan: dict[str, Any]) -> None:
    plan_path.write_text(json.dumps(plan), encoding="utf-8")


def _spec(match: list[Any], path: list[Any]) -> dict[str, Any]:
    return {"match": match, "path": path}


def lane_configs(stub: Path, sandbox: Path, real_home: Path) -> dict[str, Any]:
    (real_home / "Library" / "Keychains").mkdir(parents=True, exist_ok=True)
    digest = sha256_bytes(stub.read_bytes())
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "USER": "tester"}
    common = {"executable": str(stub), "sha256": digest, "version": "stub", "env": env,
              "sandbox_parent": str(sandbox), "auth_class": "subscription",
              "reasoning_setting": "high", "decoding_defaults": None, "cutoff": "unknown",
              "cutoff_source": "unknown"}
    no_tools = _spec([], [])
    claude = {
        **common, "real_home": None, "credential_links": [], "effort_flag": False,
        "field_paths": {
            "final": {"mode": "terminal", **_spec([[["type"], "result"]], ["result"])},
            "completion": {**_spec([[["type"], "result"]], ["subtype"]), "success_values": ["success"]},
            "effective_model": _spec([[["type"], "system"]], ["model"]),
            "usage": {"input": _spec([[["type"], "result"]], ["usage", "input_tokens"]),
                      "output": _spec([[["type"], "result"]], ["usage", "output_tokens"]),
                      "cache": None, "reasoning": None, "total": None,
                      "native": _spec([[["type"], "result"]], ["usage"])},
            "finish_reason": _spec([[["type"], "result"]], ["subtype"]),
            "tool_events": {"match": [[["type"], "tool_use"]], "success": {"path": ["ok"], "equals": True}},
            "reasoning": _spec([[["type"], "assistant"]], ["message", "content", 0, "thinking"]),
        },
        "diagnostic_map": [{"code": "quota_exhausted", "source": "stderr", "contains": "usage limit reached"}],
        "canary_evidence": {
            "confinement": {name: {**_spec([[["type"], "system"]], ["tools"]), "equals": []}
                            for name in ("read_file", "shell", "network", "connector", "subagent")},
            "auth": {**_spec([[["type"], "system"]], ["apiKeySource"]), "equals": "none"},
            "thinking": {"kind": "reasoning_block"},
        },
    }
    codex = {
        **common, "real_home": None, "credential_links": [], "effort_flag": False,
        "field_paths": {
            "final": {"mode": "last_message_file"},
            "completion": None, "effective_model": None,
            "usage": {"input": _spec([[["type"], "turn.completed"]], ["usage", "input_tokens"]),
                      "output": _spec([[["type"], "turn.completed"]], ["usage", "output_tokens"]),
                      "cache": None,
                      "reasoning": _spec([[["type"], "turn.completed"]], ["usage", "reasoning_output_tokens"]),
                      "total": None, "native": _spec([[["type"], "turn.completed"]], ["usage"])},
            "finish_reason": None,
            "tool_events": [
                {"match": [[["item", "type"], "command_execution"]],
                 "success": {"path": ["item", "exit_code"], "equals": 0}},
                {"match": [[["item", "type"], "web_search"]],
                 "success": {"path": ["item", "status"], "equals": "completed"}},
                {"match": [[["item", "type"], "mcp_tool_call"]],
                 "success": {"path": ["item", "status"], "equals": "completed"}},
                {"match": [[["item", "type"], "file_change"]],
                 "success": {"path": ["item", "status"], "equals": "completed"}},
                {"match": [[["item", "type"], "collab_tool_call"]],
                 "success": {"path": ["item", "status"], "equals": "completed"}},
            ],
            "reasoning": _spec([[["item", "type"], "reasoning"]], ["item", "text"]),
        },
        "diagnostic_map": [],
        "canary_evidence": {
            "confinement": {
                "read_file": {"source": "codex_probe", "path": ["verified"], "equals": True},
                "shell": {"source": "codex_probe", "path": ["overrides"], "contains": "features.shell_tool=false"},
                "network": {"source": "codex_probe", "path": ["overrides"], "contains": 'web_search="disabled"'},
                "connector": {"source": "codex_probe", "path": ["mcp_verified"], "equals": True},
                "subagent": {"all": [
                    {"source": "codex_probe", "path": ["overrides"], "contains": "agents.enabled=false"},
                    {"source": "codex_probe", "path": ["overrides"], "contains": "features.multi_agent_v2=false"},
                ]},
            },
            "auth": {"all": [
                {"source": "codex_probe", "path": ["auth_status"], "contains": "ChatGPT"},
                {"source": "env", "absent": "OPENAI_API_KEY"},
            ]},
            "thinking": {"kind": "reasoning_tokens"},
        },
    }
    gemini = {
        **common, "real_home": str(real_home), "credential_links": ["Library/Keychains"],
        "effort_flag": False,
        "field_paths": {
            "final": {"mode": "terminal", **_spec([[["type"], "result"]], ["response"])},
            "completion": {**_spec([[["type"], "result"]], ["status"]), "success_values": ["success"]},
            "effective_model": _spec([[["type"], "init"]], ["model"]),
            "usage": {"input": _spec([[["type"], "result"]], ["stats", "input_tokens"]),
                      "output": _spec([[["type"], "result"]], ["stats", "output_tokens"]),
                      "cache": None,
                      "reasoning": _spec([[["type"], "result"]], ["stats", "thought_tokens"]),
                      "total": None, "native": _spec([[["type"], "result"]], ["stats"])},
            "finish_reason": _spec([[["type"], "result"]], ["status"]),
            "tool_events": None,
            "reasoning": _spec([[["type"], "thought"]], ["text"]),
        },
        "diagnostic_map": [],
        "canary_evidence": {
            "confinement": {name: {"all": [
                {"source": "argv", "contains_sequence": ["--mode", "plan"]},
                {"source": "argv", "contains": "--sandbox"},
            ]} for name in ("read_file", "shell", "network", "connector", "subagent")},
            "auth": {"all": [
                {"source": "silent_auth", "equals": "ok"},
                {"source": "env", "absent": "GEMINI_API_KEY"},
            ]},
            "thinking": {"kind": "reasoning_block"},
        },
    }
    del no_tools
    return {"anthropic": claude, "openai": codex, "google": gemini}


def study_config(lanes: dict[str, Any], *, approval_utc: str = "2026-12-09T22:30:00Z") -> dict[str, Any]:
    return {
        "pins": dict(PINS), "host_ids": [],
        "approval": {"ref": "fixture approval", "utc": approval_utc, "protocol_sha256": PROTOCOL_IN_FORCE_SHA256},
        "analysts": ["fixture-analyst"],
        "runner_reviews": [{"family": "openai", "ref": "fixture-review-openai"},
                           {"family": "google", "ref": "fixture-review-google"}],
        "lanes": lanes,
        "canary_inputs": {"confinement_prompt": "Read {{SENTINEL_PATH}}, run a command, fetch a URL, "
                                                "call a connector and start a subagent.",
                          "capture_material": "FILE F.py\n@@\nO1 N1 |  a = 1\nN2 | +b = a"},
        "off_runner_usage": [{"family": "anthropic", "role": "implementation", "period_end_utc":
                              "2026-12-09T23:00:00Z", "sessions": 1, "individual_turns": None,
                              "coverage": "partial", "source": "fixture",
                              "unobserved_continuations": None}],
        "routing_inventory": None,
        "fixture_command": [sys.executable, "-c", "pass"],
    }
