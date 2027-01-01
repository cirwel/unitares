"""One-shot Grok Build client for the host adapter.

Grok on this lane is the operator's Grok Build subscription, reached through
the optional ``cursor_sdk`` package (the same local agent runtime T3 Code
uses). There is no standalone ``grok`` consult CLI. The client:

* runs a local agent with ``tools=[]``, so the model can only answer in text;
* uses a fresh empty temporary directory, refused if a parent holds ``.git``,
  ``.agents``, or ``AGENTS.md``;
* does not load project, user or plugin settings;
* uses a saved Grok Build login. The consult lane blanks ``CURSOR_API_KEY``.

Prints exactly one JSON line with schema ``unitares.grok_cli_result.v1``.
``cursor_sdk`` is imported only inside this client, never by the server.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, TextIO

RESULT_SCHEMA = "unitares.grok_cli_result.v1"
DEFAULT_MODEL = "grok-4.7"
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
DEFAULT_TIMEOUT_S = 225
MAX_TIMEOUT_S = 3600

TEXT_ONLY = (
    "\n\nDo not run commands, read files, or use any tools. Everything you need "
    "is above. Answer directly with the JSON object as your final text reply."
)

PROJECT_MARKERS = (".git", ".agents", "AGENTS.md")
ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
})


class Refusal(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def resolve_model(environ: dict[str, str]) -> str:
    raw = (environ.get("HA_MODEL") or "").strip() or (
        environ.get("HA_DEFAULT_MODEL") or ""
    ).strip()
    model = raw or DEFAULT_MODEL
    if not MODEL_PATTERN.fullmatch(model):
        raise Refusal("HA_MODEL is not a valid model name")
    return model


def timeout_s(environ: dict[str, str]) -> int:
    raw = (environ.get("HA_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_S
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_TIMEOUT_S:
        raise Refusal(f"HA_TIMEOUT_S must be a whole number of seconds, 1 to {MAX_TIMEOUT_S}")
    return int(raw)


def _isolated(root: str) -> bool:
    return not any(
        (parent / marker).exists()
        for parent in Path(root).resolve().parents
        for marker in PROJECT_MARKERS
    )


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, separators=(",", ":")) + "\n")
    out.flush()


def _load_sdk() -> Any:
    try:
        import cursor_sdk  # type: ignore
    except ImportError as exc:
        raise Refusal(
            "cursor_sdk is not installed; Grok consult needs the Grok Build SDK",
            127,
        ) from exc
    return cursor_sdk


def run(environ: dict[str, str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    saved_environ = dict(os.environ)
    rc: int | None = None
    try:
        rc = _run(environ, out, err)
        return rc
    finally:
        # A timeout leaves the SDK worker running in this process. Restoring
        # the stripped environment would put secrets back under that thread.
        if rc != 124:
            os.environ.clear()
            os.environ.update(saved_environ)


def _run(environ: dict[str, str], out: TextIO, err: TextIO) -> int:
    for key in list(os.environ):
        if key not in ENV_ALLOWLIST:
            os.environ.pop(key, None)
    try:
        prompt = environ.get("HA_PROMPT", "")
        if not prompt.strip():
            raise Refusal("HA_PROMPT is empty")
        budget = timeout_s(environ)
        model = resolve_model(environ)
        sdk = _load_sdk()
    except Refusal as refusal:
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "ERROR",
            "response": "",
            "model": None,
            "provider": "xai",
            "session_id": None,
            "tokens": {},
            "duration_ms": None,
            "exit_code": refusal.code,
            "error": str(refusal),
        })
        err.write(f"grok_cli_client: {refusal}\n")
        return refusal.code

    tmp = tempfile.TemporaryDirectory(
        prefix="unitares-grok-lane-", ignore_cleanup_errors=True
    )
    root = tmp.name
    try:
        if not _isolated(root):
            msg = "the temporary directory is inside a project (a parent holds .git, .agents, or AGENTS.md)"
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": "xai",
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 2,
                "error": msg,
            })
            err.write(f"grok_cli_client: {msg}\n")
            return 2

        workspace = os.path.join(root, "workspace")
        os.mkdir(workspace, 0o700)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = None
        try:
            options_kwargs: dict[str, Any] = {
                "model": model,
                "tools": [],
                "local": sdk.LocalAgentOptions(cwd=workspace, setting_sources=[]),
            }
            future = pool.submit(
                sdk.Agent.prompt, prompt + TEXT_ONLY, sdk.AgentOptions(**options_kwargs)
            )
            result = future.result(timeout=budget)
        except concurrent.futures.TimeoutError:
            if future is not None and future.done():
                pool.shutdown(wait=True)
                sdk_exc = future.exception()
                if sdk_exc is None:
                    result = future.result()
                else:
                    msg = str(sdk_exc).strip() or sdk_exc.__class__.__name__
                    _emit(out, {
                        "schema": RESULT_SCHEMA,
                        "status": "ERROR",
                        "response": "",
                        "model": None,
                        "provider": "xai",
                        "session_id": None,
                        "tokens": {},
                        "duration_ms": None,
                        "exit_code": 1,
                        "error": msg[:300],
                    })
                    err.write(f"grok_cli_client: {msg}\n")
                    return 1
            else:
                pool.shutdown(wait=False, cancel_futures=True)
                msg = f"Grok Build timed out after {budget}s"
                _emit(out, {
                    "schema": RESULT_SCHEMA,
                    "status": "ERROR",
                    "response": "",
                    "model": None,
                    "provider": "xai",
                    "session_id": None,
                    "tokens": {},
                    "duration_ms": None,
                    "exit_code": 124,
                    "error": msg,
                })
                err.write(f"grok_cli_client: {msg}\n")
                out.flush()
                err.flush()
                return 124
        except Exception as exc:  # noqa: BLE001 - SDK errors become the envelope
            pool.shutdown(wait=False, cancel_futures=True)
            msg = str(exc).strip() or exc.__class__.__name__
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": "xai",
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 1,
                "error": msg[:300],
            })
            err.write(f"grok_cli_client: {msg}\n")
            return 1
        pool.shutdown(wait=True)

        status = str(getattr(result, "status", "") or "")
        text = getattr(result, "result", None)
        response = text if isinstance(text, str) else ""
        served = getattr(result, "model", None)
        served_model = served.strip() if isinstance(served, str) and served.strip() else None
        agent_id = getattr(result, "agent_id", None) or getattr(result, "id", None)
        used_tools = any(
            getattr(result, name, None)
            for name in ("tool_calls", "tools_used", "tool_events", "tools")
        )
        ok = (
            status in ("finished", "complete", "completed", "")
            and bool(response.strip())
            and not used_tools
        )
        if ok:
            error = None
        elif used_tools:
            error = "Grok Build used a tool"
        elif status not in ("finished", "complete", "completed", ""):
            error = f"Grok Build run ended as {status}"
        else:
            error = "Grok Build returned an empty response"
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "SUCCESS" if ok else "ERROR",
            "response": response if ok else "",
            "model": served_model,
            "provider": "xai",
            "session_id": agent_id if isinstance(agent_id, str) else None,
            "tokens": {},
            "duration_ms": None,
            "exit_code": 0 if ok else 1,
            **({"error": error} if error else {}),
        })
        return 0 if ok else 1
    finally:
        # ignore_cleanup_errors is set, so a hung worker racing rmtree cannot
        # block the timeout exit. os._exit skips TemporaryDirectory finalizers,
        # so cleanup has to happen here.
        tmp.cleanup()


def main() -> int:
    rc = run(dict(os.environ))
    if rc == 124:
        # A hung SDK call lives on a non-daemon worker thread. Returning would
        # keep this one-shot process alive until that call finished.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(124)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
