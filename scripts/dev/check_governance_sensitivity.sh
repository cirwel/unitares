#!/usr/bin/env bash
# check_governance_sensitivity.sh — advisory detector for governance-weakening
# diffs (unitares #1671, threat-model "the governor is authored by the
# governed" subsection).
#
# Modes:
#   --check          verify every manifest path still exists inside the repo and
#                    every listed Python symbol has an unconditional static AST
#                    declaration in that module (not missing, conditional, or
#                    left behind as a compatibility import/alias re-export after
#                    a refactor like #3169). Accepted Python forms: undecorated
#                    top-level functions/async functions, top-level classes
#                    (undecorated or `@dataclass`), top-level static
#                    literal/container/arithmetic assignments or `TABLE[KEY]`
#                    lookups into another manifest-anchored static `dict`, and
#                    unconditional top-level class methods (undecorated or
#                    `@staticmethod`/`@classmethod`/`@property`), class
#                    attributes, or `__init__` `self.<attr>` assignments. This
#                    is a syntactic authoring-form convention for cooperating
#                    maintainers, not a runtime Python interpreter or
#                    adversarial sandbox: decorated top-level functions (e.g.
#                    `@mcp_tool` handlers) and definitions wrapped in
#                    if/try/with/loops fail by design, and runtime mutations
#                    (dict.pop, setattr, globals()) are out of scope.
#   --diff <base>    list manifest entries touched by the diff base...HEAD.
#                    Whole-file entries (symbol_regex `-`) match on any
#                    change to the file; symbol entries match when an
#                    added/removed line hits the regex OR (for Python files
#                    with identifier entries) when an added/removed line falls
#                    inside the AST declaration span (including function/method
#                    bodies and multi-line assignments) of a listed symbol in
#                    either the merge-base or HEAD version. Prints one line per
#                    hit: path<TAB>why. Exits 0 on valid invocations (including
#                    when hits are found — this is an advisory, not a gate: a
#                    gate that fights the maintainer gets routed around, which
#                    reproduces the problem one layer up), and non-zero if the
#                    manifest is missing or git fails.
set -euo pipefail

ROOT="${GOVERNANCE_SENSITIVITY_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
MANIFEST="${GOVERNANCE_SENSITIVITY_MANIFEST:-$ROOT/scripts/dev/governance_sensitivity_manifest.tsv}"

case "${1:-}" in
--check)
    python3 - "$ROOT" "$MANIFEST" <<'PY'
import ast
from collections import Counter
from dataclasses import dataclass
import math
from pathlib import Path
import re
import sys
from typing import Any

root = Path(sys.argv[1])
manifest = Path(sys.argv[2])
root_resolved = root.resolve()
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SCALAR_TYPES = (int, float, str, bytes, bool, type(None))


def _is_immutable_const(val: Any) -> bool:
    if isinstance(val, SCALAR_TYPES):
        return not (isinstance(val, float) and not math.isfinite(val))
    if isinstance(val, (tuple, frozenset)):
        return all(_is_immutable_const(x) for x in val)
    return False


