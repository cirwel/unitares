#!/usr/bin/env python3
"""Advanced bare-metal UNITARES setup assistant.

Runs scripts/dev/unitares_doctor.py for diagnosis, prints remediation commands
for any failing checks, scaffolds ~/.unitares/ and an optional secrets env file
(~/.config/unitares/secrets.env, or $UNITARES_SECRETS_ENV) under --apply, and
generates copy-pasteable stdio MCP snippets for detected clients (Claude Code,
Codex, Gemini CLI, Copilot CLI).

This is not the supported Tier-1 installer. The release-tagged Docker Compose
quickstart in README.md is the default install path; this helper exists for
operators who deliberately choose the source-based macOS playbook.

Setup PRINTS commands. It does NOT install postgres, run SQL, invoke brew, or
modify MCP client config files. The two filesystem mutations under --apply are
bounded exceptions: scaffolding ~/.unitares/ and the secrets env file.

Usage:
    python3 scripts/install/setup.py            # interactive, dry-run
    python3 scripts/install/setup.py --apply    # mutate the two paths
    python3 scripts/install/setup.py --json     # machine-readable plan
    python3 scripts/install/setup.py --apply --non-interactive --json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
from dataclasses import dataclass, asdict
from pathlib import Path

SCHEMA_VERSION = 1

# REPO_ROOT derivation. The script lives at scripts/install/setup.py, so
# Path(__file__).resolve().parent.parent.parent is the repo root. This pattern
# matches scripts/dev/unitares_doctor.py and is robust against `cd`, symlinks,
# and worktrees. Do not "simplify" to os.getcwd() — that breaks when the user
# runs the script from any cwd other than the repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DOCTOR_SCRIPT = REPO_ROOT / "scripts" / "dev" / "unitares_doctor.py"


class DoctorError(RuntimeError):
    """Raised when the doctor subprocess emits something we cannot parse.
    Nonzero exit codes from doctor are NOT errors — failed checks are normal.
    Only invalid JSON or a missing executable raise this.
    """


@dataclass
class PlanItem:
    """One actionable item in the wizard's plan. Phase 1 items are
    remediation commands the user copy-pastes; phase 2 items are filesystem
    operations setup will perform under --apply; phase 3 items are
    MCP-client snippets the user pastes into their own config files.
    """
    phase: int  # 1 = remediation, 2 = mkdir/file, 3 = snippet
    kind: str   # "remediation" | "mkdir" | "file" | "snippet"
    finding: str = ""        # phase 1: doctor finding name
    command: str = ""        # phase 1: shell command to run
    path: str = ""           # phase 2: filesystem target
    mode: str = ""           # phase 2: octal mode as string
    client: str = ""         # phase 3: client name (claude_code, codex, etc.)
    config_path: str = ""    # phase 3: target config file
    snippet: str = ""        # phase 3: copy-paste payload
    applied: bool = False
    note: str = ""           # human-readable note (e.g., superuser caveat)


# Remediation commands keyed by doctor finding name. Lookup misses fall through
# to a generic "see doctor output" message. The schema-migrations entry routes
# through the canonical bootstrap separately so ordering has one owner.
_REMEDIATIONS = {
    "postgres_running":
        "brew install postgresql@17 && brew services start postgresql@17",
    "redis_continuity":
        "brew install redis && brew services start redis",
    "governance_database":
        "createdb -h localhost governance",
    "pg_extensions":
        "psql \"${DB_POSTGRES_URL:-postgresql://localhost:5432/governance}\" "
        "-f db/postgres/init-extensions.sql",
    "secrets_file":  # mode-fail variant; the missing-file variant is phase 2
        "chmod 600 \"${UNITARES_SECRETS_ENV:-$HOME/.config/unitares/secrets.env}\"",
    "anchor_directory":
        "mkdir -m 700 ~/.unitares",
}

_REMEDIATION_NOTES = {
    "schema_migrations":
        "This command previews SQL only. Missing schema does not prove database "
        "ownership. For a deliberately new source-install database, follow the "
        "creation and ownership-marking commands in docs/install/PLAYBOOK.md "
        "before applying bootstrap. Use migrations for an existing installation.",
    "pg_extensions":
        "Creating PostgreSQL extensions (pgcrypto, pg_trgm; optional pgvector) "
        "requires a database superuser. Homebrew PostgreSQL makes the current "
        "macOS user the local superuser; it does not create a postgres role by "
        "default.",
    "redis_continuity":
        "Redis is optional (PostgreSQL holds durable sessions, pins, anchors, "
        "OAuth, and cooldowns). Start Redis or unset REDIS_URL / set REDIS_ENABLED=0.",
}


def build_remediation(doctor_payload: dict) -> list[PlanItem]:
    """For each fail/warn in the doctor payload, emit a PlanItem with a
    remediation command. pass results are skipped (no action needed).
    """
    items: list[PlanItem] = []
    for r in doctor_payload.get("results", []):
        if r["status"] not in ("fail", "warn"):
            continue
        name = r["name"]
        if name == "schema_migrations":
            command = _build_migrations_command()
        elif name == "secrets_file" and str(r.get("detail", "")).startswith("chmod "):
            # The doctor names the file it actually checked (override, new
            # default, or the legacy fallback); remediate that one, not a
            # path re-derived here that may differ.
            command = r["detail"]
        else:
            command = _REMEDIATIONS.get(
                name,
                f"# No automated remediation for '{name}'. See doctor output: {r['message']}",
            )
        items.append(PlanItem(
            phase=1,
            kind="remediation",
            finding=name,
            command=command,
            note=_REMEDIATION_NOTES.get(name, ""),
        ))
    return items


def _build_migrations_command() -> str:
    """Return the canonical fresh-database bootstrap command.

    The bootstrap script owns the non-trivial ordering between base schemas,
    migrations, and partition functions. Reconstructing that order here
    previously created a second, incomplete install path.
    """
    return "./scripts/install/bootstrap_postgres.sh --dry-run"


SECRETS_TEMPLATE = """\
# UNITARES helper-script secrets — mode 0600, never commit.
# The governance server does NOT read this file: it reads its own process
# environment (.env under Docker Compose, the plist on a launchd install).
# Helper scripts that run beside it (scripts/dev/ship.sh, the BEAM start
# scripts under elixir/) source it only when UNITARES_SECRETS_ENV explicitly
# names this file. Persist that selection in the service environment.
# Keep the `export`: some of those scripts
# source without `set -a`, and an unexported variable never reaches the
# process they launch. For example:
# export LEASE_PLANE_BEARER_TOKEN=
# export UNITARES_HTTP_API_TOKEN=
"""

# New template destination only; launchers require UNITARES_SECRETS_ENV to
# select this file explicitly. Existing credential files are never discovered.
SECRETS_ENV_VAR = "UNITARES_SECRETS_ENV"


def resolve_secrets_path(home: Path, environ: dict | None = None) -> Path:
    env = os.environ if environ is None else environ
    override = (env.get(SECRETS_ENV_VAR) or "").strip()
    if override:
        return Path(override).expanduser()
    default = home / ".config" / "unitares" / "secrets.env"
    return default


def ensure_anchor_dir(path: Path, apply: bool) -> PlanItem:
    """Plan/apply creation of the agent anchor directory.

    Default mkdir mode is umask-dependent and on a typical Mac dev machine
    (umask 022) yields 0o755 — world-readable. Anchor dir holds session state;
    explicit 0o700 is correct.
    """
    item = PlanItem(
        phase=2,
        kind="mkdir",
        path=str(path),
        mode="0o700",
        applied=False,
    )
    if path.is_dir():
        return item  # already exists; nothing to do
    if not apply:
        return item  # dry run; report only
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    item.applied = True
    return item


def ensure_secrets_file(path: Path, apply: bool) -> PlanItem:
    """Plan/apply scaffolding of the secrets env file (resolve_secrets_path).

    Creates parent directories if needed (e.g., ~/.config/unitares/). Writes
    a commented template at mode 0o600. Never overwrites an existing file —
    the doctor flags wrong-mode separately, and we do not want to lose
    the user's keys.
    """
    item = PlanItem(
        phase=2,
        kind="file",
        path=str(path),
        mode="0o600",
        applied=False,
    )
    if path.exists():
        return item  # do not overwrite
    if not apply:
        return item  # dry run
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SECRETS_TEMPLATE)
    os.chmod(path, 0o600)
    item.applied = True
    return item


# Client detection table. Detection path = directory whose existence implies
# the client is installed. config_path = where the user pastes the snippet.
# format = "json" or "toml" — controls render shape in build_snippet().
# These paths were sourced from each client's documented config locations as
# of 2026-04-25; the copilot path is speculative and prints a TODO instead
# of a real snippet (see build_snippet() handling).
_CLIENT_TABLE = {
    "claude_code": {
        "detect_subpath": ".claude",
        "config_subpath": ".claude/settings.json",
        "format": "json",
    },
    "codex": {
        "detect_subpath": ".codex",
        "config_subpath": ".codex/config.toml",
        "format": "toml",
    },
    # Google retired the standalone Gemini CLI on 2026-06-18 and moved
    # individuals onto Antigravity, which keeps its MCP servers in
    # ~/.gemini/config/mcp_config.json (symlinked from ~/.gemini/antigravity/).
    # The old ~/.config/gemini path never existed on a real install, so this
    # entry could not fire; detect the directory Antigravity actually creates.
    "antigravity": {
        "detect_subpath": ".gemini/antigravity",
        "config_subpath": ".gemini/config/mcp_config.json",
        "format": "json",
    },
    "copilot": {
        "detect_subpath": ".config/github-copilot-cli",
        "config_subpath": ".config/github-copilot-cli/config.json",
        "format": "todo",  # speculative — emits a note, not a snippet
    },
}


def detect_clients(home: Path) -> dict[str, dict]:
    """Probe the user's home directory for installed MCP clients.
    Returns {client_name: {"config_path": "...", "format": "..."}}.
    Clients whose detect path is missing are silently skipped.
    """
    out: dict[str, dict] = {}
    for client, entry in _CLIENT_TABLE.items():
        detect_path = home / entry["detect_subpath"]
        if detect_path.is_dir():
            out[client] = {
                "config_path": str(home / entry["config_subpath"]),
                "format": entry["format"],
            }
    return out


DEFAULT_DB_URL = "postgresql://localhost:5432/governance"


MCP_SERVER_NAME = "unitares"
# Name this wizard printed before; clients may still have an entry under it.
OLD_MCP_SERVER_NAME = "unitares-governance"


def old_entry_note(config_path: str, fmt: str) -> str:
    """Advice when the client's config still has an entry under the old name.

    Two entries for one server connect twice, so the old one should be renamed
    rather than left beside the new snippet. A config that is missing or cannot
    be read or parsed gives no advice.
    """
    try:
        text = Path(config_path).read_text(encoding="utf-8")
        if fmt == "json":
            servers = json.loads(text).get("mcpServers", {})
        elif fmt == "toml":
            servers = tomllib.loads(text).get("mcp_servers", {})
        else:
            return ""
        found = OLD_MCP_SERVER_NAME in servers
    except (OSError, ValueError, AttributeError, TypeError):
        return ""
    if not found:
        return ""
    return (
        f"This file already has an entry named {OLD_MCP_SERVER_NAME}, the old name. "
        f"Rename or replace it instead of adding a second one, and update any "
        f"permission rules that use the old name."
    )


def build_snippet(
    client: str,
    config_path: str,
    fmt: str,
    repo_root: Path,
    proxy_url: str | None,
) -> PlanItem:
    """Render a copy-pasteable MCP server entry for one client.

    The snippet points at src/mcp_server_std.py (stdio transport, local mode).
    If proxy_url is set, an additional UNITARES_STDIO_PROXY_HTTP_URL env entry
    is added so the stdio process forwards to a remote HTTP governance server.
    """
    server_path = str(repo_root / "src" / "mcp_server_std.py")
    env: dict[str, str] = {"DB_POSTGRES_URL": DEFAULT_DB_URL}
    if proxy_url:
        env["UNITARES_STDIO_PROXY_HTTP_URL"] = proxy_url

    if fmt == "todo":
        snippet = (
            f"# TODO: Copilot CLI MCP config format is speculative as of 2026-04-25.\n"
            f"# Verify the actual config schema before pasting. Equivalent payload:\n"
            f"#   command: python3\n"
            f"#   args:    [{server_path}]\n"
            f"#   env:     {dict(env)}"
        )
    elif fmt == "json":
        snippet = json.dumps(
            {
                MCP_SERVER_NAME: {
                    "command": "python3",
                    "args": [server_path],
                    "env": env,
                }
            },
            indent=2,
        )
    elif fmt == "toml":
        # TOML strings: escape backslashes and double quotes. Mac paths rarely
        # contain either, but a path with a literal quote would otherwise break
        # the user's config silently when they paste.
        def _toml_str(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')

        env_lines = "\n".join(
            f'{k} = "{_toml_str(v)}"' for k, v in env.items()
        )
        snippet = (
            f"[mcp_servers.{MCP_SERVER_NAME}]\n"
            f'command = "python3"\n'
            f'args = ["{_toml_str(server_path)}"]\n\n'
            f"[mcp_servers.{MCP_SERVER_NAME}.env]\n"
            f"{env_lines}\n"
        )
    else:
        raise ValueError(f"unknown snippet format: {fmt!r}")

    return PlanItem(
        phase=3,
        kind="snippet",
        client=client,
        config_path=config_path,
        snippet=snippet,
        note=old_entry_note(config_path, fmt),
    )


def run_pipeline(
    *,
    apply: bool,
    home: Path,
    proxy_url: str | None,
) -> dict:
    """Execute all five phases. Returns a dict shaped like the --json schema.

    Phase 1 always runs (read-only doctor + remediation generation).
    Phase 2 emits items for the two filesystem targets; mutates only with
    apply=True and only when targets are missing.
    Phase 3 detects clients and emits snippets (always print-only).
    Phase 4 re-runs doctor IFF apply=True (no point re-running in dry mode).
    """
    initial = run_doctor()
    plan: list[PlanItem] = []

    # Phase 1: remediation for fail/warn doctor results.
    plan.extend(build_remediation(initial))

    # Phase 2: filesystem scaffolding.
    plan.append(ensure_anchor_dir(home / ".unitares", apply=apply))
    secrets_path = resolve_secrets_path(home)
    plan.append(ensure_secrets_file(secrets_path, apply=apply))

    # Phase 3: client detection + snippet generation.
    detected = detect_clients(home)
    repo_root = REPO_ROOT
    for client, info in detected.items():
        plan.append(build_snippet(
            client=client,
            config_path=info["config_path"],
            fmt=info["format"],
            repo_root=repo_root,
            proxy_url=proxy_url,
        ))

    # Phase 4: re-run doctor only when we actually mutated something.
    final = run_doctor() if apply else None

    # exit_code: 0 only if there are no fails. On --apply, gate on the post-
    # mutation doctor. On dry-run, gate on the initial doctor — this makes
    # `setup.py --json --non-interactive` usable as a CI gate that catches
    # failing checks even when no remediation was attempted.
    gate_payload = final if final is not None else initial
    has_fail = any(r["status"] == "fail" for r in gate_payload.get("results", []))
    exit_code = 1 if has_fail else 0

    return {
        "schema_version": SCHEMA_VERSION,
        "doctor_initial": initial,
        "plan": plan,
        "doctor_final": final,
        "exit_code": exit_code,
    }


def bootstrap_check() -> None:
    """Verify the MCP SDK is importable. Setup is not stdlib-only — it shares
    the server's runtime deps. If mcp is missing, exit early with the canonical
    install command before doing any work.
    """
    try:
        import mcp  # noqa: F401
    except ImportError:
        print(
            "MCP SDK not found. Run:\n"
            "    pip install -r requirements/full.txt -c constraints.txt",
            file=sys.stdout,
        )
        sys.exit(2)


def run_doctor() -> dict:
    """Spawn unitares_doctor.py --json --mode=local and return the parsed
    payload. A nonzero exit code is normal (any local check failed); the
    payload is still complete. Only invalid JSON raises DoctorError.
    """
    proc = subprocess.run(
        [
            sys.executable,
            str(DOCTOR_SCRIPT),
            "--json",
            "--mode=local",
            "--db-url",
            os.environ.get("DB_POSTGRES_URL", DEFAULT_DB_URL),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise DoctorError(
            f"doctor emitted invalid JSON (rc={proc.returncode}); "
            f"stdout[:200]={proc.stdout[:200]!r}; stderr={proc.stderr[:200]!r}"
        ) from e


def render_text(result: dict, use_color: bool) -> str:
    """Human-readable rendering of the wizard plan + final doctor pass.
    Color codes match doctor's so the eye can scan both outputs the same way.
    """
    fail_color, warn_color, reset = (
        ("\033[31m", "\033[33m", "\033[0m") if use_color
        else ("", "", "")
    )
    lines: list[str] = []
    lines.append("=== UNITARES advanced bare-metal setup ===")
    lines.append(
        "Tier-1 install: use the release-tagged Docker Compose quickstart in README.md."
    )

    initial = result["doctor_initial"]
    fails = sum(1 for r in initial["results"] if r["status"] == "fail")
    warns = sum(1 for r in initial["results"] if r["status"] == "warn")
    passes = sum(1 for r in initial["results"] if r["status"] == "pass")
    lines.append(f"\nInitial doctor: {passes} pass · {fails} fail · {warns} warn")

    by_phase: dict[int, list[PlanItem]] = {}
    for item in result["plan"]:
        by_phase.setdefault(item.phase, []).append(item)

    if 1 in by_phase:
        lines.append(f"\n--- Phase 1: remediation ({fail_color}commands you need to run{reset}) ---")
        for item in by_phase[1]:
            lines.append(f"\n# {item.finding}:")
            lines.append(item.command)
            if item.note:
                lines.append(f"# Note: {item.note}")

    if 2 in by_phase:
        lines.append(f"\n--- Phase 2: filesystem scaffolding ---")
        for item in by_phase[2]:
            tag = "applied" if item.applied else ("would create" if not Path(item.path).exists() else "ok (exists)")
            lines.append(f"  {item.kind} {item.path} (mode {item.mode}) — {tag}")

    if 3 in by_phase:
        lines.append(f"\n--- Phase 3: MCP client snippets ({warn_color}paste these manually{reset}) ---")
        for item in by_phase[3]:
            lines.append(f"\n# Client: {item.client}")
            lines.append(f"# Paste into: {item.config_path}")
            if item.note:
                lines.append(f"# Note: {item.note}")
            lines.append(item.snippet)

    if result["doctor_final"]:
        f_fails = sum(1 for r in result["doctor_final"]["results"] if r["status"] == "fail")
        f_passes = sum(1 for r in result["doctor_final"]["results"] if r["status"] == "pass")
        lines.append(f"\nFinal doctor: {f_passes} pass · {f_fails} fail")

    lines.append("\n--- Next steps ---")
    lines.append("1. Run every Phase 1 command, then re-run this assistant until no checks fail.")
    lines.append("2. Start the HTTP server with `python src/mcp_server.py --port 8767`.")
    lines.append("3. Verify with `./scripts/unitares health` and `./scripts/unitares onboard install-smoke`.")
    lines.append("4. Use docs/integration/MCP_CLIENTS.md as the canonical client configuration source.")
    lines.append("Optional, after the core is running: connect a model for advice and local reviews. See docs/manual/02-install.md#choose-a-model-optional; Ollama is one supported choice.")

    return "\n".join(lines)


def _plan_to_json_safe(plan: list[PlanItem]) -> list[dict]:
    """Convert dataclass items to dicts; only include non-empty fields so the
    JSON envelope stays readable.

    PlanItem fields default to "" (str) or False (bool); they are never None,
    0, or []. The filter `v not in ("", False)` is therefore safe — phase and
    kind are always included regardless because they're load-bearing for
    consumers regardless of value.
    """
    out: list[dict] = []
    for item in plan:
        d = asdict(item)
        out.append({
            k: v
            for k, v in d.items()
            if v not in ("", False) or k in ("phase", "kind", "applied")
        })
    return out


def main(argv: list[str] | None = None) -> int:
    bootstrap_check()

    parser = argparse.ArgumentParser(
        description="Advanced bare-metal UNITARES setup assistant.",
    )
    parser.add_argument("--apply", action="store_true",
                        help="Create ~/.unitares/ and the secrets env file if missing.")
    parser.add_argument("--json", dest="json_out", action="store_true",
                        help="Emit machine-readable JSON; suppresses interactive prompts.")
    parser.add_argument("--non-interactive", action="store_true",
                        help="Skip the apply confirmation prompt (for CI).")
    parser.add_argument("--proxy-url", default=None,
                        help="Generate snippets that forward to a remote HTTP governance server.")
    parser.add_argument("--no-color", action="store_true")
    args = parser.parse_args(argv)

    if args.apply and not args.json_out and not args.non_interactive:
        # Show the dry-run plan first, then confirm.
        dry = run_pipeline(apply=False, home=Path.home(), proxy_url=args.proxy_url)
        print(render_text(dry, use_color=not args.no_color and sys.stdout.isatty()))
        ans = input("\nApply the filesystem mutations above? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("Aborted.")
            return 1

    result = run_pipeline(
        apply=args.apply,
        home=Path.home(),
        proxy_url=args.proxy_url,
    )

    if args.json_out:
        payload = {
            "schema_version": result["schema_version"],
            "doctor_initial": result["doctor_initial"],
            "plan": _plan_to_json_safe(result["plan"]),
            "doctor_final": result["doctor_final"],
            "exit_code": result["exit_code"],
        }
        print(json.dumps(payload, indent=2))
    else:
        use_color = not args.no_color and sys.stdout.isatty()
        print(render_text(result, use_color=use_color))

    return result["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
