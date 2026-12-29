#!/usr/bin/env bash
# check_governance_sensitivity.sh — advisory detector for governance-weakening
# diffs (unitares #1671, threat-model "the governor is authored by the
# governed" subsection).
#
# Modes:
#   --check          verify every manifest path still exists and every listed
#                    symbol is operatively defined (not merely re-imported) in
#                    that file, so a modular extraction cannot silently leave a
#                    hollow re-export behind in the manifest
#   --diff <base>    list manifest entries touched by the diff base...HEAD.
#                    Whole-file entries (symbol_regex `-`) match on any
#                    change to the file; symbol entries match only when an
#                    added/removed line hits the regex. Prints one line per
#                    hit: path<TAB>why. Exit 0 always — this is an advisory,
#                    not a gate: a gate that fights the maintainer gets
#                    routed around, which reproduces the problem one layer up.
set -euo pipefail

ROOT="${GOVERNANCE_SENSITIVITY_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
MANIFEST="${GOVERNANCE_SENSITIVITY_MANIFEST:-$ROOT/scripts/dev/governance_sensitivity_manifest.tsv}"

manifest_rows() {
    grep -v '^#' "$MANIFEST" | grep -v '^[[:space:]]*$'
}

case "${1:-}" in
--check)
    python3 - "$ROOT" "$MANIFEST" <<'PY'
import ast
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
manifest = Path(sys.argv[2])
ident_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_imported_alias_expr(expr: ast.AST | None, imported: set[str]) -> bool:
    """True when expr is a bare re-export of an imported binding (Y, mod.X, getattr(mod, ...))."""
    if expr is None:
        return True
    if isinstance(expr, ast.Name):
        return expr.id in imported
    if isinstance(expr, ast.Attribute):
        cur: ast.AST = expr
        while isinstance(cur, ast.Attribute):
            cur = cur.value
        return isinstance(cur, ast.Name) and cur.id in imported
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "getattr"
        and expr.args
        and _is_imported_alias_expr(expr.args[0], imported)
    ):
        return True
    return False


def _collect_bound_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_bound_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_bound_names(target.value, out)


def _collect_self_attrs(target: ast.AST, receiver: str, out: set[str]) -> None:
    if (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == receiver
    ):
        out.add(target.attr)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_self_attrs(elt, receiver, out)
    elif isinstance(target, ast.Starred):
        _collect_self_attrs(target.value, receiver, out)


def _bind_target_value(
    target: ast.AST,
    value: ast.AST | None,
    rhs_imported: frozenset[str],
    local_imported: set[str],
    defined: set[str],
) -> None:
    """Update (defined, local_imported) for one target/value pair against pre-assignment rhs_imported."""
    if isinstance(target, (ast.Tuple, ast.List)):
        has_star = any(isinstance(e, ast.Starred) for e in target.elts)
        if (
            not has_star
            and isinstance(value, (ast.Tuple, ast.List))
            and not any(isinstance(e, ast.Starred) for e in value.elts)
            and len(target.elts) == len(value.elts)
        ):
            for t_elt, v_elt in zip(target.elts, value.elts):
                _bind_target_value(t_elt, v_elt, rhs_imported, local_imported, defined)
            return
        rhs_tainted = _is_imported_alias_expr(value, rhs_imported) or (
            isinstance(value, (ast.Tuple, ast.List, ast.Set))
            and any(
                _is_imported_alias_expr(e.value if isinstance(e, ast.Starred) else e, rhs_imported)
                for e in value.elts
            )
        )
        names: set[str] = set()
        _collect_bound_names(target, names)
        for n in names:
            if rhs_tainted:
                defined.discard(n)
                local_imported.add(n)
            else:
                defined.add(n)
                local_imported.discard(n)
        return

    names = set()
    _collect_bound_names(target, names)
    if _is_imported_alias_expr(value, rhs_imported):
        for n in names:
            defined.discard(n)
            local_imported.add(n)
    else:
        for n in names:
            defined.add(n)
            local_imported.discard(n)