def _scope_bindings(
    stmts: list[ast.stmt],
    *,
    is_module: bool = False,
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None,
) -> tuple[Counter[str], bool]:
    """Count every lexical binding/deletion/global declaration in one scope."""
    counts: Counter[str] = Counter()
    has_star_import = False

    def add_target(target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            counts[target.id] += 1
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                add_target(elt)
        elif isinstance(target, ast.Starred):
            add_target(target.value)
        elif isinstance(target, ast.expr):
            walk_expr(target)

    def walk_expr(expr: ast.AST | None) -> None:
        if expr is None:
            return
        if isinstance(expr, ast.Lambda):
            for d in list(expr.args.defaults) + [x for x in expr.args.kw_defaults if x is not None]:
                walk_expr(d)
            return
        if isinstance(expr, ast.NamedExpr):
            add_target(expr.target)
            walk_expr(expr.value)
            return
        for child in ast.iter_child_nodes(expr):
            if isinstance(child, ast.expr):
                walk_expr(child)
            elif isinstance(child, ast.comprehension):
                walk_expr(child.iter)
                for cond in child.ifs:
                    walk_expr(cond)

    def walk_callable_header(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in fn.decorator_list:
            walk_expr(dec)
        for d in list(fn.args.defaults) + [x for x in fn.args.kw_defaults if x is not None]:
            walk_expr(d)
        for arg in (
            list(fn.args.posonlyargs)
            + list(fn.args.args)
            + list(fn.args.kwonlyargs)
            + ([fn.args.vararg] if fn.args.vararg else [])
            + ([fn.args.kwarg] if fn.args.kwarg else [])
        ):
            walk_expr(arg.annotation)
        walk_expr(fn.returns)
        for tp in getattr(fn, "type_params", ()):
            for child in ast.iter_child_nodes(tp):
                if isinstance(child, ast.expr):
                    walk_expr(child)

    def walk_stmt(stmt: ast.AST) -> None:
        nonlocal has_star_import
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            counts[stmt.name] += 1
            walk_callable_header(stmt)
            for sub in ast.walk(stmt):
                if is_module and isinstance(sub, ast.Global):
                    for gn in sub.names:
                        counts[gn] += 1
                elif fn_node is not None and isinstance(sub, ast.Nonlocal):
                    for nn in sub.names:
                        counts[nn] += 1
            return
        if isinstance(stmt, ast.ClassDef):
            counts[stmt.name] += 1
            for dec in stmt.decorator_list:
                walk_expr(dec)
            for base in stmt.bases:
                walk_expr(base)
            for kw in stmt.keywords:
                walk_expr(kw.value)
            for tp in getattr(stmt, "type_params", ()):
                for child in ast.iter_child_nodes(tp):
                    if isinstance(child, ast.expr):
                        walk_expr(child)
            if is_module:
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Global):
                        for gn in sub.names:
                            counts[gn] += 1
            elif fn_node is not None:
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Nonlocal):
                        for nn in sub.names:
                            counts[nn] += 1
            return
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                counts[alias.asname or alias.name.split(".")[0]] += 1
            return
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name == "*":
                    has_star_import = True
                else:
                    counts[alias.asname or alias.name] += 1
            return
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                add_target(t)
            walk_expr(stmt.value)
            return
        if isinstance(stmt, ast.AnnAssign):
            add_target(stmt.target)
            walk_expr(stmt.annotation)
            walk_expr(stmt.value)
            return
        if isinstance(stmt, ast.AugAssign):
            add_target(stmt.target)
            walk_expr(stmt.value)
            return
        if isinstance(stmt, ast.Delete):
            for t in stmt.targets:
                add_target(t)
            return
        if isinstance(stmt, (ast.Global, ast.Nonlocal)):
            for name in stmt.names:
                counts[name] += 1
            return
        if hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
            add_target(stmt.name)
            walk_expr(stmt.value)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            add_target(stmt.target)
            walk_expr(stmt.iter)
            for body_stmt in list(stmt.body) + list(stmt.orelse):
                walk_stmt(body_stmt)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                walk_expr(item.context_expr)
                if item.optional_vars is not None:
                    add_target(item.optional_vars)
            for body_stmt in stmt.body:
                walk_stmt(body_stmt)
            return
        if isinstance(stmt, ast.ExceptHandler):
            walk_expr(stmt.type)
            if stmt.name:
                counts[stmt.name] += 1
            for body_stmt in stmt.body:
                walk_stmt(body_stmt)
            return
        if hasattr(ast, "match_case") and isinstance(stmt, ast.match_case):
            for pat in ast.walk(stmt.pattern):
                if isinstance(pat, (ast.MatchAs, ast.MatchStar)) and pat.name:
                    counts[pat.name] += 1
                elif isinstance(pat, ast.MatchMapping) and pat.rest:
                    counts[pat.rest] += 1
            walk_expr(stmt.guard)
            for body_stmt in stmt.body:
                walk_stmt(body_stmt)
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.expr):
                walk_expr(child)
            else:
                walk_stmt(child)

    if fn_node is not None:
        for tp in getattr(fn_node, "type_params", ()):
            if hasattr(tp, "name"):
                counts[tp.name] += 1
    for s in stmts:
        walk_stmt(s)
    return counts, has_star_import


def _resolve_import_target(cur_rel: str, level: int, module: str | None, orig_name: str) -> str | None:
    if level == 0:
        mod_parts = module.split(".") if module else []
    else:
        pkg_parts = Path(cur_rel).parts[:-1]
        if level - 1 > len(pkg_parts):
            return None
        base_parts = list(pkg_parts[: len(pkg_parts) - (level - 1)])
        mod_parts = base_parts + (module.split(".") if module else [])
    if not mod_parts:
        return None
    py_cand = (root / Path(*mod_parts)).with_suffix(".py")
    pkg_dir = root / Path(*mod_parts)
    init_cand = pkg_dir / "__init__.py"
    if py_cand.exists() and init_cand.exists():
        return None
    if py_cand.is_file() and py_cand.resolve().is_relative_to(root_resolved):
        return py_cand.resolve().relative_to(root_resolved).as_posix()
    submod_cand = pkg_dir / f"{orig_name}.py"
    subpkg_cand = pkg_dir / orig_name / "__init__.py"
    if (
        init_cand.is_file()
        and not submod_cand.exists()
        and not subpkg_cand.exists()
        and init_cand.resolve().is_relative_to(root_resolved)
    ):
        return init_cand.resolve().relative_to(root_resolved).as_posix()
    return None


