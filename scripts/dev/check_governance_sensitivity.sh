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
from dataclasses import dataclass
import re
import sys
from typing import Iterable
from pathlib import Path

root = Path(sys.argv[1])
manifest = Path(sys.argv[2])
ident_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class State:
    imported: frozenset[str] = frozenset()
    defined: frozenset[str] = frozenset()
    tainted_attrs: frozenset[str] = frozenset()
    defined_attrs: frozenset[str] = frozenset()
    class_members: frozenset[tuple[str, str]] = frozenset()
    wildcard_imported: bool = False


@dataclass(frozen=True)
class ExecResult:
    normal: State | None
    breaks: tuple[State, ...] = ()
    continues: tuple[State, ...] = ()
    returns: tuple[State, ...] = ()
    observed: tuple[State, ...] = ()


def _join(states: Iterable[State]) -> State:
    items = list(states)
    if not items:
        return State()
    if len(items) == 1:
        s = items[0]
        dfn_single = s.defined - s.imported
        return State(
            imported=s.imported,
            defined=dfn_single,
            tainted_attrs=s.tainted_attrs,
            defined_attrs=s.defined_attrs - s.tainted_attrs,
            class_members=frozenset((c, m) for (c, m) in s.class_members if c in dfn_single),
            wildcard_imported=s.wildcard_imported,
        )
    imp = frozenset().union(*(s.imported for s in items))
    dfn = frozenset().union(*(s.defined for s in items)) - imp
    for s in items:
        if s.wildcard_imported:
            dfn &= s.defined
    t_attr = frozenset().union(*(s.tainted_attrs for s in items))
    d_attr = frozenset().union(*(s.defined_attrs for s in items)) - t_attr
    c_mem = frozenset(
        (c, m)
        for s in items
        for (c, m) in s.class_members
        if c in dfn and m not in imp
    )
    wild = any(s.wildcard_imported for s in items)
    return State(
        imported=imp,
        defined=dfn,
        tainted_attrs=t_attr,
        defined_attrs=d_attr,
        class_members=c_mem,
        wildcard_imported=wild,
    )


def _strip_class_owner(members: frozenset[tuple[str, str]], owner: str) -> frozenset[tuple[str, str]]:
    if not members:
        return members
    return frozenset((c, m) for (c, m) in members if c != owner)


def _bind_var(state: State, name: str, *, tainted: bool) -> State:
    cleaned_members = _strip_class_owner(state.class_members, name)
    if tainted:
        return State(
            imported=state.imported | {name},
            defined=state.defined - {name},
            tainted_attrs=state.tainted_attrs,
            defined_attrs=state.defined_attrs,
            class_members=cleaned_members,
            wildcard_imported=state.wildcard_imported,
        )
    return State(
        imported=state.imported - {name},
        defined=state.defined | {name},
        tainted_attrs=state.tainted_attrs,
        defined_attrs=state.defined_attrs,
        class_members=cleaned_members,
        wildcard_imported=state.wildcard_imported,
    )


def _bind_attr(state: State, attr: str, *, tainted: bool) -> State:
    if tainted:
        return State(
            imported=state.imported,
            defined=state.defined,
            tainted_attrs=state.tainted_attrs | {attr},
            defined_attrs=state.defined_attrs - {attr},
            class_members=state.class_members,
            wildcard_imported=state.wildcard_imported,
        )
    return State(
        imported=state.imported,
        defined=state.defined,
        tainted_attrs=state.tainted_attrs - {attr},
        defined_attrs=state.defined_attrs | {attr},
        class_members=state.class_members,
        wildcard_imported=state.wildcard_imported,
    )


def _delete_var(state: State, name: str) -> State:
    return State(
        imported=state.imported - {name},
        defined=state.defined - {name},
        tainted_attrs=state.tainted_attrs,
        defined_attrs=state.defined_attrs,
        class_members=_strip_class_owner(state.class_members, name),
        wildcard_imported=state.wildcard_imported,
    )


def _delete_attr(state: State, attr: str) -> State:
    return State(
        imported=state.imported,
        defined=state.defined,
        tainted_attrs=state.tainted_attrs - {attr},
        defined_attrs=state.defined_attrs - {attr},
        class_members=state.class_members,
        wildcard_imported=state.wildcard_imported,
    )


def _is_imported_alias_expr(
    expr: ast.AST | None,
    state: State,
    receiver: str | None = None,
    alias_memo: dict[int, bool] | None = None,
) -> bool:
    """True when expr may evaluate to a direct/indirect re-export of an imported binding."""
    if expr is None:
        return True
    if alias_memo is not None and id(expr) in alias_memo:
        return alias_memo[id(expr)]
    if isinstance(expr, ast.Name):
        return expr.id in state.imported or (state.wildcard_imported and expr.id not in state.defined)
    if isinstance(expr, ast.Attribute):
        if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
            return expr.attr in state.tainted_attrs
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo)
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name):
            if expr.func.id == "getattr" and expr.args:
                return _is_imported_alias_expr(expr.args[0], state, receiver, alias_memo)
            if expr.func.id == "__import__":
                return True
            if expr.func.id == "import_module" and _is_imported_alias_expr(expr.func, state, receiver, alias_memo):
                return True
        if isinstance(expr.func, ast.Attribute) and expr.func.attr == "import_module":
            if _is_imported_alias_expr(expr.func.value, state, receiver, alias_memo):
                return True
        return False
    if isinstance(expr, ast.Subscript):
        if (
            isinstance(expr.value, ast.Call)
            and isinstance(expr.value.func, ast.Name)
            and expr.value.func.id in {"globals", "locals", "vars"}
        ):
            return True
        if (
            isinstance(expr.value, ast.Attribute)
            and expr.value.attr in {"__dict__", "modules"}
            and _is_imported_alias_expr(expr.value.value, state, receiver, alias_memo)
        ):
            return True
        return False
    if isinstance(expr, ast.IfExp):
        return _is_imported_alias_expr(expr.body, state, receiver, alias_memo) or _is_imported_alias_expr(
            expr.orelse, state, receiver, alias_memo
        )
    if isinstance(expr, ast.BoolOp):
        return any(_is_imported_alias_expr(v, state, receiver, alias_memo) for v in expr.values)
    if isinstance(expr, ast.NamedExpr):
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo)
    return False