def _bind_self_attr_value(
    target: ast.AST,
    value: ast.AST | None,
    receiver: str,
    rhs_imported: frozenset[str],
    tainted_attrs: set[str],
    defined: set[str],
) -> None:
    if isinstance(target, (ast.Tuple, ast.List)):
        has_star = any(isinstance(e, ast.Starred) for e in target.elts)
        if (
            not has_star
            and isinstance(value, (ast.Tuple, ast.List))
            and not any(isinstance(e, ast.Starred) for e in value.elts)
            and len(target.elts) == len(value.elts)
        ):
            for t_elt, v_elt in zip(target.elts, value.elts):
                _bind_self_attr_value(t_elt, v_elt, receiver, rhs_imported, tainted_attrs, defined)
            return
        rhs_tainted = _is_imported_alias_expr(value, rhs_imported) or (
            isinstance(value, (ast.Tuple, ast.List, ast.Set))
            and any(
                _is_imported_alias_expr(e.value if isinstance(e, ast.Starred) else e, rhs_imported)
                for e in value.elts
            )
        )
        attrs: set[str] = set()
        _collect_self_attrs(target, receiver, attrs)
        for a in attrs:
            if rhs_tainted:
                defined.discard(a)
                tainted_attrs.add(a)
            else:
                defined.add(a)
                tainted_attrs.discard(a)
        return

    attrs = set()
    _collect_self_attrs(target, receiver, attrs)
    if _is_imported_alias_expr(value, rhs_imported):
        for a in attrs:
            defined.discard(a)
            tainted_attrs.add(a)
    else:
        for a in attrs:
            defined.add(a)
            tainted_attrs.discard(a)