@dataclass(frozen=True)
class ModuleAnalysis:
    ok: bool
    has_star_import: bool
    mod_touches: Counter[str]
    top_declared: frozenset[str]
    class_declared: dict[str, int]
    immutable_consts: dict[str, Any]
    static_dicts: dict[str, dict[Any, Any]]


manifest_py_symbols: dict[str, set[str]] = {}
parsed_rows: list[tuple[int, str, str | None, str]] = []
errors: list[str] = []

if not manifest.is_file():
    print(f"governance sensitivity manifest missing: {manifest}", file=sys.stderr)
    sys.exit(1)

for lineno, raw in enumerate(manifest.read_text(encoding="utf-8").splitlines(), start=1):
    if not raw.strip() or raw.startswith("#"):
        continue
    parts = raw.split("\t")
    if len(parts) != 3 or not all(p.strip() for p in parts):
        errors.append(
            f"governance_sensitivity_manifest.tsv:{lineno}: expected 3 non-empty tab-separated columns"
        )
        continue
    rel_path, sym_spec, _why = parts
    cand = root / rel_path
    canon_rel: str | None = None
    if (
        not Path(rel_path).is_absolute()
        and cand.is_file()
        and cand.resolve().is_relative_to(root_resolved)
    ):
        resolved_rel = cand.resolve().relative_to(root_resolved).as_posix()
        if resolved_rel == rel_path:
            canon_rel = resolved_rel
    parsed_rows.append((lineno, rel_path, canon_rel, sym_spec))
    if canon_rel is not None and rel_path.endswith(".py") and sym_spec != "-":
        syms = sym_spec.split("|")
        if all(IDENT_RE.match(s) for s in syms):
            manifest_py_symbols.setdefault(canon_rel, set()).update(syms)

module_cache: dict[str, ModuleAnalysis] = {}