def _sequence_may_contain_imported(
    expr: ast.AST | None,
    state: State,
    receiver: str | None = None,
    alias_memo: dict[int, bool] | None = None,
    seq_memo: dict[int, bool] | None = None,
) -> bool:
    if expr is None:
        return True
    if seq_memo is not None and id(expr) in seq_memo:
        return seq_memo[id(expr)]
    if _is_imported_alias_expr(expr, state, receiver, alias_memo):
        return True
    if isinstance(expr, ast.Starred):
        return _sequence_may_contain_imported(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return any(_sequence_may_contain_imported(e, state, receiver, alias_memo, seq_memo) for e in expr.elts)
    if isinstance(expr, ast.IfExp):
        return _sequence_may_contain_imported(
            expr.body, state, receiver, alias_memo, seq_memo
        ) or _sequence_may_contain_imported(expr.orelse, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.BoolOp):
        return any(_sequence_may_contain_imported(v, state, receiver, alias_memo, seq_memo) for v in expr.values)
    if isinstance(expr, ast.NamedExpr):
        return _sequence_may_contain_imported(expr.value, state, receiver, alias_memo, seq_memo)
    return False


def _expr_touches_imported(expr: ast.AST | None, state: State, receiver: str | None = None) -> bool:
    if expr is None:
        return False
    if _is_imported_alias_expr(expr, state, receiver):
        return True
    if isinstance(expr, ast.Lambda):
        return False
    return any(_expr_touches_imported(child, state, receiver) for child in ast.iter_child_nodes(expr))


def _collect_target_var_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_var_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_target_var_names(target.value, out)


def _restore_comp_locals(inner: State, outer: State, comp_locals: set[str], *, is_genexp: bool) -> State:
    imp = (inner.imported - comp_locals) | (outer.imported & comp_locals)
    dfn_base = outer.defined if is_genexp else inner.defined
    dfn = ((dfn_base - comp_locals) | (outer.defined & comp_locals)) - imp
    return State(
        imported=imp,
        defined=dfn,
        tainted_attrs=inner.tainted_attrs,
        defined_attrs=(outer.defined_attrs if is_genexp else inner.defined_attrs) - inner.tainted_attrs,
        class_members=inner.class_members,
        wildcard_imported=inner.wildcard_imported,
    )


def _eval_expr(
    expr: ast.AST | None,
    state: State,
    receiver: str | None,
    alias_memo: dict[int, bool],
    seq_memo: dict[int, bool],
) -> tuple[State, list[State]]:
    """Evaluate expression side-effects (walrus :=) in Python order and memoize sub-expression taint."""
    if expr is None:
        return state, []
    obs: list[State] = []
    cur = state

    if isinstance(expr, ast.Lambda):
        for d in expr.args.defaults + [x for x in expr.args.kw_defaults if x is not None]:
            cur, d_obs = _eval_expr(d, cur, receiver, alias_memo, seq_memo)
            obs.extend(d_obs)
    elif isinstance(expr, ast.NamedExpr):
        cur, v_obs = _eval_expr(expr.value, cur, receiver, alias_memo, seq_memo)
        obs.extend(v_obs)
        val_alias = _is_imported_alias_expr(expr.value, cur, receiver, alias_memo)
        val_seq = _sequence_may_contain_imported(expr.value, cur, receiver, alias_memo, seq_memo)
        if isinstance(expr.target, ast.Name):
            cur = _bind_var(cur, expr.target.id, tainted=val_alias)
            obs.append(cur)
        alias_memo[id(expr)] = val_alias
        seq_memo[id(expr)] = val_seq
        return cur, obs
    elif isinstance(expr, ast.IfExp):
        s_test, o_test = _eval_expr(expr.test, cur, receiver, alias_memo, seq_memo)
        obs.extend(o_test)
        s_body, o_body = _eval_expr(expr.body, s_test, receiver, alias_memo, seq_memo)
        s_else, o_else = _eval_expr(expr.orelse, s_test, receiver, alias_memo, seq_memo)
        obs.extend(o_body)
        obs.extend(o_else)
        cur = _join([s_body, s_else])
    elif isinstance(expr, ast.BoolOp):
        cur, o0 = _eval_expr(expr.values[0], cur, receiver, alias_memo, seq_memo)
        obs.extend(o0)
        for v in expr.values[1:]:
            sv, ov = _eval_expr(v, cur, receiver, alias_memo, seq_memo)
            obs.extend(ov)
            cur = _join([cur, sv])
    elif isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        is_genexp = isinstance(expr, ast.GeneratorExp)
        if expr.generators:
            comp_locals: set[str] = set()
            for gen in expr.generators:
                _collect_target_var_names(gen.target, comp_locals)
            cur, o_iter = _eval_expr(expr.generators[0].iter, cur, receiver, alias_memo, seq_memo)
            obs.extend(o_iter)
            first_tainted = _expr_touches_imported(expr.generators[0].iter, cur, receiver)
            inner, b0_obs = _bind_arbitrary_target(expr.generators[0].target, tainted=first_tainted, state=cur, receiver=None)
            for cond in expr.generators[0].ifs:
                inner, oc = _eval_expr(cond, inner, receiver, alias_memo, seq_memo)
                obs.extend(oc)
            for gen in expr.generators[1:]:
                inner, og = _eval_expr(gen.iter, inner, receiver, alias_memo, seq_memo)
                obs.extend(og)
                g_tainted = _expr_touches_imported(gen.iter, inner, receiver)
                inner, _ = _bind_arbitrary_target(gen.target, tainted=g_tainted, state=inner, receiver=None)
                for cond in gen.ifs:
                    inner, oc = _eval_expr(cond, inner, receiver, alias_memo, seq_memo)
                    obs.extend(oc)
            if isinstance(expr, ast.DictComp):
                inner, ok = _eval_expr(expr.key, inner, receiver, alias_memo, seq_memo)
                obs.extend(ok)
                inner, ov = _eval_expr(expr.value, inner, receiver, alias_memo, seq_memo)
                obs.extend(ov)
            else:
                inner, oe = _eval_expr(expr.elt, inner, receiver, alias_memo, seq_memo)
                obs.extend(oe)
            projected = _restore_comp_locals(inner, cur, comp_locals, is_genexp=is_genexp)
            obs.append(projected)
            cur = _join([cur, projected])
    else:
        for child in ast.iter_child_nodes(expr):
            if isinstance(getattr(child, "ctx", None), (ast.Store, ast.Del)):
                continue
            cur, c_obs = _eval_expr(child, cur, receiver, alias_memo, seq_memo)
            obs.extend(c_obs)

    alias_memo[id(expr)] = _is_imported_alias_expr(expr, cur, receiver, alias_memo)
    seq_memo[id(expr)] = _sequence_may_contain_imported(expr, cur, receiver, alias_memo, seq_memo)
    return cur, obs


def _bind_arbitrary_target(target: ast.AST, *, tainted: bool, state: State, receiver: str | None) -> tuple[State, list[State]]:
    """Bind all variables / self-attrs in target to a uniform tainted flag, emitting intermediate states."""
    obs: list[State] = []
    cur = state
    if isinstance(target, ast.Name):
        cur = _bind_var(cur, target.id, tainted=tainted)
        obs.append(cur)
    elif (
        receiver is not None
        and isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == receiver
    ):
        cur = _bind_attr(cur, target.attr, tainted=tainted)
        obs.append(cur)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            cur, e_obs = _bind_arbitrary_target(elt, tainted=tainted, state=cur, receiver=receiver)
            obs.extend(e_obs)
    elif isinstance(target, ast.Starred):
        cur, e_obs = _bind_arbitrary_target(target.value, tainted=tainted, state=cur, receiver=receiver)
        obs.extend(e_obs)
    elif isinstance(target, (ast.Attribute, ast.Subscript)):
        a_memo: dict[int, bool] = {}
        s_memo: dict[int, bool] = {}
        cur, sub_obs = _eval_expr(target.value, cur, receiver, a_memo, s_memo)
        obs.extend(sub_obs)
        if isinstance(target, ast.Subscript):
            cur, sl_obs = _eval_expr(target.slice, cur, receiver, a_memo, s_memo)
            obs.extend(sl_obs)
    return cur, obs


def _bind_target_expr(
    target: ast.AST,
    value: ast.AST | None,
    rhs_state: State,
    bind_state: State,
    receiver: str | None,
    alias_memo: dict[int, bool],
    seq_memo: dict[int, bool],
) -> tuple[State, list[State]]:
    """Bind target in bind_state against value evaluated in rhs_state, recording intermediate states."""
    if isinstance(target, (ast.Tuple, ast.List)):
        has_star = any(isinstance(e, ast.Starred) for e in target.elts)
        if (
            not has_star
            and isinstance(value, (ast.Tuple, ast.List))
            and not any(isinstance(e, ast.Starred) for e in value.elts)
            and len(target.elts) == len(value.elts)
        ):
            cur = bind_state
            obs: list[State] = []
            for t_elt, v_elt in zip(target.elts, value.elts):
                cur, e_obs = _bind_target_expr(t_elt, v_elt, rhs_state, cur, receiver, alias_memo, seq_memo)
                obs.extend(e_obs)
            return cur, obs
        rhs_tainted = _sequence_may_contain_imported(
            value, rhs_state, receiver, alias_memo, seq_memo
        ) or _expr_touches_imported(value, rhs_state, receiver)
        return _bind_arbitrary_target(target, tainted=rhs_tainted, state=bind_state, receiver=receiver)

    rhs_tainted = _is_imported_alias_expr(value, rhs_state, receiver, alias_memo)
    return _bind_arbitrary_target(target, tainted=rhs_tainted, state=bind_state, receiver=receiver)


def _delete_target(target: ast.AST, state: State, receiver: str | None) -> tuple[State, list[State]]:
    obs: list[State] = []
    cur = state
    if isinstance(target, ast.Name):
        cur = _delete_var(cur, target.id)
        obs.append(cur)
    elif (
        receiver is not None
        and isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == receiver
    ):
        cur = _delete_attr(cur, target.attr)
        obs.append(cur)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            cur, e_obs = _delete_target(elt, cur, receiver)
            obs.extend(e_obs)
    return cur, obs


def _bind_match_pattern(
    pattern: ast.pattern,
    subject: ast.AST | None,
    *,
    fallback_tainted: bool,
    state: State,
    receiver: str | None,
    alias_memo: dict[int, bool],
) -> State:
    cur = state
    if isinstance(pattern, ast.MatchAs):
        if pattern.pattern is not None:
            cur = _bind_match_pattern(
                pattern.pattern,
                subject,
                fallback_tainted=fallback_tainted,
                state=cur,
                receiver=receiver,
                alias_memo=alias_memo,
            )
        if pattern.name is not None:
            tainted = (
                _is_imported_alias_expr(subject, cur, receiver, alias_memo)
                if subject is not None
                else fallback_tainted
            )
            cur = _bind_var(cur, pattern.name, tainted=tainted)
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name is not None:
            cur = _bind_var(cur, pattern.name, tainted=fallback_tainted)
    elif isinstance(pattern, ast.MatchSequence):
        if (
            isinstance(subject, (ast.Tuple, ast.List))
            and not any(isinstance(p, ast.MatchStar) for p in pattern.patterns)
            and not any(isinstance(e, ast.Starred) for e in subject.elts)
            and len(pattern.patterns) == len(subject.elts)
        ):
            for p_elt, s_elt in zip(pattern.patterns, subject.elts):
                cur = _bind_match_pattern(
                    p_elt,
                    s_elt,
                    fallback_tainted=_expr_touches_imported(s_elt, cur, receiver),
                    state=cur,
                    receiver=receiver,
                    alias_memo=alias_memo,
                )
        else:
            for p_elt in pattern.patterns:
                cur = _bind_match_pattern(
                    p_elt,
                    None,
                    fallback_tainted=fallback_tainted,
                    state=cur,
                    receiver=receiver,
                    alias_memo=alias_memo,
                )
    elif isinstance(pattern, ast.MatchMapping):
        for p_elt in pattern.patterns:
            cur = _bind_match_pattern(
                p_elt,
                None,
                fallback_tainted=fallback_tainted,
                state=cur,
                receiver=receiver,
                alias_memo=alias_memo,
            )
        if pattern.rest is not None:
            cur = _bind_var(cur, pattern.rest, tainted=fallback_tainted)
    elif isinstance(pattern, ast.MatchClass):
        for p_elt in list(pattern.patterns) + list(pattern.kwd_patterns):
            cur = _bind_match_pattern(
                p_elt,
                None,
                fallback_tainted=fallback_tainted,
                state=cur,
                receiver=receiver,
                alias_memo=alias_memo,
            )
    elif isinstance(pattern, ast.MatchOr):
        cur = _join(
            _bind_match_pattern(
                alt,
                subject,
                fallback_tainted=fallback_tainted,
                state=state,
                receiver=receiver,
                alias_memo=alias_memo,
            )
            for alt in pattern.patterns
        )
    return cur


@dataclass(frozen=True)
class _ScopeCtx:
    in_class: bool
    receiver: str | None
    global_taints: set[str]
    late_module_imports: frozenset[str] = frozenset()
    late_module_wildcard: bool = False


def _scan_function_global_taints(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    outer_state: State,
    late_module_imports: frozenset[str] = frozenset(),
    late_module_wildcard: bool = False,
) -> set[str]:
    global_names = {
        name
        for node in ast.walk(fn)
        if isinstance(node, ast.Global)
        for name in node.names
    }
    if not global_names:
        return set()
    fn_entry = State(
        imported=outer_state.imported | late_module_imports,
        wildcard_imported=outer_state.wildcard_imported or late_module_wildcard,
    )
    nested_taints: set[str] = set()
    fn_ctx = _ScopeCtx(
        in_class=False,
        receiver=None,
        global_taints=nested_taints,
        late_module_imports=late_module_imports,
        late_module_wildcard=late_module_wildcard,
    )
    fn_res = _exec_stmts(fn.body, fn_entry, fn_ctx)
    all_states = list(fn_res.observed) + list(fn_res.returns) + ([fn_res.normal] if fn_res.normal is not None else [])
    tainted_globals: set[str] = set(nested_taints)
    for s in all_states:
        tainted_globals.update(global_names & s.imported)
        if s.wildcard_imported:
            tainted_globals.update(global_names - s.defined)
    return tainted_globals


def _scan_method_self_attrs(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    outer_state: State,
    ctx: _ScopeCtx,
) -> set[str]:
    all_args = list(fn.args.posonlyargs) + list(fn.args.args)
    if not all_args:
        return set()
    receiver = all_args[0].arg
    arg_names = {a.arg for a in all_args}
    if fn.args.vararg is not None:
        arg_names.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        arg_names.add(fn.args.kwarg.arg)
    arg_names.update(a.arg for a in fn.args.kwonlyargs)
    method_entry = State(
        imported=(outer_state.imported | ctx.late_module_imports) - arg_names,
        defined=frozenset(arg_names),
        wildcard_imported=outer_state.wildcard_imported or ctx.late_module_wildcard,
    )
    method_ctx = _ScopeCtx(
        in_class=False,
        receiver=receiver,
        global_taints=ctx.global_taints,
        late_module_imports=ctx.late_module_imports,
        late_module_wildcard=ctx.late_module_wildcard,
    )
    res = _exec_stmts(fn.body, method_entry, method_ctx)
    exits = ([res.normal] if res.normal is not None else []) + list(res.returns)
    if not exits:
        return set()
    return set(_join(exits).defined_attrs)


def _exec_stmt(stmt: ast.stmt, state: State, ctx: _ScopeCtx) -> ExecResult:
    obs: list[State] = [state]
    cur = state
    receiver = ctx.receiver

    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            bound = alias.asname or alias.name.split(".")[0]
            cur = _bind_var(cur, bound, tainted=True)
            obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.ImportFrom):
        for alias in stmt.names:
            if alias.name == "*":
                cur = State(
                    imported=cur.imported,
                    defined=frozenset(),
                    tainted_attrs=cur.tainted_attrs,
                    defined_attrs=cur.defined_attrs,
                    class_members=frozenset(),
                    wildcard_imported=True,
                )
            else:
                bound = alias.asname or alias.name
                cur = _bind_var(cur, bound, tainted=True)
            obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        a_memo: dict[int, bool] = {}
        s_memo: dict[int, bool] = {}
        for dec in stmt.decorator_list:
            cur, d_obs = _eval_expr(dec, cur, receiver, a_memo, s_memo)
            obs.extend(d_obs)
        for d in stmt.args.defaults + [x for x in stmt.args.kw_defaults if x is not None]:
            cur, def_obs = _eval_expr(d, cur, receiver, a_memo, s_memo)
            obs.extend(def_obs)
        ctx.global_taints.update(
            _scan_function_global_taints(
                stmt,
                cur,
                late_module_imports=ctx.late_module_imports,
                late_module_wildcard=ctx.late_module_wildcard,
            )
        )
        method_attrs = _scan_method_self_attrs(stmt, cur, ctx) if (ctx.in_class and receiver is None) else set()
        cur = _bind_var(cur, stmt.name, tainted=False)
        if method_attrs:
            cur = State(
                imported=cur.imported,
                defined=cur.defined,
                tainted_attrs=cur.tainted_attrs,
                defined_attrs=cur.defined_attrs,
                class_members=cur.class_members | frozenset((stmt.name, attr) for attr in method_attrs),
                wildcard_imported=cur.wildcard_imported,
            )
        obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.ClassDef):
        a_memo = {}
        s_memo = {}
        for dec in stmt.decorator_list:
            cur, d_obs = _eval_expr(dec, cur, receiver, a_memo, s_memo)
            obs.extend(d_obs)
        for base in stmt.bases:
            cur, b_obs = _eval_expr(base, cur, receiver, a_memo, s_memo)
            obs.extend(b_obs)
        for kw in stmt.keywords:
            cur, k_obs = _eval_expr(kw.value, cur, receiver, a_memo, s_memo)
            obs.extend(k_obs)
        class_entry = State(imported=cur.imported, wildcard_imported=cur.wildcard_imported)
        class_ctx = _ScopeCtx(
            in_class=True,
            receiver=None,
            global_taints=ctx.global_taints,
            late_module_imports=ctx.late_module_imports,
            late_module_wildcard=ctx.late_module_wildcard,
        )
        class_res = _exec_stmts(stmt.body, class_entry, class_ctx)
        cur = _bind_var(cur, stmt.name, tainted=False)
        if class_res.normal is not None:
            sub_members = {
                m
                for (c, m) in class_res.normal.class_members
                if c in class_res.normal.defined and m not in class_res.normal.imported
            }
            own_members = (class_res.normal.defined | sub_members) - class_res.normal.imported
            cur = State(
                imported=cur.imported,
                defined=cur.defined,
                tainted_attrs=cur.tainted_attrs,
                defined_attrs=cur.defined_attrs,
                class_members=cur.class_members | frozenset((stmt.name, m) for m in own_members),
                wildcard_imported=cur.wildcard_imported,
            )
        obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
        a_memo = {}
        s_memo = {}
        cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo)
        obs.extend(v_obs)
        if isinstance(stmt.name, ast.Name):
            tainted = _is_imported_alias_expr(stmt.value, cur, receiver, a_memo)
            cur = _bind_var(cur, stmt.name.id, tainted=tainted)
            obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Assign):
        a_memo = {}
        s_memo = {}
        cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo)
        obs.extend(v_obs)
        rhs_state = cur
        for t in stmt.targets:
            cur, t_obs = _bind_target_expr(t, stmt.value, rhs_state, cur, receiver, a_memo, s_memo)
            obs.extend(t_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.AnnAssign):
        a_memo = {}
        s_memo = {}
        cur, ann_obs = _eval_expr(stmt.annotation, cur, receiver, a_memo, s_memo)
        obs.extend(ann_obs)
        if stmt.value is not None:
            cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo)
            obs.extend(v_obs)
            rhs_state = cur
            cur, t_obs = _bind_target_expr(stmt.target, stmt.value, rhs_state, cur, receiver, a_memo, s_memo)
            obs.extend(t_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.AugAssign):
        a_memo = {}
        s_memo = {}
        cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo)
        obs.extend(v_obs)
        if _is_imported_alias_expr(stmt.value, cur, receiver, a_memo):
            cur, t_obs = _bind_arbitrary_target(stmt.target, tainted=True, state=cur, receiver=receiver)
            obs.extend(t_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Delete):
        for t in stmt.targets:
            cur, d_obs = _delete_target(t, cur, receiver)
            obs.extend(d_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Expr):
        a_memo = {}
        s_memo = {}
        cur, e_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo)
        obs.extend(e_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Return):
        if stmt.value is not None:
            cur, r_obs = _eval_expr(stmt.value, cur, receiver, {}, {})
            obs.extend(r_obs)
        return ExecResult(normal=None, returns=(cur,), observed=tuple(obs))

    if isinstance(stmt, ast.Break):
        return ExecResult(normal=None, breaks=(cur,), observed=tuple(obs))

    if isinstance(stmt, ast.Continue):
        return ExecResult(normal=None, continues=(cur,), observed=tuple(obs))

    if isinstance(stmt, ast.Raise):
        if stmt.exc is not None:
            cur, e_obs = _eval_expr(stmt.exc, cur, receiver, {}, {})
            obs.extend(e_obs)
        if stmt.cause is not None:
            cur, c_obs = _eval_expr(stmt.cause, cur, receiver, {}, {})
            obs.extend(c_obs)
        return ExecResult(normal=None, observed=tuple(obs))

    if isinstance(stmt, ast.Assert):
        cur, t_obs = _eval_expr(stmt.test, cur, receiver, {}, {})
        obs.extend(t_obs)
        if stmt.msg is not None:
            s_msg, m_obs = _eval_expr(stmt.msg, cur, receiver, {}, {})
            obs.extend(m_obs)
            cur = _join([cur, s_msg])
        if isinstance(stmt.test, ast.Constant) and not bool(stmt.test.value):
            return ExecResult(normal=None, observed=tuple(obs))
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.If):
        cur, t_obs = _eval_expr(stmt.test, cur, receiver, {}, {})
        obs.extend(t_obs)
        if isinstance(stmt.test, ast.Constant):
            chosen = stmt.body if bool(stmt.test.value) else stmt.orelse
            r = _exec_stmts(chosen, cur, ctx)
            return ExecResult(
                normal=r.normal,
                breaks=r.breaks,
                continues=r.continues,
                returns=r.returns,
                observed=tuple(obs) + r.observed,
            )
        r1 = _exec_stmts(stmt.body, cur, ctx)
        r2 = _exec_stmts(stmt.orelse, cur, ctx)
        normals = [r.normal for r in (r1, r2) if r.normal is not None]
        return ExecResult(
            normal=_join(normals) if normals else None,
            breaks=r1.breaks + r2.breaks,
            continues=r1.continues + r2.continues,
            returns=r1.returns + r2.returns,
            observed=tuple(obs) + r1.observed + r2.observed,
        )

    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        cur, i_obs = _eval_expr(stmt.iter, cur, receiver, {}, {})
        obs.extend(i_obs)
        iter_tainted = _expr_touches_imported(stmt.iter, cur, receiver)
        head = cur
        loop_obs: list[State] = list(obs)
        while True:
            body_entry, bind_obs = _bind_arbitrary_target(stmt.target, tainted=iter_tainted, state=head, receiver=receiver)
            loop_obs.extend(bind_obs)
            body_res = _exec_stmts(stmt.body, body_entry, ctx)
            loop_obs.extend(body_res.observed)
            back_edges = [head] + ([body_res.normal] if body_res.normal is not None else []) + list(body_res.continues)
            new_head = _join(back_edges)
            if new_head == head:
                break
            head = new_head
        else_res = _exec_stmts(stmt.orelse, head, ctx)
        loop_obs.extend(else_res.observed)
        exits = ([else_res.normal] if else_res.normal is not None else []) + list(body_res.breaks)
        return ExecResult(
            normal=_join(exits) if exits else None,
            breaks=else_res.breaks,
            continues=else_res.continues,
            returns=body_res.returns + else_res.returns,
            observed=tuple(loop_obs),
        )

    if isinstance(stmt, ast.While):
        if isinstance(stmt.test, ast.Constant) and not bool(stmt.test.value):
            else_res = _exec_stmts(stmt.orelse, cur, ctx)
            return ExecResult(
                normal=else_res.normal,
                breaks=else_res.breaks,
                continues=else_res.continues,
                returns=else_res.returns,
                observed=tuple(obs) + else_res.observed,
            )
        always_true = isinstance(stmt.test, ast.Constant) and bool(stmt.test.value)
        head = cur
        loop_obs = list(obs)
        while True:
            test_state, t_obs = _eval_expr(stmt.test, head, receiver, {}, {})
            loop_obs.extend(t_obs)
            body_res = _exec_stmts(stmt.body, test_state, ctx)
            loop_obs.extend(body_res.observed)
            back_edges = [head] + ([body_res.normal] if body_res.normal is not None else []) + list(body_res.continues)
            new_head = _join(back_edges)
            if new_head == head:
                break
            head = new_head
        if always_true:
            exits = list(body_res.breaks)
            return ExecResult(
                normal=_join(exits) if exits else None,
                breaks=(),
                continues=(),
                returns=body_res.returns,
                observed=tuple(loop_obs),
            )
        else_res = _exec_stmts(stmt.orelse, test_state, ctx)
        loop_obs.extend(else_res.observed)
        exits = ([else_res.normal] if else_res.normal is not None else []) + list(body_res.breaks)
        return ExecResult(
            normal=_join(exits) if exits else None,
            breaks=else_res.breaks,
            continues=else_res.continues,
            returns=body_res.returns + else_res.returns,
            observed=tuple(loop_obs),
        )

    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            cur, c_obs = _eval_expr(item.context_expr, cur, receiver, {}, {})
            obs.extend(c_obs)
            if item.optional_vars is not None:
                cm_tainted = _expr_touches_imported(item.context_expr, cur, receiver)
                cur, b_obs = _bind_arbitrary_target(item.optional_vars, tainted=cm_tainted, state=cur, receiver=receiver)
                obs.extend(b_obs)
        body_res = _exec_stmts(stmt.body, cur, ctx)
        # Context managers (e.g. contextlib.suppress) may suppress exceptions raised anywhere in body.
        suppressed_normals = ([body_res.normal] if body_res.normal is not None else []) + list(body_res.observed)
        return ExecResult(
            normal=_join(suppressed_normals) if suppressed_normals else None,
            breaks=body_res.breaks,
            continues=body_res.continues,
            returns=body_res.returns,
            observed=tuple(obs) + body_res.observed,
        )

    if isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
        body_res = _exec_stmts(stmt.body, cur, ctx)
        pre_normals: list[State] = []
        pre_breaks: list[State] = list(body_res.breaks)
        pre_continues: list[State] = list(body_res.continues)
        pre_returns: list[State] = list(body_res.returns)
        pre_observed: list[State] = list(obs) + list(body_res.observed)

        if body_res.normal is not None:
            if stmt.orelse:
                else_res = _exec_stmts(stmt.orelse, body_res.normal, ctx)
                if else_res.normal is not None:
                    pre_normals.append(else_res.normal)
                pre_breaks.extend(else_res.breaks)
                pre_continues.extend(else_res.continues)
                pre_returns.extend(else_res.returns)
                pre_observed.extend(else_res.observed)
            else:
                pre_normals.append(body_res.normal)

        if stmt.handlers:
            handler_base = _join((cur,) + body_res.observed)
            for h in stmt.handlers:
                h_cur = handler_base
                if h.type is not None:
                    h_cur, ht_obs = _eval_expr(h.type, h_cur, receiver, {}, {})
                    pre_observed.extend(ht_obs)
                if h.name:
                    h_cur = _delete_var(h_cur, h.name)
                h_res = _exec_stmts(h.body, h_cur, ctx)
                if h.name:
                    if h_res.normal is not None:
                        pre_normals.append(_delete_var(h_res.normal, h.name))
                    pre_breaks.extend(_delete_var(s, h.name) for s in h_res.breaks)
                    pre_continues.extend(_delete_var(s, h.name) for s in h_res.continues)
                    pre_returns.extend(_delete_var(s, h.name) for s in h_res.returns)
                    pre_observed.extend(_delete_var(s, h.name) for s in h_res.observed)
                else:
                    if h_res.normal is not None:
                        pre_normals.append(h_res.normal)
                    pre_breaks.extend(h_res.breaks)
                    pre_continues.extend(h_res.continues)
                    pre_returns.extend(h_res.returns)
                    pre_observed.extend(h_res.observed)

        if not stmt.finalbody:
            return ExecResult(
                normal=_join(pre_normals) if pre_normals else None,
                breaks=tuple(pre_breaks),
                continues=tuple(pre_continues),
                returns=tuple(pre_returns),
                observed=tuple(pre_observed),
            )

        out_normals: list[State] = []
        out_breaks: list[State] = []
        out_continues: list[State] = []
        out_returns: list[State] = []
        out_observed: list[State] = list(pre_observed)

        if pre_normals:
            fn_norm = _exec_stmts(stmt.finalbody, _join(pre_normals), ctx)
            if fn_norm.normal is not None:
                out_normals.append(fn_norm.normal)
            out_breaks.extend(fn_norm.breaks)
            out_continues.extend(fn_norm.continues)
            out_returns.extend(fn_norm.returns)
            out_observed.extend(fn_norm.observed)

        if pre_breaks:
            fn_brk = _exec_stmts(stmt.finalbody, _join(pre_breaks), ctx)
            if fn_brk.normal is not None:
                out_breaks.append(fn_brk.normal)
            out_breaks.extend(fn_brk.breaks)
            out_continues.extend(fn_brk.continues)
            out_returns.extend(fn_brk.returns)
            out_observed.extend(fn_brk.observed)

        if pre_continues:
            fn_cnt = _exec_stmts(stmt.finalbody, _join(pre_continues), ctx)
            if fn_cnt.normal is not None:
                out_continues.append(fn_cnt.normal)
            out_breaks.extend(fn_cnt.breaks)
            out_continues.extend(fn_cnt.continues)
            out_returns.extend(fn_cnt.returns)
            out_observed.extend(fn_cnt.observed)

        if pre_returns:
            fn_ret = _exec_stmts(stmt.finalbody, _join(pre_returns), ctx)
            if fn_ret.normal is not None:
                out_returns.append(fn_ret.normal)
            out_breaks.extend(fn_ret.breaks)
            out_continues.extend(fn_ret.continues)
            out_returns.extend(fn_ret.returns)
            out_observed.extend(fn_ret.observed)

        if pre_observed:
            fn_obs = _exec_stmts(stmt.finalbody, _join(pre_observed), ctx)
            # break/continue/return inside finally swallows an in-flight exception in Python.
            out_breaks.extend(fn_obs.breaks)
            out_continues.extend(fn_obs.continues)
            out_returns.extend(fn_obs.returns)
            out_observed.extend(fn_obs.observed)
            if fn_obs.normal is not None:
                out_observed.append(fn_obs.normal)

        return ExecResult(
            normal=_join(out_normals) if out_normals else None,
            breaks=tuple(out_breaks),
            continues=tuple(out_continues),
            returns=tuple(out_returns),
            observed=tuple(out_observed),
        )

    if hasattr(ast, "Match") and isinstance(stmt, ast.Match):
        a_memo = {}
        s_memo = {}
        cur, sub_obs = _eval_expr(stmt.subject, cur, receiver, a_memo, s_memo)
        obs.extend(sub_obs)
        subj_tainted = _expr_touches_imported(stmt.subject, cur, receiver)
        fallthrough: State | None = cur
        case_normals: list[State] = []
        case_breaks: list[State] = []
        case_continues: list[State] = []
        case_returns: list[State] = []
        case_obs: list[State] = list(obs)

        for case in stmt.cases:
            if fallthrough is None:
                break
            matched = _bind_match_pattern(
                case.pattern,
                stmt.subject,
                fallback_tainted=subj_tainted,
                state=fallthrough,
                receiver=receiver,
                alias_memo=a_memo,
            )
            case_obs.append(matched)
            is_wildcard = isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None
            if case.guard is not None:
                guarded, g_obs = _eval_expr(case.guard, matched, receiver, {}, {})
                case_obs.extend(g_obs)
                c_res = _exec_stmts(case.body, guarded, ctx)
                fallthrough = guarded if is_wildcard else _join([fallthrough, guarded])
            else:
                c_res = _exec_stmts(case.body, matched, ctx)
                fallthrough = None if is_wildcard else fallthrough
            if c_res.normal is not None:
                case_normals.append(c_res.normal)
            case_breaks.extend(c_res.breaks)
            case_continues.extend(c_res.continues)
            case_returns.extend(c_res.returns)
            case_obs.extend(c_res.observed)

        if fallthrough is not None:
            case_normals.append(fallthrough)
        return ExecResult(
            normal=_join(case_normals) if case_normals else None,
            breaks=tuple(case_breaks),
            continues=tuple(case_continues),
            returns=tuple(case_returns),
            observed=tuple(case_obs),
        )

    return ExecResult(normal=cur, observed=tuple(obs))


