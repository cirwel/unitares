#!/usr/bin/env python3
"""Fast (<2s on non-tool-surface diffs) path-scoped local preflight checks.

Runs only the checks relevant to the changed paths between the push base and
HEAD, failing fast with copy-pasteable fix commands before CI has to tell you.
In `--stdin-pre-push` mode, fails closed if any pushed ref differs from the
checked-out `HEAD` or if the working tree has uncommitted/untracked changes.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import importlib.util
import inspect
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROGRESSIVE_FLOOR_BYTES = 37_200
PROGRESSIVE_CEILING_BYTES = 39_200

SURFACE_POLICY_ENV = (
    "UNITARES_TOOL_SCHEMA_FIELD_DESCRIPTIONS",
    "UNITARES_TOOL_SCHEMA_STRIP_FIELD_DESCRIPTIONS",
    "UNITARES_TOOL_SCHEMA_PROPERTY_TITLES",
    "UNITARES_TOOL_SCHEMA_NULL_DEFAULTS",
    "UNITARES_TOOL_SCHEMA_BRIEF_BUDGET",
    "UNITARES_TOOL_SCHEMA_VERBOSITY",
    "UNITARES_TOOL_ADVERTISEMENT",
    "CLAUDE_DESKTOP",
    "ANTHROPIC_CLAUDE",
)

CODE_EXTENSIONS = frozenset({
    ".py", ".sh", ".ex", ".exs", ".js", ".ts", ".mjs", ".cjs", ".sql", ".toml", ".yml", ".yaml",
})

VERSION_TRACKED_SURFACES = frozenset({
    "VERSION",
    "PUBLISHED_VERSION",
    "pyproject.toml",
    "server.json",
    "CITATION.cff",
    "docker-compose.yml",
})

CONTESTED_EXTRA_SURFACES = frozenset({
    "CITATION.cff",
    "pyproject.toml",
    "src/tool_modes.py",
    "src/cache/redis_client.py",
    "scripts/dev/brand/render_social_preview.py",
})

_ZERO_OID_RE = re.compile(r"^0+$")


@dataclass
class PushedTip:
    ref: str
    raw_oid: str
    commit_oid: str
    merged_tag: bool
    diff: "DiffResolution"


@dataclass
class DiffResolution:
    paths: list[str]
    md_added_or_renamed: bool = False
    md_deleted: bool = False
    base_ref: str | None = None
    pushed_tips: list[PushedTip] = field(default_factory=list)

    @property
    def md_topology_changed(self) -> bool:
        return self.md_added_or_renamed or self.md_deleted


def _normalize_rel_path(raw: str) -> str:
    p = raw.strip()
    while p.startswith("./"):
        p = p[2:]
    return p.strip("/")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module {name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _invoke_cli_main(fn, prog: str, argv: Sequence[str]) -> int:
    """Invoke a module `main` whether it takes `(argv)` or `()` via `sys.argv`."""
    saved_argv = list(sys.argv)
    try:
        sys.argv = [prog, *argv]
        sig = inspect.signature(fn)
        positional = [
            p for p in sig.parameters.values()
            if p.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
        ]
        try:
            rc = fn(list(argv)) if positional else fn()
        except SystemExit as exc:
            code = exc.code
            return 0 if code is None else (code if isinstance(code, int) else 1)
        return int(rc or 0)
    finally:
        sys.argv = saved_argv


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=check,
        capture_output=True,
    )


def _peel_commit(root: Path, oid: str) -> str | None:
    if not oid or _ZERO_OID_RE.match(oid):
        return None
    proc = _git(root, "rev-parse", "--verify", "--quiet", f"{oid}^{{commit}}", check=False)
    if proc.returncode != 0:
        return None
    peeled = proc.stdout.decode("utf-8", errors="replace").strip()
    return peeled or None


def _commit_exists(root: Path, oid: str) -> bool:
    return _peel_commit(root, oid) is not None


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def _resolve_base_ref(root: Path, requested_base: str | None) -> str:
    if requested_base is not None:
        if not _commit_exists(root, requested_base):
            raise ValueError(f"base ref {requested_base!r} does not resolve to a valid commit")
        return requested_base
    for ref in ("origin/master", "master", "origin/main", "main"):
        if _commit_exists(root, ref):
            return ref
    raise ValueError("could not resolve default base ref (tried origin/master, master, origin/main, main)")


def _merge_base(root: Path, base_ref: str, tip: str) -> str:
    proc = _git(root, "merge-base", base_ref, tip, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(
            f"git merge-base {base_ref} {tip} failed (exit {proc.returncode})"
            + (f": {detail}" if detail else "")
        )
    mb = proc.stdout.decode("utf-8", errors="replace").strip()
    if not mb:
        raise ValueError(f"git merge-base {base_ref} {tip} returned empty result")
    return mb


def _parse_name_status_z(raw: bytes) -> DiffResolution:
    tokens = raw.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    paths: set[str] = set()
    md_added_or_renamed = False
    md_deleted = False
    i = 0
    while i < len(tokens):
        status = tokens[i].decode("utf-8", errors="replace")
        i += 1
        if not status:
            continue
        code = status[0]
        if code in ("R", "C") and i + 1 < len(tokens):
            old_p = tokens[i].decode("utf-8", errors="surrogateescape")
            new_p = tokens[i + 1].decode("utf-8", errors="surrogateescape")
            i += 2
            if old_p:
                paths.add(old_p)
            if new_p:
                paths.add(new_p)
            if code == "R" and (old_p.endswith(".md") or new_p.endswith(".md")):
                md_added_or_renamed = True
        elif i < len(tokens):
            p = tokens[i].decode("utf-8", errors="surrogateescape")
            i += 1
            if p:
                paths.add(p)
                if p.endswith(".md"):
                    if code == "A":
                        md_added_or_renamed = True
                    elif code == "D":
                        md_deleted = True
    return DiffResolution(
        paths=sorted(paths),
        md_added_or_renamed=md_added_or_renamed,
        md_deleted=md_deleted,
    )


def _diff_range(root: Path, left: str, right: str) -> DiffResolution:
    proc = _git(root, "diff", "--name-status", "-z", left, right, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(
            f"git diff {left} {right} failed (exit {proc.returncode})"
            + (f": {detail}" if detail else "")
        )
    return _parse_name_status_z(proc.stdout)


def resolve_changed_paths(
    root: Path,
    *,
    base: str | None = None,
    stdin_lines: Iterable[str] | None = None,
    explicit_paths: Sequence[str] | None = None,
) -> DiffResolution:
    if explicit_paths is not None:
        cleaned = sorted(
            {norm for p in explicit_paths if p and (norm := _normalize_rel_path(p))}
        )
        md_deleted = any(p.endswith(".md") and not (root / p).exists() for p in cleaned)
        return DiffResolution(paths=cleaned, md_deleted=md_deleted)

    base_ref = _resolve_base_ref(root, base)

    if stdin_lines is not None:
        all_paths: set[str] = set()
        md_add_ren = False
        md_del = False
        pushed_tips: list[PushedTip] = []
        has_origin_master = _commit_exists(root, "origin/master")
        for raw_line in stdin_lines:
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 4:
                raise ValueError(f"malformed pre-push ref line: {line!r}")
            lref, lsha, _rref, rsha = parts[:4]
            if _ZERO_OID_RE.match(lsha):
                # Remote branch/tag deletion — nothing pushed to lint.
                continue
            peeled_lsha = _peel_commit(root, lsha)
            if peeled_lsha is None:
                raise ValueError(
                    f"pushed ref {lref} ({lsha}) does not resolve to a valid commit"
                )
            merged_tag = (
                lref.startswith("refs/tags/")
                and has_origin_master
                and _is_ancestor(root, peeled_lsha, "origin/master")
            )
            if merged_tag:
                sub = DiffResolution(paths=[])
            else:
                peeled_rsha = None if _ZERO_OID_RE.match(rsha) else _peel_commit(root, rsha)
                left = peeled_rsha if peeled_rsha is not None else _merge_base(root, base_ref, peeled_lsha)
                sub = _diff_range(root, left, peeled_lsha)
                all_paths.update(sub.paths)
                md_add_ren |= sub.md_added_or_renamed
                md_del |= sub.md_deleted
            pushed_tips.append(
                PushedTip(
                    ref=lref,
                    raw_oid=lsha,
                    commit_oid=peeled_lsha,
                    merged_tag=merged_tag,
                    diff=sub,
                )
            )
        return DiffResolution(
            paths=sorted(all_paths),
            md_added_or_renamed=md_add_ren,
            md_deleted=md_del,
            base_ref=base_ref,
            pushed_tips=pushed_tips,
        )

    mb = _merge_base(root, base_ref, "HEAD")
    res = _diff_range(root, mb, "HEAD")
    res.base_ref = base_ref
    return res


def is_doc_or_metadata_path(rel: str) -> bool:
    rel = _normalize_rel_path(rel)
    if not rel:
        return False
    p = PurePosixPath(rel)
    suffix = p.suffix.lower()
    if suffix == ".md":
        return True
    if rel in {"CITATION.cff", "LICENSE"}:
        return True
    if rel.startswith("skills/.attestations/") and suffix == ".json":
        return True
    if suffix in CODE_EXTENSIONS:
        return False
    if rel.startswith(("docs/", "papers/")):
        return True
    return False


def is_docs_only_diff(paths: Sequence[str]) -> bool:
    return bool(paths) and all(is_doc_or_metadata_path(p) for p in paths)


def is_tool_surface_path(rel: str) -> bool:
    rel = _normalize_rel_path(rel)
    if fnmatch.fnmatchcase(rel, "src/tool_*.py"):
        return True
    if rel in {
        "src/tool_descriptions.json",
        "src/schema_brief.py",
        "src/interface_contract.py",
        "src/alias_schema.py",
        "docs/interface-contract.v1.json",
        "docs/dev/TOOL_REFERENCE.md",
        "docs/dev/TOOL_EDGE_INDEX.md",
    }:
        return True
    return rel.startswith("src/mcp_handlers/")


def touches_flag_catalog(rel: str) -> bool:
    rel = _normalize_rel_path(rel)
    name = PurePosixPath(rel).name.lower()
    return (
        rel.startswith(("src/", "config/", "scripts/", "governance_core/", "agents/"))
        or rel.lower().startswith("docker")
        or name.startswith("docker")
        # The files a flag's section is read from, and the catalog itself.
        or rel.startswith("docs/manual/")
        or rel in {
            ".env.example",
            "docs/DEPLOYMENT_SECURITY.md",
            "docs/FLAGS.md",
            "docs/operations/dormant-capability-registry.md",
        }
    )


def touches_ports_catalog(rel: str) -> bool:
    rel = _normalize_rel_path(rel)
    name = PurePosixPath(rel).name.lower()
    return (
        rel.startswith(("src/", "config/", "scripts/ops/"))
        or rel.lower().startswith("docker")
        or name.startswith("docker")
        or rel in {"docs/PORTS.md", "docs/operations/DEFINITIVE_PORTS.md", "scripts/dev/ports_catalog.py"}
    )


def next_contract_version(version: str) -> str:
    parts = version.strip().split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    return "X.Y.Z"


def diff_interface_contract(live: dict, committed: dict) -> tuple[list[str], list[str]]:
    """Return `(changed_tool_descriptions, changed_contract_fields)`."""
    live_caps = {c["name"]: c for c in live.get("capabilities", []) if isinstance(c, dict) and "name" in c}
    comm_caps = {c["name"]: c for c in committed.get("capabilities", []) if isinstance(c, dict) and "name" in c}

    changed_tools: list[str] = []
    for name in sorted(set(live_caps) | set(comm_caps)):
        if name not in comm_caps:
            changed_tools.append(f"{name} (added)")
        elif name not in live_caps:
            changed_tools.append(f"{name} (removed)")
        elif live_caps[name] != comm_caps[name]:
            old_sha = str(comm_caps[name].get("input_schema_sha256", ""))[:12]
            new_sha = str(live_caps[name].get("input_schema_sha256", ""))[:12]
            if old_sha != new_sha:
                changed_tools.append(f"{name} (input_schema_sha256: {old_sha} -> {new_sha})")
            else:
                changed_tools.append(f"{name} (capability metadata changed)")

    changed_fields: list[str] = []
    for field_name in sorted((set(live) | set(committed)) - {"capabilities"}):
        if field_name == "surface_sha256" and changed_tools:
            continue
        if live.get(field_name) != committed.get(field_name):
            changed_fields.append(field_name)

    return changed_tools, changed_fields


def _run_cmd(cmd: list[str], cwd: Path, label: str, fix_hint: str, env: dict[str, str] | None = None) -> list[str]:
    proc = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)
    if proc.returncode == 0:
        return []
    detail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    msg = f"[{label}] failed (exit {proc.returncode})"
    if detail:
        msg += f":\n{detail}"
    if fix_hint:
        msg += f"\n  Fix: {fix_hint}"
    return [msg]


def run_doc_checks(root: Path, diff: DiffResolution) -> list[str]:
    errors: list[str] = []
    changed_set = set(diff.paths)
    has_doc_or_version = any(
        is_doc_or_metadata_path(p) or p in {"PUBLISHED_VERSION", "VERSION", "src/interface_contract.py"}
        for p in diff.paths
    )
    has_version_surface = any(
        is_doc_or_metadata_path(p) or p in VERSION_TRACKED_SURFACES
        for p in diff.paths
    )

    if has_doc_or_version:
        drift_script = root / "scripts" / "diagnostics" / "check_doc_drift.py"
        if drift_script.is_file():
            dd = _load_module("_preflight_doc_drift", drift_script)
            dd.REPO_ROOT = root
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = dd.main()
            if rc != 0:
                detail = buf.getvalue().strip()
                errors.append(
                    f"[doc-drift] failed:\n{detail}\n"
                    "  Fix: Update stale phrasing or freshness stamps reported by python3 scripts/diagnostics/check_doc_drift.py"
                )

    if {"AGENTS.md", "CLAUDE.md"} & changed_set:
        shared_script = root / "scripts" / "dev" / "check-shared-contract.sh"
        if shared_script.is_file():
            errors.extend(_run_cmd(
                ["bash", str(shared_script)],
                cwd=root,
                label="shared-contract",
                fix_hint="Sync the <!-- BEGIN SHARED CONTRACT --> block in AGENTS.md and CLAUDE.md (./scripts/dev/check-shared-contract.sh)",
            ))

    if has_version_surface:
        ops_vm_script = root / "scripts" / "ops" / "version_manager.py"
        vm_script = root / "scripts" / "dev" / "version_manager.py"
        if ops_vm_script.is_file():
            vm = _load_module("_preflight_version_manager", ops_vm_script)
            vm.PROJECT_ROOT = root
            vm.VERSION_FILE = root / "VERSION"
            vm.PUBLISHED_VERSION_FILE = root / "PUBLISHED_VERSION"
            vm_issues = []
            for expected, references in vm.version_reference_groups():
                for doc_file, patterns in references:
                    vm_issues.extend(vm.check_file_versions(root / doc_file, patterns, expected))
            if vm_issues:
                lines = [f"  {iss['file']}:{iss['line']} (found {iss['found']}, expected {iss['expected']})" for iss in vm_issues]
                errors.append(
                    "[version-manager] version reference mismatch:\n"
                    + "\n".join(lines)
                    + "\n  Fix: Run python3 scripts/ops/version_manager.py --update"
                )
        elif vm_script.is_file():
            errors.extend(_run_cmd(
                [sys.executable, str(vm_script), "--check"],
                cwd=root,
                label="version-manager",
                fix_hint="Run python3 scripts/ops/version_manager.py --update",
            ))

    # Pure AST doc/contract version checks (<0.2s, no runtime imports).
    dcv_path = root / "tests" / "test_doc_contract_versions.py"
    if has_doc_or_version and dcv_path.is_file():
        dcv = _load_module("_preflight_doc_contract_versions", dcv_path)
        try:
            published = dcv.published_version(root)
            current_contract = dcv.contract_version(root)
            tagged = dcv.tagged_releases(root)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"[doc-contract-versions] could not read version sources: {exc}")
        else:
            version_failures: list[str] = []
            historical = getattr(dcv, "_HISTORICAL_PREFIXES", ("docs/proposals/", "docs/releases/", "papers/"))
            for rel in diff.paths:
                if not rel.endswith(".md") or rel.startswith(historical) or rel.startswith("docs/changelog.d/"):
                    continue
                if Path(rel).name in {"CHANGELOG.md"}:
                    continue
                fpath = root / rel
                if not fpath.is_file():
                    continue
                text = fpath.read_text(encoding="utf-8", errors="replace")
                if hasattr(dcv, "latest_release_failures"):
                    version_failures.extend(dcv.latest_release_failures(rel, text, published))
                if hasattr(dcv, "candidate_heading_failures"):
                    version_failures.extend(dcv.candidate_heading_failures(rel, text, published, tagged))
            contract_doc = root / getattr(dcv, "_CONTRACT_DOC", "docs/INTERFACE_CONTRACT.md")
            if contract_doc.is_file() and hasattr(dcv, "contract_version_failures"):
                version_failures.extend(
                    dcv.contract_version_failures(
                        "docs/INTERFACE_CONTRACT.md",
                        contract_doc.read_text(encoding="utf-8", errors="replace"),
                        current_contract,
                    )
                )
            history_doc = root / getattr(dcv, "_CONTRACT_HISTORY", "docs/INTERFACE_CHANGELOG.md")
            if history_doc.is_file() and hasattr(dcv, "contract_history_failures"):
                version_failures.extend(
                    dcv.contract_history_failures(
                        "docs/INTERFACE_CHANGELOG.md",
                        history_doc.read_text(encoding="utf-8", errors="replace"),
                        current_contract,
                    )
                )
            if version_failures:
                errors.append(
                    "[doc-contract-versions] stale release or interface-contract version in docs:\n  "
                    + "\n  ".join(version_failures)
                    + "\n  Fix: align version claims with PUBLISHED_VERSION and src/interface_contract.py INTERFACE_CONTRACT_VERSION"
                )

    # Scoped check_doc_health on changed .md files + extra contested surfaces.
    dh_path = root / "scripts" / "diagnostics" / "check_doc_health.py"
    if dh_path.is_file():
        dh = _load_module("_preflight_doc_health", dh_path)
        dh.REPO_ROOT = root
        existing_md: list[Path] = []
        archive_rel_md: list[Path] = []
        proposal_archive = root / "docs" / "proposals" / "archive"
        for rel in diff.paths:
            if not rel.endswith(".md"):
                continue
            fpath = root / rel
            if not fpath.is_file():
                continue
            rel_path = Path(rel)
            if rel_path.name in dh.SKIP_FILES or any(rel_path.is_relative_to(d) for d in dh.SKIP_DIRS_EXACT):
                continue
            in_skipped_dir = any(
                dh._skip_scan_dir(root / Path(*rel_path.parts[:idx]))
                for idx in range(1, len(rel_path.parts))
            )
            if in_skipped_dir:
                if (
                    rel_path.parts
                    and rel_path.parts[0] == "docs"
                    and not fpath.is_relative_to(proposal_archive)
                    and "archive" in rel_path.parts
                    and not any(d in rel_path.parts for d in dh._REL_LINK_SKIP_DIRS)
                ):
                    archive_rel_md.append(fpath)
                continue
            existing_md.append(fpath)

        dh_warnings: list[str] = []
        if existing_md:
            dh_warnings.extend(dh.check_dead_refs(existing_md))
        if existing_md or archive_rel_md:
            dh_warnings.extend(dh.check_relative_links(existing_md + archive_rel_md))
        if existing_md:
            dh_warnings.extend(dh.check_github_master_links(existing_md))
            call_pat = re.compile(r"`\w+\(\)`")
            has_tool_call_syntax = any(
                call_pat.search(fp.read_text(errors="replace")) for fp in existing_md
            )
            if has_tool_call_syntax:
                dh_warnings.extend(dh.check_ghost_tools(existing_md, dh._load_tool_names()))
            dh_warnings.extend(dh.check_hardcoded_ips(existing_md))
            dh_warnings.extend(dh.check_hardcoded_counts(existing_md))
            dh_warnings.extend(dh.check_pitch_vocabulary(existing_md))
        extra_contested = set(getattr(dh, "_CONTESTED_EXTRA_SURFACES", ()))
        if existing_md or (extra_contested & changed_set):
            dh_warnings.extend(dh.check_contested_claims(existing_md))
        if diff.md_topology_changed:
            orphan_targets = dh.collect_md_files() if diff.md_deleted else existing_md
            if orphan_targets:
                dh_warnings.extend(dh.check_index_orphans(orphan_targets))

        if dh_warnings:
            errors.append(
                "[doc-health] documentation health issues in touched files:\n"
                + "\n".join(dh_warnings)
                + "\n  Fix: resolve broken links/refs, retired claims, or unindexed docs (python3 scripts/diagnostics/check_doc_health.py --strict)"
            )

    return errors


def check_tool_surface_in_process(root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    saved_env = dict(os.environ)
    for k in SURFACE_POLICY_ENV:
        os.environ.pop(k, None)
    try:
        from scripts.dev import tool_edge_index
        tool_edge_index.pin_timeout_environment()

        from scripts.diagnostics import tool_surface_cost as cost
        from src.interface_contract import INTERFACE_CONTRACT_VERSION, build_interface_contract

        measured = cost.measure_profile("progressive", "catalog")
        if not measured.available or measured.total_bytes is None:
            errors.append(
                f"[tool-surface] progressive catalog measurement unavailable ({measured.reason or 'missing runtime deps'})."
            )
        else:
            total = measured.total_bytes
            headroom = PROGRESSIVE_CEILING_BYTES - total
            print(f"progressive surface: {total:,} / {PROGRESSIVE_CEILING_BYTES:,} B ({headroom:,} B headroom)")
            if total > PROGRESSIVE_CEILING_BYTES:
                errors.append(
                    f"[tool-surface] progressive tools/list is {total:,} B, exceeding the "
                    f"{PROGRESSIVE_CEILING_BYTES:,} B ratchet by {total - PROGRESSIVE_CEILING_BYTES:,} B.\n"
                    "  Fix: shorten parameter briefs/descriptions or raise PROGRESSIVE_SURFACE_CEILING_BYTES in tests/test_tool_surface_cost.py with justification."
                )
            elif total < PROGRESSIVE_FLOOR_BYTES:
                errors.append(
                    f"[tool-surface] progressive tools/list is {total:,} B, below the "
                    f"{PROGRESSIVE_FLOOR_BYTES:,} B lower bound (>2,000 B slack).\n"
                    "  Fix: lower PROGRESSIVE_SURFACE_CEILING_BYTES in tests/test_tool_surface_cost.py (and preflight.py) to lock in the cut."
                )

        contract_file = root / "docs" / "interface-contract.v1.json"
        live_contract = build_interface_contract()
        if not contract_file.is_file():
            errors.append(
                f"[interface-contract] missing {contract_file.relative_to(root)}.\n"
                "  Fix: python3 -m src.interface_contract > docs/interface-contract.v1.json"
            )
        else:
            committed_contract = json.loads(contract_file.read_text(encoding="utf-8"))
            if live_contract != committed_contract:
                changed_tools, changed_fields = diff_interface_contract(live_contract, committed_contract)
                next_ver = next_contract_version(str(committed_contract.get("version") or INTERFACE_CONTRACT_VERSION))
                details: list[str] = []
                if changed_tools:
                    details.append("Changed tools: " + ", ".join(changed_tools))
                if changed_fields:
                    details.append("Changed contract fields: " + ", ".join(changed_fields))
                recovery = (
                    f'python3 scripts/dev/prepare_interface_release.py --version {next_ver} '
                    f'--summary "..." --slug <topic-slug>'
                )
                errors.append(
                    "[interface-contract] live tool contract differs from docs/interface-contract.v1.json:\n  "
                    + "\n  ".join(details or ["surface_sha256 mismatch"])
                    + f"\n  Fix: {recovery}"
                )

        from scripts.diagnostics import generate_tool_docs
        if _invoke_cli_main(generate_tool_docs.main, "generate_tool_docs.py", ["--check"]) != 0:
            errors.append(
                "[tool-docs] docs/dev/TOOL_REFERENCE.md is out of date.\n"
                "  Fix: python3 scripts/diagnostics/generate_tool_docs.py"
            )
        if _invoke_cli_main(tool_edge_index.main, "tool_edge_index.py", ["--check"]) != 0:
            errors.append(
                "[tool-edge-index] docs/dev/TOOL_EDGE_INDEX.md is out of date.\n"
                "  Fix: python3 scripts/dev/tool_edge_index.py"
            )
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
    return errors


def run_catalog_checks(root: Path, paths: Sequence[str]) -> list[str]:
    errors: list[str] = []
    if any(touches_flag_catalog(p) for p in paths):
        flag_script = root / "scripts" / "dev" / "flag_catalog.py"
        if flag_script.is_file():
            errors.extend(_run_cmd(
                [sys.executable, str(flag_script), "--check"],
                cwd=root,
                label="flag-catalog",
                fix_hint="python3 scripts/dev/flag_catalog.py",
            ))
    if any(touches_ports_catalog(p) for p in paths):
        ports_script = root / "scripts" / "dev" / "ports_catalog.py"
        if ports_script.is_file():
            errors.extend(_run_cmd(
                [sys.executable, str(ports_script), "--check"],
                cwd=root,
                label="ports-catalog",
                fix_hint="python3 scripts/dev/ports_catalog.py",
            ))
    return errors


def _add_cited_local_sources(cf, cited_local: set[str], sources: Sequence[str]) -> None:
    for src in sources:
        raw_path, _ = cf.split_anchor(src)
        if raw_path.startswith(cf.THIS_REPO_PREFIX):
            norm = _normalize_rel_path(raw_path[len(cf.THIS_REPO_PREFIX):])
            if norm:
                cited_local.add(norm)


def _collect_cited_local_sources(cf, root: Path, merge_ref: str | None) -> set[str]:
    """Collect repo-local skill citations from both HEAD and ``merge_ref``."""
    cited_local: set[str] = set()
    skills_dir = root / "skills"
    if skills_dir.is_dir():
        for skill_dir in sorted(skills_dir.iterdir()):
            skill_file = skill_dir / "SKILL.md"
            if not skill_file.is_file():
                continue
            meta = cf.parse_frontmatter(skill_file.read_text(encoding="utf-8", errors="replace"))
            if not meta:
                continue
            _add_cited_local_sources(cf, cited_local, cf.load_source_files(skill_dir, meta["source_files"]))

    if merge_ref:
        tree_proc = _git(root, "ls-tree", "-r", "--name-only", merge_ref, "--", "skills", check=False)
        if tree_proc.returncode == 0:
            skill_files = {
                line.strip()
                for line in tree_proc.stdout.decode("utf-8", errors="replace").splitlines()
                if line.strip()
            }
            skill_names = sorted({
                PurePosixPath(p).parts[1]
                for p in skill_files
                if len(PurePosixPath(p).parts) == 3 and PurePosixPath(p).parts[2] == "SKILL.md"
            })
            for name in skill_names:
                md_proc = _git(root, "show", f"{merge_ref}:skills/{name}/SKILL.md", check=False)
                if md_proc.returncode != 0:
                    continue
                meta = cf.parse_frontmatter(md_proc.stdout.decode("utf-8", errors="replace"))
                if not meta:
                    continue
                sources = meta["source_files"]
                sidecar_path = f"skills/{name}/.freshness.yaml"
                if sidecar_path in skill_files:
                    sc_proc = _git(root, "show", f"{merge_ref}:{sidecar_path}", check=False)
                    if sc_proc.returncode == 0:
                        sc_data = cf.yaml.safe_load(sc_proc.stdout.decode("utf-8", errors="replace"))
                        if isinstance(sc_data, dict) and sc_data.get("source_files"):
                            sources = [str(f) for f in sc_data["source_files"]]
                _add_cited_local_sources(cf, cited_local, sources)

    return cited_local


def run_skill_freshness_check(root: Path, diff: DiffResolution) -> list[str]:
    """Validate skill freshness (and merged freshness against base) when cited sources or skills change."""
    skills_dir = root / "skills"
    checker = root / "scripts" / "client" / "_check_freshness.py"
    if not checker.is_file():
        return []

    merge_ref = diff.base_ref
    if merge_ref:
        try:
            default_base = _resolve_base_ref(root, None)
            if merge_ref == _merge_base(root, default_base, "HEAD"):
                merge_ref = default_base
        except ValueError:
            pass
    if not skills_dir.is_dir() and not merge_ref:
        return []

    cf = _load_module("_preflight_check_freshness", checker)
    cited_local = _collect_cited_local_sources(cf, root, merge_ref)
    if not any(p.startswith("skills/") or p in cited_local for p in diff.paths):
        return []

    projects_root = os.environ.get("UNITARES_PROJECTS_ROOT") or str(root.parent)
    cmd = [sys.executable, str(checker), str(root), projects_root]
    if merge_ref:
        cmd.extend(["--merged-with", merge_ref])

    return _run_cmd(
        cmd,
        cwd=root,
        label="skill-freshness",
        fix_hint=(
            'Merge origin/master if needed, re-check cited skill claims, and run '
            'SKILL_ATTESTATION_VERIFIER="<agent> (re-checked <claims>)" '
            "scripts/client/check-skill-freshness.sh --stamp <skill>"
        ),
    )


def run_preflight(root: Path, diff: DiffResolution) -> int:
    if not diff.paths:
        print("⚡ Preflight: no changed paths to check")
        return 0

    errors: list[str] = []
    if any(
        is_doc_or_metadata_path(p) or p in VERSION_TRACKED_SURFACES or p in CONTESTED_EXTRA_SURFACES
        for p in diff.paths
    ):
        errors.extend(run_doc_checks(root, diff))

    if any(is_tool_surface_path(p) for p in diff.paths):
        errors.extend(check_tool_surface_in_process(root))

    errors.extend(run_catalog_checks(root, diff.paths))
    errors.extend(run_skill_freshness_check(root, diff))

    if errors:
        print("❌ Preflight failed:", file=sys.stderr)
        for err in errors:
            print(f"\n{err}", file=sys.stderr)
        return 1

    print(f"✅ Preflight passed ({len(diff.paths)} changed path(s))")
    return 0


def _format_dirty_preview(porcelain_text: str, max_lines: int = 5) -> str:
    lines = [ln.strip() for ln in porcelain_text.splitlines() if ln.strip()]
    if not lines:
        return "git status failed"
    preview = "; ".join(lines[:max_lines])
    if len(lines) > max_lines:
        preview += f"; ... (+{len(lines) - max_lines} more)"
    return preview


def run_pre_push_preflight(root: Path, diff: DiffResolution) -> int:
    """Fail closed unless pushed refs match HEAD (or merged tags) on a clean working tree."""
    if not diff.pushed_tips:
        print("⚡ Preflight: no changed paths to check")
        return 0

    head_proc = _git(root, "rev-parse", "HEAD", check=False)
    head_oid = (
        head_proc.stdout.decode("utf-8", errors="replace").strip()
        if head_proc.returncode == 0
        else ""
    )

    for tip in diff.pushed_tips:
        if tip.ref.startswith("refs/tags/"):
            if (head_oid and tip.commit_oid == head_oid) or tip.merged_tag:
                continue
            print(
                f"Pre-push refused: pushed ref {tip.ref} ({tip.raw_oid} -> {tip.commit_oid}) "
                f"differs from checked-out HEAD ({head_oid or 'detached/unborn'}) and is not an "
                "ancestor of origin/master. Check out the commit being pushed (or use git push "
                "--no-verify if intentional) so preflight and smoke tests validate the exact "
                "pushed tree.",
                file=sys.stderr,
            )
            return 1
        if not head_oid or tip.commit_oid != head_oid:
            print(
                f"Pre-push refused: pushed ref {tip.ref} ({tip.raw_oid}) differs from checked-out HEAD "
                f"({head_oid or 'detached/unborn'}). Check out the commit being pushed "
                "(or use git push --no-verify if intentional) so preflight and smoke tests "
                "validate the exact pushed tree.",
                file=sys.stderr,
            )
            return 1

    if all(tip.merged_tag for tip in diff.pushed_tips):
        print("⚡ Preflight: no changed paths to check")
        return 0

    dirty_proc = _git(root, "status", "--porcelain", "--untracked-files=normal", check=False)
    dirty_text = dirty_proc.stdout.decode("utf-8", errors="replace") if dirty_proc.returncode == 0 else ""
    if dirty_proc.returncode != 0 or dirty_text.strip():
        preview = _format_dirty_preview(dirty_text)
        print(
            f"Pre-push refused: working tree has uncommitted or untracked changes ({preview}). "
            "Commit or stash them before pushing so preflight and smoke tests validate the "
            "exact pushed commit.",
            file=sys.stderr,
        )
        return 1

    return run_preflight(root, diff)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default=None, help="Base git ref (default: origin/master)")
    parser.add_argument("--stdin-pre-push", action="store_true", help="Read git pre-push ref lines from stdin")
    parser.add_argument("--paths", nargs="*", default=None, help="Explicit repo-relative paths to check")
    parser.add_argument("--docs-only-query", action="store_true",
                        help="Exit 0 iff changed paths are non-empty and exclusively non-code docs/metadata")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help="Repository root (default: auto-detected)")
    args = parser.parse_args(argv)

    root = args.repo.resolve()
    stdin_lines = sys.stdin.read().splitlines() if args.stdin_pre_push else None
    try:
        diff = resolve_changed_paths(
            root,
            base=args.base,
            stdin_lines=stdin_lines,
            explicit_paths=args.paths,
        )
    except ValueError as exc:
        print(f"Pre-push/preflight refused: {exc}", file=sys.stderr)
        return 1

    if args.docs_only_query:
        return 0 if is_docs_only_diff(diff.paths) else 1

    if args.stdin_pre_push:
        return run_pre_push_preflight(root, diff)

    return run_preflight(root, diff)


if __name__ == "__main__":
    raise SystemExit(main())