def _analyze_module(canon_rel: str, active_stack: frozenset[str] = frozenset()) -> ModuleAnalysis:
    if canon_rel in module_cache:
        return module_cache[canon_rel]
    if canon_rel in active_stack:
        return ModuleAnalysis(False, False, Counter(), frozenset(), {}, {}, {})
    try:
        source = (root_resolved / canon_rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=canon_rel)
    except (OSError, UnicodeDecodeError, SyntaxError):
        res = ModuleAnalysis(False, False, Counter(), frozenset(), {}, {}, {})
        module_cache[canon_rel] = res
        return res

    next_stack = active_stack | {canon_rel}
    mod_touches, mod_star = _scope_bindings(tree.body, is_module=True)
    prior_immutable: dict[str, Any] = {}
    static_dicts: dict[str, dict[Any, Any]] = {}
    prior_from_imports: dict[str, tuple[str, str]] = {}
    dataclass_decorators: set[str] = set()
    top_declared: set[str] = set()
    class_declared: Counter[str] = Counter()

    def is_dataclass_decorator(dec: ast.expr) -> bool:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name):
            return target.id in dataclass_decorators
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            return f"{target.value.id}.{target.attr}" in dataclass_decorators
        return False

    def eval_static_expr(
        expr: ast.expr,
        local_immutable: dict[str, Any],
        *,
        local_touches: Counter[str] | None = None,
        fallback_immutable: dict[str, Any] | None = None,
        allow_anchored_table_lookup: bool = False,
        disallowed_names: frozenset[str] = frozenset(),
    ) -> tuple[bool, Any]:
        if isinstance(expr, ast.Constant):
            val = expr.value
            if isinstance(val, SCALAR_TYPES) and not (isinstance(val, float) and not math.isfinite(val)):
                return True, val
            return False, None
        if isinstance(expr, ast.Name):
            name = expr.id
            if name in disallowed_names:
                return False, None
            if name in local_immutable:
                return True, local_immutable[name]
            if (
                fallback_immutable is not None
                and (local_touches is None or local_touches[name] == 0)
                and name in fallback_immutable
            ):
                return True, fallback_immutable[name]
            return False, None
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
            ok, val = eval_static_expr(
                expr.operand,
                local_immutable,
                local_touches=local_touches,
                fallback_immutable=fallback_immutable,
                disallowed_names=disallowed_names,
            )
            if ok and isinstance(val, (int, float)) and not isinstance(val, bool):
                res_val = +val if isinstance(expr.op, ast.UAdd) else -val
                if not (isinstance(res_val, float) and not math.isfinite(res_val)):
                    return True, res_val
            return False, None
        if isinstance(expr, ast.BinOp) and isinstance(
            expr.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod)
        ):
            lok, lval = eval_static_expr(
                expr.left,
                local_immutable,
                local_touches=local_touches,
                fallback_immutable=fallback_immutable,
                disallowed_names=disallowed_names,
            )
            rok, rval = eval_static_expr(
                expr.right,
                local_immutable,
                local_touches=local_touches,
                fallback_immutable=fallback_immutable,
                disallowed_names=disallowed_names,
            )
            if not (lok and rok):
                return False, None
            if isinstance(expr.op, ast.Add) and (
                (isinstance(lval, str) and isinstance(rval, str))
                or (isinstance(lval, bytes) and isinstance(rval, bytes))
                or (isinstance(lval, tuple) and isinstance(rval, tuple))
            ):
                if len(lval) + len(rval) <= 10000:
                    return True, lval + rval
                return False, None
            if (
                isinstance(lval, (int, float))
                and not isinstance(lval, bool)
                and isinstance(rval, (int, float))
                and not isinstance(rval, bool)
            ):
                try:
                    if isinstance(expr.op, ast.Add):
                        out = lval + rval
                    elif isinstance(expr.op, ast.Sub):
                        out = lval - rval
                    elif isinstance(expr.op, ast.Mult):
                        out = lval * rval
                    elif isinstance(expr.op, ast.Div):
                        out = lval / rval
                    elif isinstance(expr.op, ast.FloorDiv):
                        out = lval // rval
                    else:
                        out = lval % rval
                except ZeroDivisionError:
                    return False, None
                if not (isinstance(out, float) and not math.isfinite(out)):
                    return True, out
            return False, None
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            items: list[Any] = []
            for elt in expr.elts:
                if isinstance(elt, ast.Starred):
                    return False, None
                eok, eval_v = eval_static_expr(
                    elt,
                    local_immutable,
                    local_touches=local_touches,
                    fallback_immutable=fallback_immutable,
                    disallowed_names=disallowed_names,
                )
                if not eok:
                    return False, None
                items.append(eval_v)
            if isinstance(expr, ast.Tuple):
                return True, tuple(items)
            if isinstance(expr, ast.List):
                return True, items
            if all(_is_immutable_const(x) for x in items):
                return True, set(items)
            return False, None
        if isinstance(expr, ast.Dict):
            mapping: dict[Any, Any] = {}
            for k_node, v_node in zip(expr.keys, expr.values):
                if k_node is None or v_node is None:
                    return False, None
                kok, kval = eval_static_expr(
                    k_node,
                    local_immutable,
                    local_touches=local_touches,
                    fallback_immutable=fallback_immutable,
                    disallowed_names=disallowed_names,
                )
                vok, vval = eval_static_expr(
                    v_node,
                    local_immutable,
                    local_touches=local_touches,
                    fallback_immutable=fallback_immutable,
                    disallowed_names=disallowed_names,
                )
                if not (kok and vok and _is_immutable_const(kval)) or kval in mapping:
                    return False, None
                mapping[kval] = vval
            return True, mapping
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id in {"frozenset", "tuple"}
            and not expr.keywords
            and len(expr.args) <= 1
            and expr.func.id not in disallowed_names
            and mod_touches[expr.func.id] == 0
            and (local_touches is None or local_touches[expr.func.id] == 0)
        ):
            if not expr.args:
                return True, (frozenset() if expr.func.id == "frozenset" else ())
            aok, aval = eval_static_expr(
                expr.args[0],
                local_immutable,
                local_touches=local_touches,
                fallback_immutable=fallback_immutable,
                disallowed_names=disallowed_names,
            )
            if not aok or not isinstance(aval, (tuple, list, set, frozenset)):
                return False, None
            if expr.func.id == "tuple":
                return True, tuple(aval)
            if all(_is_immutable_const(x) for x in aval):
                return True, frozenset(aval)
            return False, None
        if (
            allow_anchored_table_lookup
            and isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Name)
            and expr.value.id in prior_from_imports
        ):
            tbl_rel, orig_tbl = prior_from_imports[expr.value.id]
            if orig_tbl not in manifest_py_symbols.get(tbl_rel, set()):
                return False, None
            tbl_mod = _analyze_module(tbl_rel, next_stack)
            if not tbl_mod.ok or tbl_mod.has_star_import or orig_tbl not in tbl_mod.static_dicts:
                return False, None
            kok, kval = eval_static_expr(
                expr.slice,
                local_immutable,
                local_touches=local_touches,
                fallback_immutable=fallback_immutable,
                disallowed_names=disallowed_names,
            )
            if not kok and isinstance(expr.slice, ast.Name) and expr.slice.id in prior_from_imports:
                key_rel, orig_key = prior_from_imports[expr.slice.id]
                key_mod = _analyze_module(key_rel, next_stack)
                if key_mod.ok and not key_mod.has_star_import and orig_key in key_mod.immutable_consts:
                    kok, kval = True, key_mod.immutable_consts[orig_key]
            tbl_dict = tbl_mod.static_dicts[orig_tbl]
            if (
                kok
                and _is_immutable_const(kval)
                and any(type(k) is type(kval) and k == kval for k in tbl_dict)
            ):
                return True, tbl_dict[kval]
        return False, None

    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local_name = alias.asname or alias.name.split(".")[0]
                if alias.name == "dataclasses" and mod_touches[local_name] == 1:
                    dataclass_decorators.add(f"{local_name}.dataclass")
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                if mod_touches[local_name] != 1:
                    continue
                if stmt.level == 0 and stmt.module == "dataclasses" and alias.name == "dataclass":
                    dataclass_decorators.add(local_name)
                resolved = _resolve_import_target(canon_rel, stmt.level, stmt.module, alias.name)
                if resolved is not None:
                    prior_from_imports[local_name] = (resolved, alias.name)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                mod_touches[stmt.name] == 1
                and not stmt.decorator_list
                and not getattr(stmt, "type_params", ())
            ):
                top_declared.add(stmt.name)
        elif isinstance(stmt, ast.ClassDef):
            if mod_touches[stmt.name] != 1 or getattr(stmt, "type_params", ()):
                continue
            if not all(is_dataclass_decorator(d) for d in stmt.decorator_list):
                continue
            top_declared.add(stmt.name)
            cls_touches, cls_star = _scope_bindings(stmt.body, is_module=False)
            if cls_star:
                continue
            cls_immutable: dict[str, Any] = {}
            mod_snapshot = dict(prior_immutable)
            for cstmt in stmt.body:
                if isinstance(cstmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if cls_touches[cstmt.name] != 1 or getattr(cstmt, "type_params", ()):
                        continue
                    valid_decs = all(
                        isinstance(d, ast.Name)
                        and d.id in {"staticmethod", "classmethod", "property"}
                        and mod_touches[d.id] == 0
                        and cls_touches[d.id] == 0
                        for d in cstmt.decorator_list
                    )
                    if not valid_decs:
                        continue
                    if mod_touches[cstmt.name] == 0:
                        class_declared[cstmt.name] += 1
                    if (
                        isinstance(cstmt, ast.FunctionDef)
                        and cstmt.name == "__init__"
                        and not cstmt.decorator_list
                    ):
                        params = list(cstmt.args.posonlyargs) + list(cstmt.args.args)
                        if not params:
                            continue
                        recv = params[0].arg
                        param_names = frozenset(
                            a.arg
                            for a in (
                                list(cstmt.args.posonlyargs)
                                + list(cstmt.args.args)
                                + list(cstmt.args.kwonlyargs)
                                + ([cstmt.args.vararg] if cstmt.args.vararg else [])
                                + ([cstmt.args.kwarg] if cstmt.args.kwarg else [])
                            )
                        )
                        init_touches, init_star = _scope_bindings(cstmt.body, fn_node=cstmt)
                        if init_star or init_touches[recv] != 0:
                            continue
                        deleted_attrs: set[str] = set()
                        recv_attr_stores: Counter[str] = Counter()
                        for sub in ast.walk(cstmt):
                            if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Del):
                                deleted_attrs.add(sub.attr)
                            elif (
                                isinstance(sub, ast.Attribute)
                                and isinstance(sub.ctx, ast.Store)
                                and isinstance(sub.value, ast.Name)
                                and sub.value.id == recv
                            ):
                                recv_attr_stores[sub.attr] += 1
                        disallowed = param_names | frozenset(init_touches.keys())
                        for istmt in cstmt.body:
                            attr_name: str | None = None
                            rhs: ast.expr | None = None
                            if (
                                isinstance(istmt, ast.Assign)
                                and len(istmt.targets) == 1
                                and isinstance(istmt.targets[0], ast.Attribute)
                                and isinstance(istmt.targets[0].value, ast.Name)
                                and istmt.targets[0].value.id == recv
                            ):
                                attr_name = istmt.targets[0].attr
                                rhs = istmt.value
                            elif (
                                isinstance(istmt, ast.AnnAssign)
                                and istmt.value is not None
                                and isinstance(istmt.target, ast.Attribute)
                                and isinstance(istmt.target.value, ast.Name)
                                and istmt.target.value.id == recv
                            ):
                                attr_name = istmt.target.attr
                                rhs = istmt.value
                            if (
                                attr_name is not None
                                and rhs is not None
                                and mod_touches[attr_name] == 0
                                and cls_touches[attr_name] == 0
                                and attr_name not in deleted_attrs
                                and recv_attr_stores[attr_name] == 1
                            ):
                                iok, _ = eval_static_expr(
                                    rhs,
                                    mod_snapshot,
                                    disallowed_names=disallowed,
                                )
                                if iok:
                                    class_declared[attr_name] += 1
                elif (
                    isinstance(cstmt, ast.Assign)
                    and len(cstmt.targets) == 1
                    and isinstance(cstmt.targets[0], ast.Name)
                ) or (
                    isinstance(cstmt, ast.AnnAssign)
                    and cstmt.value is not None
                    and isinstance(cstmt.target, ast.Name)
                ):
                    cname = cstmt.targets[0].id if isinstance(cstmt, ast.Assign) else cstmt.target.id  # type: ignore[union-attr]
                    crhs = cstmt.value
                    assert crhs is not None
                    if cls_touches[cname] != 1:
                        continue
                    cok, cval = eval_static_expr(
                        crhs,
                        cls_immutable,
                        local_touches=cls_touches,
                        fallback_immutable=mod_snapshot,
                    )
                    if cok:
                        if mod_touches[cname] == 0:
                            class_declared[cname] += 1
                        if _is_immutable_const(cval):
                            cls_immutable[cname] = cval
        elif (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ) or (
            isinstance(stmt, ast.AnnAssign)
            and stmt.value is not None
            and isinstance(stmt.target, ast.Name)
        ):
            tname = stmt.targets[0].id if isinstance(stmt, ast.Assign) else stmt.target.id  # type: ignore[union-attr]
            trhs = stmt.value
            assert trhs is not None
            if mod_touches[tname] != 1:
                continue
            tok, tval = eval_static_expr(
                trhs,
                prior_immutable,
                allow_anchored_table_lookup=True,
            )
            if tok:
                top_declared.add(tname)
                if _is_immutable_const(tval):
                    prior_immutable[tname] = tval
                elif isinstance(tval, dict):
                    static_dicts[tname] = tval

    res = ModuleAnalysis(
        ok=True,
        has_star_import=mod_star,
        mod_touches=mod_touches,
        top_declared=frozenset(top_declared),
        class_declared=dict(class_declared),
        immutable_consts=prior_immutable,
        static_dicts=static_dicts,
    )
    if not active_stack:
        module_cache[canon_rel] = res
    return res