def _merge_branches(
    base_imported: set[str],
    base_defined: set[str],
    branches: list[list[ast.stmt]],
    *,
    in_class: bool,
    receiver: str | None = None,
    base_tainted_attrs: set[str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Lattice join across possible runtime paths: any path leaving X imported/aliased taints X."""
    if not branches:
        return set(base_imported), set(base_defined), set(base_tainted_attrs or ())
    merged_imported: set[str] = set()
    merged_defined: set[str] = set()
    merged_tainted_attrs: set[str] = set()
    for stmts in branches:
        b_imp = set(base_imported)
        b_def = set(base_defined)
        b_taint = set(base_tainted_attrs or ())
        if receiver is not None:
            _scan_method_stmts(stmts, receiver, b_imp, b_taint, b_def)
        else:
            _scan_scope_stmts(stmts, b_imp, b_def, in_class=in_class)
        merged_imported.update(b_imp)
        merged_defined.update(b_def)
        merged_tainted_attrs.update(b_taint)

    if receiver is not None:
        merged_defined.difference_update(merged_tainted_attrs)
    else:
        merged_defined.difference_update(merged_imported)
    return merged_imported, merged_defined, merged_tainted_attrs


def _scan_method_stmts(
    stmts: list[ast.stmt],
    receiver: str,
    local_imported: set[str],
    tainted_attrs: set[str],
    defined: set[str],
) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local_imported.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name != "*":
                    local_imported.add(alias.asname or alias.name)
        elif isinstance(stmt, ast.Assign):
            rhs_imp = frozenset(local_imported)
            for t in stmt.targets:
                _bind_self_attr_value(t, stmt.value, receiver, rhs_imp, tainted_attrs, defined)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                rhs_imp = frozenset(local_imported)
                _bind_self_attr_value(stmt.target, stmt.value, receiver, rhs_imp, tainted_attrs, defined)
        elif isinstance(stmt, ast.AugAssign):
            attrs: set[str] = set()
            _collect_self_attrs(stmt.target, receiver, attrs)
            for a in attrs:
                if a not in tainted_attrs:
                    defined.add(a)
        elif isinstance(stmt, ast.If):
            branches = [stmt.body, stmt.orelse]
            imp_out, def_out, taint_out = _merge_branches(
                local_imported, defined, branches, in_class=True, receiver=receiver, base_tainted_attrs=tainted_attrs
            )
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)
            tainted_attrs.clear()
            tainted_attrs.update(taint_out)
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            branches = [[], stmt.body + stmt.orelse]
            imp_out, def_out, taint_out = _merge_branches(
                local_imported, defined, branches, in_class=True, receiver=receiver, base_tainted_attrs=tainted_attrs
            )
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)
            tainted_attrs.clear()
            tainted_attrs.update(taint_out)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            _scan_method_stmts(stmt.body, receiver, local_imported, tainted_attrs, defined)
        elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
            branches = [stmt.body + stmt.orelse] + [h.body for h in stmt.handlers]
            imp_out, def_out, taint_out = _merge_branches(
                local_imported, defined, branches, in_class=True, receiver=receiver, base_tainted_attrs=tainted_attrs
            )
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)
            tainted_attrs.clear()
            tainted_attrs.update(taint_out)
            _scan_method_stmts(stmt.finalbody, receiver, local_imported, tainted_attrs, defined)
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            has_wildcard = any(
                isinstance(c.pattern, ast.MatchAs) and c.pattern.pattern is None and c.guard is None
                for c in stmt.cases
            )
            branches = [case.body for case in stmt.cases] + ([] if has_wildcard else [[]])
            imp_out, def_out, taint_out = _merge_branches(
                local_imported, defined, branches, in_class=True, receiver=receiver, base_tainted_attrs=tainted_attrs
            )
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)
            tainted_attrs.clear()
            tainted_attrs.update(taint_out)


def _scan_method_self_attrs(fn: ast.FunctionDef | ast.AsyncFunctionDef, imported: set[str], defined: set[str]) -> None:
    all_args = list(fn.args.posonlyargs) + list(fn.args.args)
    if not all_args:
        return
    receiver = all_args[0].arg
    method_defined: set[str] = set()
    _scan_method_stmts(fn.body, receiver, set(imported), set(), method_defined)
    defined.update(method_defined)


def _scan_scope_stmts(stmts: list[ast.stmt], local_imported: set[str], defined: set[str], *, in_class: bool = False) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                local_imported.add(bound)
                defined.discard(bound)
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                local_imported.add(bound)
                defined.discard(bound)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(stmt.name)
            local_imported.discard(stmt.name)
            if in_class:
                _scan_method_self_attrs(stmt, local_imported, defined)
        elif isinstance(stmt, ast.ClassDef):
            defined.add(stmt.name)
            local_imported.discard(stmt.name)
            class_defined: set[str] = set()
            _scan_scope_stmts(stmt.body, set(local_imported), class_defined, in_class=True)
            defined.update(class_defined)
        elif hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
            if isinstance(stmt.name, ast.Name):
                defined.add(stmt.name.id)
                local_imported.discard(stmt.name.id)
        elif isinstance(stmt, ast.Assign):
            rhs_imp = frozenset(local_imported)
            for t in stmt.targets:
                _bind_target_value(t, stmt.value, rhs_imp, local_imported, defined)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is None:
                continue
            rhs_imp = frozenset(local_imported)
            _bind_target_value(stmt.target, stmt.value, rhs_imp, local_imported, defined)
        elif isinstance(stmt, ast.AugAssign):
            names: set[str] = set()
            _collect_bound_names(stmt.target, names)
            for n in names:
                if n not in local_imported:
                    defined.add(n)
        elif isinstance(stmt, ast.If):
            branches = [stmt.body, stmt.orelse]
            imp_out, def_out, _ = _merge_branches(local_imported, defined, branches, in_class=in_class)
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            branches = [[], stmt.body + stmt.orelse]
            imp_out, def_out, _ = _merge_branches(local_imported, defined, branches, in_class=in_class)
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            _scan_scope_stmts(stmt.body, local_imported, defined, in_class=in_class)
        elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
            branches = [stmt.body + stmt.orelse] + [h.body for h in stmt.handlers]
            imp_out, def_out, _ = _merge_branches(local_imported, defined, branches, in_class=in_class)
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)
            _scan_scope_stmts(stmt.finalbody, local_imported, defined, in_class=in_class)
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            has_wildcard = any(
                isinstance(c.pattern, ast.MatchAs) and c.pattern.pattern is None and c.guard is None
                for c in stmt.cases
            )
            branches = [case.body for case in stmt.cases] + ([] if has_wildcard else [[]])
            imp_out, def_out, _ = _merge_branches(local_imported, defined, branches, in_class=in_class)
            local_imported.clear()
            local_imported.update(imp_out)
            defined.clear()
            defined.update(def_out)


def defined_python_symbols(file_path: Path) -> set[str]:
    """Names operatively defined in module/class scope or self/cls attrs, excluding imports and alias pass-throughs."""
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    defined: set[str] = set()
    _scan_scope_stmts(tree.body, set(), defined, in_class=False)
    return defined


missing = 0
py_cache: dict[Path, set[str]] = {}

for lineno, raw in enumerate(manifest.read_text(encoding="utf-8").splitlines(), 1):
    if not raw.strip() or raw.lstrip().startswith("#"):
        continue
    cols = raw.split("\t")
    if len(cols) < 3 or not cols[0].strip() or not cols[1].strip():
        print(
            f"{manifest.name}:{lineno}: malformed row (expected path<TAB>symbol_regex<TAB>why)",
            file=sys.stderr,
        )
        missing = 1
        continue
    rel_path, symbol_regex = cols[0].strip(), cols[1].strip()
    target = root / rel_path
    if not target.exists():
        print(f"governance_sensitivity_manifest.tsv names a missing path: {rel_path}", file=sys.stderr)
        missing = 1
        continue
    if symbol_regex == "-":
        continue
    alternatives = [part.strip() for part in symbol_regex.split("|")]
    if any(not part for part in alternatives):
        print(
            f"governance_sensitivity_manifest.tsv:{lineno}: empty regex alternative in {symbol_regex!r}",
            file=sys.stderr,
        )
        missing = 1
        continue
    if target.suffix == ".py":
        if target not in py_cache:
            py_cache[target] = defined_python_symbols(target)
        defined = py_cache[target]
        for sym in alternatives:
            if not ident_re.match(sym):
                print(
                    f"governance_sensitivity_manifest.tsv:{lineno}: Python symbol {sym!r} in {rel_path} must be a plain identifier",
                    file=sys.stderr,
                )
                missing = 1
            elif sym not in defined:
                print(
                    f"governance_sensitivity_manifest.tsv names a symbol not operatively defined in {rel_path} "
                    f"(missing or hollow import re-export): {sym}",
                    file=sys.stderr,
                )
                missing = 1
    else:
        non_comment = "\n".join(
            line for line in target.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        )
        for pat in alternatives:
            if not re.search(pat, non_comment):
                print(
                    f"governance_sensitivity_manifest.tsv names a pattern not found in {rel_path}: {pat}",
                    file=sys.stderr,
                )
                missing = 1

if missing:
    print("A sensitive file or symbol moved without a manifest update — re-anchor the entry.", file=sys.stderr)
    sys.exit(1)

print("governance sensitivity manifest paths and operative symbols all verified.")
PY
    ;;
--diff)
    base="${2:?usage: $0 --diff <base-ref>}"
    changed="$(git -C "$ROOT" diff --name-only "$base"...HEAD)"
    while IFS=$'\t' read -r path symbol why; do
        printf '%s\n' "$changed" | grep -qxF "$path" || continue
        if [ "$symbol" = "-" ]; then
            printf '%s\t%s\n' "$path" "$why"
        elif git -C "$ROOT" diff -U0 "$base"...HEAD -- "$path" \
                | grep -E '^[+-][^+-]' | grep -Eq "$symbol"; then
            printf '%s\t%s\n' "$path" "$why"
        fi
    done < <(manifest_rows)
    ;;
*)
    echo "usage: $0 --check | --diff <base-ref>" >&2
    exit 2
    ;;
esac