def _exec_stmts(stmts: list[ast.stmt], entry: State, ctx: _ScopeCtx) -> ExecResult:
    cur: State | None = entry
    breaks: list[State] = []
    continues: list[State] = []
    returns: list[State] = []
    observed: list[State] = [entry]
    for stmt in stmts:
        if cur is None:
            break
        res = _exec_stmt(stmt, cur, ctx)
        breaks.extend(res.breaks)
        continues.extend(res.continues)
        returns.extend(res.returns)
        observed.extend(res.observed)
        cur = res.normal
        if cur is not None:
            observed.append(cur)
    return ExecResult(
        normal=cur,
        breaks=tuple(breaks),
        continues=tuple(continues),
        returns=tuple(returns),
        observed=tuple(observed),
    )


def defined_python_symbols(file_path: Path) -> set[str]:
    """Names operatively defined in module/class scope or self/cls attrs, excluding imports and alias pass-throughs."""
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    global_taints: set[str] = set()
    res = _exec_stmts(tree.body, State(), _ScopeCtx(in_class=False, receiver=None, global_taints=global_taints))
    if res.normal is None:
        return set()

    global_fns = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(isinstance(sub, ast.Global) for sub in ast.walk(node))
    ]
    all_mod_imp = frozenset().union(*(s.imported for s in res.observed))
    all_mod_wild = any(s.wildcard_imported for s in res.observed)
    while global_fns:
        base_state = State(imported=all_mod_imp | frozenset(global_taints), wildcard_imported=all_mod_wild)
        added: set[str] = set()
        for fn in global_fns:
            added.update(_scan_function_global_taints(fn, base_state))
        if added.issubset(global_taints):
            break
        global_taints.update(added)

    late_imp = all_mod_imp | res.normal.imported | frozenset(global_taints)
    late_wild = all_mod_wild or res.normal.wildcard_imported
    if late_imp or late_wild:
        pass2_ctx = _ScopeCtx(
            in_class=False,
            receiver=None,
            global_taints=global_taints,
            late_module_imports=late_imp,
            late_module_wildcard=late_wild,
        )
        res = _exec_stmts(tree.body, State(), pass2_ctx)
        if res.normal is None:
            return set()

    live_class_syms = {
        m
        for (c, m) in res.normal.class_members
        if c in res.normal.defined and m not in res.normal.imported and m not in global_taints
    }
    return set((res.normal.defined | live_class_syms) - res.normal.imported - global_taints)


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