for lineno, rel_path, canon_rel, sym_spec in parsed_rows:
    if canon_rel is None:
        errors.append(f"governance_sensitivity_manifest.tsv names a missing path: {rel_path}")
        continue
    if sym_spec == "-":
        continue
    if not rel_path.endswith(".py"):
        try:
            text = (root_resolved / canon_rel).read_text(encoding="utf-8")
            matched = re.search(sym_spec, text, re.MULTILINE) is not None
        except (OSError, UnicodeDecodeError, re.error):
            matched = False
        if not matched:
            errors.append(
                f"governance_sensitivity_manifest.tsv:{lineno}: pattern {sym_spec!r} not found in {rel_path}"
            )
        continue
    syms = sym_spec.split("|")
    bad_tokens = [s for s in syms if not IDENT_RE.match(s)]
    if bad_tokens:
        errors.append(
            f"governance_sensitivity_manifest.tsv:{lineno}: Python symbol entries must be pipe-separated identifiers (got {bad_tokens!r} in {rel_path})"
        )
        continue
    analysis = _analyze_module(canon_rel)
    for sym in syms:
        total_decls = (1 if sym in analysis.top_declared else 0) + analysis.class_declared.get(sym, 0)
        if not analysis.ok or analysis.has_star_import or total_decls != 1:
            errors.append(
                f"governance_sensitivity_manifest.tsv: symbol {sym!r} is not statically declared in {rel_path}"
            )

if errors:
    for err in errors:
        print(err, file=sys.stderr)
    print(
        "A sensitive file or symbol moved, became a re-export, or violated the static declaration convention — re-anchor the entry.",
        file=sys.stderr,
    )
    sys.exit(1)

print("governance sensitivity manifest paths and static declarations all verified.")
PY
    ;;
--diff)
    base="${2:?usage: $0 --diff <base-ref>}"
    python3 - "$ROOT" "$MANIFEST" "$base" <<'PY'
from __future__ import annotations

import ast
from pathlib import Path
import re
import subprocess
import sys

root = Path(sys.argv[1])
manifest = Path(sys.argv[2])
base = sys.argv[3]
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _git_text(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _git_bytes(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True,
        check=False,
    )


def _parse_patch(patch: str) -> tuple[list[str], set[int], set[int]]:
    """Return (changed_line_bodies, old_changed_lines, new_changed_lines) for a unified diff."""
    changed_lines: list[str] = []
    old_lines: set[int] = set()
    new_lines: set[int] = set()
    old_ln = 0
    new_ln = 0
    old_rem = 0
    new_rem = 0

    def start_hunk(m: re.Match[str]) -> tuple[int, int, int, int]:
        o_start = int(m.group(1))
        o_count = int(m.group(2)) if m.group(2) is not None else 1
        n_start = int(m.group(3))
        n_count = int(m.group(4)) if m.group(4) is not None else 1
        return o_start, n_start, o_count, n_count

    for line in patch.splitlines():
        if old_rem == 0 and new_rem == 0:
            m = HUNK_RE.match(line)
            if m:
                old_ln, new_ln, old_rem, new_rem = start_hunk(m)
            continue
        if line.startswith("\\"):
            continue
        if line.startswith("-"):
            changed_lines.append(line[1:])
            old_lines.add(old_ln)
            old_ln += 1
            old_rem = max(0, old_rem - 1)
        elif line.startswith("+"):
            changed_lines.append(line[1:])
            new_lines.add(new_ln)
            new_ln += 1
            new_rem = max(0, new_rem - 1)
        elif line.startswith(" "):
            old_ln += 1
            new_ln += 1
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
        else:
            old_rem = 0
            new_rem = 0
            m = HUNK_RE.match(line)
            if m:
                old_ln, new_ln, old_rem, new_rem = start_hunk(m)
    return changed_lines, old_lines, new_lines


def _target_names(target: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.update(_target_names(target.value))
    return names


def _node_span(node: ast.stmt) -> tuple[int, int]:
    decs = getattr(node, "decorator_list", ())
    start = min([node.lineno] + [d.lineno for d in decs])
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return (start, end)


def _declaration_spans(tree: ast.Module, syms: set[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name in syms:
                spans.append(_node_span(stmt))
        elif isinstance(stmt, ast.ClassDef):
            if stmt.name in syms:
                spans.append(_node_span(stmt))
            for cstmt in stmt.body:
                if isinstance(cstmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if cstmt.name in syms:
                        spans.append(_node_span(cstmt))
                    if isinstance(cstmt, ast.FunctionDef) and cstmt.name == "__init__":
                        params = list(cstmt.args.posonlyargs) + list(cstmt.args.args)
                        if params:
                            recv = params[0].arg
                            for istmt in cstmt.body:
                                attr_name: str | None = None
                                if (
                                    isinstance(istmt, ast.Assign)
                                    and len(istmt.targets) == 1
                                    and isinstance(istmt.targets[0], ast.Attribute)
                                    and isinstance(istmt.targets[0].value, ast.Name)
                                    and istmt.targets[0].value.id == recv
                                ):
                                    attr_name = istmt.targets[0].attr
                                elif (
                                    isinstance(istmt, ast.AnnAssign)
                                    and isinstance(istmt.target, ast.Attribute)
                                    and isinstance(istmt.target.value, ast.Name)
                                    and istmt.target.value.id == recv
                                ):
                                    attr_name = istmt.target.attr
                                if attr_name in syms:
                                    spans.append(_node_span(istmt))
                elif isinstance(cstmt, ast.Assign):
                    if any(_target_names(t) & syms for t in cstmt.targets):
                        spans.append(_node_span(cstmt))
                elif isinstance(cstmt, ast.AnnAssign):
                    if _target_names(cstmt.target) & syms:
                        spans.append(_node_span(cstmt))
        elif isinstance(stmt, ast.Assign):
            if any(_target_names(t) & syms for t in stmt.targets):
                spans.append(_node_span(stmt))
        elif isinstance(stmt, ast.AnnAssign):
            if _target_names(stmt.target) & syms:
                spans.append(_node_span(stmt))
    return spans


def _lines_overlap(lines: set[int], spans: list[tuple[int, int]]) -> bool:
    for ln in lines:
        for start, end in spans:
            if start <= ln <= end:
                return True
    return False


if not manifest.is_file():
    print(f"governance sensitivity manifest missing: {manifest}", file=sys.stderr)
    sys.exit(1)

mb_proc = _git_text("merge-base", base, "HEAD")
if mb_proc.returncode != 0 or not mb_proc.stdout.strip():
    if mb_proc.stderr:
        sys.stderr.write(mb_proc.stderr)
    else:
        print(f"failed to resolve merge-base for {base!r} and HEAD", file=sys.stderr)
    sys.exit(mb_proc.returncode or 1)
old_rev = mb_proc.stdout.strip()

changed_proc = _git_text("diff", "--name-status", "--no-renames", "--no-ext-diff", old_rev, "HEAD")
if changed_proc.returncode != 0:
    if changed_proc.stderr:
        sys.stderr.write(changed_proc.stderr)
    sys.exit(changed_proc.returncode)

changed_status: dict[str, str] = {}
for row in changed_proc.stdout.splitlines():
    if not row:
        continue
    fields = row.split("\t", 1)
    if len(fields) == 2:
        changed_status[fields[1]] = fields[0][:1]

if not changed_status:
    sys.exit(0)

patch_cache: dict[str, tuple[list[str], set[int], set[int]]] = {}
# Cached value is (parsed_tree, parse_failed)
ast_cache: dict[tuple[str, str], tuple[ast.Module | None, bool]] = {}


def _get_patch(rel_path: str) -> tuple[list[str], set[int], set[int]]:
    if rel_path not in patch_cache:
        p = _git_text("diff", "-U0", "--no-renames", "--no-ext-diff", old_rev, "HEAD", "--", rel_path)
        if p.returncode != 0:
            if p.stderr:
                sys.stderr.write(p.stderr)
            sys.exit(p.returncode)
        patch_cache[rel_path] = _parse_patch(p.stdout)
    return patch_cache[rel_path]


def _get_ast(rev: str, rel_path: str, *, required: bool) -> tuple[ast.Module | None, bool]:
    key = (rev, rel_path)
    if key not in ast_cache:
        res = _git_bytes("show", f"{rev}:{rel_path}")
        if res.returncode != 0:
            if required:
                if res.stderr:
                    sys.stderr.write(res.stderr.decode("utf-8", errors="replace"))
                else:
                    print(f"failed to read {rev}:{rel_path}", file=sys.stderr)
                sys.exit(res.returncode)
            ast_cache[key] = (None, False)
            return ast_cache[key]
        try:
            tree = ast.parse(res.stdout, filename=f"{rev}:{rel_path}")
            ast_cache[key] = (tree, False)
        except (SyntaxError, ValueError):
            ast_cache[key] = (None, True)
    return ast_cache[key]


for raw in manifest.read_text(encoding="utf-8").splitlines():
    if not raw.strip() or raw.startswith("#"):
        continue
    parts = raw.split("\t")
    if len(parts) < 3:
        continue
    rel_path, symbol, why = parts[0], parts[1], "\t".join(parts[2:])
    if rel_path not in changed_status:
        continue
    if symbol == "-":
        print(f"{rel_path}\t{why}")
        continue

    changed_lines, old_lines, new_lines = _get_patch(rel_path)
    matched = False
    try:
        sym_re = re.compile(symbol)
    except re.error:
        sym_re = None
    if sym_re is not None and any(sym_re.search(line) for line in changed_lines):
        matched = True

    if not matched and rel_path.endswith(".py"):
        syms = {s for s in symbol.split("|") if IDENT_RE.match(s)}
        if syms:
            status = changed_status[rel_path]
            if old_lines:
                old_tree, old_parse_err = _get_ast(old_rev, rel_path, required=(status != "A"))
                if old_parse_err or (old_tree is not None and _lines_overlap(old_lines, _declaration_spans(old_tree, syms))):
                    matched = True
            if not matched and new_lines:
                new_tree, new_parse_err = _get_ast("HEAD", rel_path, required=(status != "D"))
                if new_parse_err or (new_tree is not None and _lines_overlap(new_lines, _declaration_spans(new_tree, syms))):
                    matched = True

    if matched:
        print(f"{rel_path}\t{why}")
PY
    ;;
*)
    echo "usage: $0 --check | --diff <base-ref>" >&2
    exit 2
    ;;
esac
