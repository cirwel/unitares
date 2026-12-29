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
    tainted_containers: frozenset[str] = frozenset()
    defined: frozenset[str] = frozenset()
    tainted_attrs: frozenset[str] = frozenset()
    tainted_container_attrs: frozenset[str] = frozenset()
    defined_attrs: frozenset[str] = frozenset()
    var_allocs: frozenset[tuple[str, int]] = frozenset()
    attr_allocs: frozenset[tuple[str, int]] = frozenset()
    linked_allocs: frozenset[tuple[int, int]] = frozenset()
    tainted_allocs: frozenset[int] = frozenset()
    class_members: frozenset[tuple[str, str]] = frozenset()
    wildcard_imported: bool = False


@dataclass(frozen=True)
class ExecResult:
    normal: State | None
    breaks: tuple[State, ...] = ()
    continues: tuple[State, ...] = ()
    returns: tuple[State, ...] = ()
    observed: tuple[State, ...] = ()


def _propagate_tainted_allocs(
    seeds: Iterable[int],
    linked: frozenset[tuple[int, int]],
    existing: frozenset[int] = frozenset(),
) -> frozenset[int]:
    tainted = set(existing)
    queue = [aid for aid in seeds if aid not in tainted]
    if not queue:
        return existing
    tainted.update(queue)
    while queue:
        cur_id = queue.pop()
        for p_id, c_id in linked:
            if p_id == cur_id and c_id not in tainted:
                tainted.add(c_id)
                queue.append(c_id)
    return frozenset(tainted)


def _join(states: Iterable[State]) -> State:
    items = list(states)
    if not items:
        return State()
    if len(items) == 1:
        s = items[0]
        dfn_single = s.defined - s.imported
        return State(
            imported=s.imported,
            tainted_containers=s.tainted_containers,
            defined=dfn_single,
            tainted_attrs=s.tainted_attrs,
            tainted_container_attrs=s.tainted_container_attrs,
            defined_attrs=s.defined_attrs - s.tainted_attrs,
            var_allocs=s.var_allocs,
            attr_allocs=s.attr_allocs,
            linked_allocs=s.linked_allocs,
            tainted_allocs=s.tainted_allocs,
            class_members=frozenset((c, m) for (c, m) in s.class_members if c in dfn_single),
            wildcard_imported=s.wildcard_imported,
        )
    imp = frozenset().union(*(s.imported for s in items))
    t_cont = frozenset().union(*(s.tainted_containers for s in items))
    dfn = frozenset().union(*(s.defined for s in items)) - imp
    for s in items:
        if s.wildcard_imported:
            dfn &= s.defined
    t_attr = frozenset().union(*(s.tainted_attrs for s in items))
    tc_attr = frozenset().union(*(s.tainted_container_attrs for s in items))
    d_attr = frozenset().union(*(s.defined_attrs for s in items)) - t_attr
    v_alloc = frozenset().union(*(s.var_allocs for s in items))
    a_alloc = frozenset().union(*(s.attr_allocs for s in items))
    l_alloc = frozenset().union(*(s.linked_allocs for s in items))
    raw_t_alloc = frozenset().union(*(s.tainted_allocs for s in items))
    t_alloc = _propagate_tainted_allocs(raw_t_alloc, l_alloc)
    c_mem = frozenset(
        (c, m)
        for s in items
        for (c, m) in s.class_members
        if c in dfn and m not in imp
    )
    wild = any(s.wildcard_imported for s in items)
    return State(
        imported=imp,
        tainted_containers=t_cont,
        defined=dfn,
        tainted_attrs=t_attr,
        tainted_container_attrs=tc_attr,
        defined_attrs=d_attr,
        var_allocs=v_alloc,
        attr_allocs=a_alloc,
        linked_allocs=l_alloc,
        tainted_allocs=t_alloc,
        class_members=c_mem,
        wildcard_imported=wild,
    )


def _strip_class_owner(members: frozenset[tuple[str, str]], owner: str) -> frozenset[tuple[str, str]]:
    if not members:
        return members
    return frozenset((c, m) for (c, m) in members if c != owner)


def _var_alloc_ids(state: State, name: str) -> frozenset[int]:
    return frozenset(aid for (v, aid) in state.var_allocs if v == name)


def _attr_alloc_ids(state: State, attr: str) -> frozenset[int]:
    return frozenset(aid for (a, aid) in state.attr_allocs if a == attr)


def _taint_allocs(state: State, allocs: Iterable[int]) -> State:
    next_tainted = _propagate_tainted_allocs(allocs, state.linked_allocs, state.tainted_allocs)
    if next_tainted == state.tainted_allocs:
        return state
    return State(
        imported=state.imported,
        tainted_containers=state.tainted_containers,
        defined=state.defined,
        tainted_attrs=state.tainted_attrs,
        tainted_container_attrs=state.tainted_container_attrs,
        defined_attrs=state.defined_attrs,
        var_allocs=state.var_allocs,
        attr_allocs=state.attr_allocs,
        linked_allocs=state.linked_allocs,
        tainted_allocs=next_tainted,
        class_members=state.class_members,
        wildcard_imported=state.wildcard_imported,
    )


def _link_allocs(state: State, parents: Iterable[int], children: Iterable[int]) -> State:
    p_set = set(parents)
    c_set = set(children)
    if not p_set or not c_set:
        return state
    pairs = {(p, c) for p in p_set for c in c_set if p != c} | {(c, p) for p in p_set for c in c_set if p != c}
    added = frozenset(pairs) - state.linked_allocs
    if not added:
        return state
    next_linked = state.linked_allocs | added
    next_tainted = _propagate_tainted_allocs(state.tainted_allocs, next_linked)
    return State(
        imported=state.imported,
        tainted_containers=state.tainted_containers,
        defined=state.defined,
        tainted_attrs=state.tainted_attrs,
        tainted_container_attrs=state.tainted_container_attrs,
        defined_attrs=state.defined_attrs,
        var_allocs=state.var_allocs,
        attr_allocs=state.attr_allocs,
        linked_allocs=next_linked,
        tainted_allocs=next_tainted,
        class_members=state.class_members,
        wildcard_imported=state.wildcard_imported,
    )


def _bind_var(
    state: State,
    name: str,
    *,
    tainted: bool,
    carrier: bool = False,
    allocs: frozenset[int] = frozenset(),
) -> State:
    cleaned_members = _strip_class_owner(state.class_members, name)
    next_containers = (state.tainted_containers | {name}) if carrier else (state.tainted_containers - {name})
    next_v_allocs = frozenset((v, aid) for (v, aid) in state.var_allocs if v != name) | frozenset(
        (name, aid) for aid in allocs
    )
    if tainted:
        return State(
            imported=state.imported | {name},
            tainted_containers=next_containers,
            defined=state.defined - {name},
            tainted_attrs=state.tainted_attrs,
            tainted_container_attrs=state.tainted_container_attrs,
            defined_attrs=state.defined_attrs,
            var_allocs=next_v_allocs,
            attr_allocs=state.attr_allocs,
            linked_allocs=state.linked_allocs,
            tainted_allocs=state.tainted_allocs,
            class_members=cleaned_members,
            wildcard_imported=state.wildcard_imported,
        )
    return State(
        imported=state.imported - {name},
        tainted_containers=next_containers,
        defined=state.defined | {name},
        tainted_attrs=state.tainted_attrs,
        tainted_container_attrs=state.tainted_container_attrs,
        defined_attrs=state.defined_attrs,
        var_allocs=next_v_allocs,
        attr_allocs=state.attr_allocs,
        linked_allocs=state.linked_allocs,
        tainted_allocs=state.tainted_allocs,
        class_members=cleaned_members,
        wildcard_imported=state.wildcard_imported,
    )


def _taint_carrier_var(state: State, name: str, receiver: str | None = None) -> State:
    if receiver is not None and name == receiver:
        return state
    s = _taint_allocs(state, _var_alloc_ids(state, name))
    return State(
        imported=s.imported,
        tainted_containers=s.tainted_containers | {name},
        defined=s.defined,
        tainted_attrs=s.tainted_attrs,
        tainted_container_attrs=s.tainted_container_attrs,
        defined_attrs=s.defined_attrs,
        var_allocs=s.var_allocs,
        attr_allocs=s.attr_allocs,
        linked_allocs=s.linked_allocs,
        tainted_allocs=s.tainted_allocs,
        class_members=s.class_members,
        wildcard_imported=s.wildcard_imported,
    )


def _bind_attr(
    state: State,
    attr: str,
    *,
    tainted: bool,
    carrier: bool = False,
    allocs: frozenset[int] = frozenset(),
) -> State:
    next_c_attrs = (
        (state.tainted_container_attrs | {attr})
        if carrier
        else (state.tainted_container_attrs - {attr})
    )
    next_a_allocs = frozenset((a, aid) for (a, aid) in state.attr_allocs if a != attr) | frozenset(
        (attr, aid) for aid in allocs
    )
    if tainted:
        return State(
            imported=state.imported,
            tainted_containers=state.tainted_containers,
            defined=state.defined,
            tainted_attrs=state.tainted_attrs | {attr},
            tainted_container_attrs=next_c_attrs,
            defined_attrs=state.defined_attrs - {attr},
            var_allocs=state.var_allocs,
            attr_allocs=next_a_allocs,
            linked_allocs=state.linked_allocs,
            tainted_allocs=state.tainted_allocs,
            class_members=state.class_members,
            wildcard_imported=state.wildcard_imported,
        )
    return State(
        imported=state.imported,
        tainted_containers=state.tainted_containers,
        defined=state.defined,
        tainted_attrs=state.tainted_attrs - {attr},
        tainted_container_attrs=next_c_attrs,
        defined_attrs=state.defined_attrs | {attr},
        var_allocs=state.var_allocs,
        attr_allocs=next_a_allocs,
        linked_allocs=state.linked_allocs,
        tainted_allocs=state.tainted_allocs,
        class_members=state.class_members,
        wildcard_imported=state.wildcard_imported,
    )


def _taint_carrier_attr(state: State, attr: str) -> State:
    s = _taint_allocs(state, _attr_alloc_ids(state, attr))
    return State(
        imported=s.imported,
        tainted_containers=s.tainted_containers,
        defined=s.defined,
        tainted_attrs=s.tainted_attrs,
        tainted_container_attrs=s.tainted_container_attrs | {attr},
        defined_attrs=s.defined_attrs,
        var_allocs=s.var_allocs,
        attr_allocs=s.attr_allocs,
        linked_allocs=s.linked_allocs,
        tainted_allocs=s.tainted_allocs,
        class_members=s.class_members,
        wildcard_imported=s.wildcard_imported,
    )


def _delete_var(state: State, name: str) -> State:
    return State(
        imported=state.imported - {name},
        tainted_containers=state.tainted_containers - {name},
        defined=state.defined - {name},
        tainted_attrs=state.tainted_attrs,
        tainted_container_attrs=state.tainted_container_attrs,
        defined_attrs=state.defined_attrs,
        var_allocs=frozenset((v, aid) for (v, aid) in state.var_allocs if v != name),
        attr_allocs=state.attr_allocs,
        linked_allocs=state.linked_allocs,
        tainted_allocs=state.tainted_allocs,
        class_members=_strip_class_owner(state.class_members, name),
        wildcard_imported=state.wildcard_imported,
    )


def _delete_attr(state: State, attr: str) -> State:
    return State(
        imported=state.imported,
        tainted_containers=state.tainted_containers,
        defined=state.defined,
        tainted_attrs=state.tainted_attrs - {attr},
        tainted_container_attrs=state.tainted_container_attrs - {attr},
        defined_attrs=state.defined_attrs - {attr},
        var_allocs=state.var_allocs,
        attr_allocs=frozenset((a, aid) for (a, aid) in state.attr_allocs if a != attr),
        linked_allocs=state.linked_allocs,
        tainted_allocs=state.tainted_allocs,
        class_members=state.class_members,
        wildcard_imported=state.wildcard_imported,
    )


def _expr_allocs(expr: ast.AST | None, state: State, receiver: str | None = None) -> frozenset[int]:
    """Over-approximate AST allocation IDs that expr may alias or contain."""
    if expr is None or isinstance(expr, ast.Constant):
        return frozenset()
    if isinstance(expr, ast.Name):
        return _var_alloc_ids(state, expr.id)
    if isinstance(expr, ast.Attribute):
        if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
            return _attr_alloc_ids(state, expr.attr)
        return _expr_allocs(expr.value, state, receiver)
    if isinstance(expr, (ast.Subscript, ast.Starred, ast.Await)):
        return _expr_allocs(expr.value, state, receiver)
    if isinstance(expr, ast.NamedExpr):
        return _expr_allocs(expr.value, state, receiver)
    if isinstance(expr, ast.Tuple):
        return frozenset().union(*(_expr_allocs(e, state, receiver) for e in expr.elts))
    if isinstance(expr, (ast.List, ast.Set)):
        return frozenset({id(expr)}).union(*(_expr_allocs(e, state, receiver) for e in expr.elts))
    if isinstance(expr, ast.Dict):
        parts = [k for k in expr.keys if k is not None] + [v for v in expr.values if v is not None]
        return frozenset({id(expr)}).union(*(_expr_allocs(p, state, receiver) for p in parts))
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp, ast.Lambda)):
        sub_allocs = [
            _var_alloc_ids(state, sub.id)
            for sub in ast.walk(expr)
            if isinstance(sub, ast.Name)
        ]
        return frozenset({id(expr)}).union(*sub_allocs)
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name) and expr.func.id in {
            "frozenset",
            "int",
            "float",
            "str",
            "bool",
            "bytes",
            "len",
            "isinstance",
            "issubclass",
            "hasattr",
            "hash",
            "id",
            "repr",
        }:
            return frozenset()
        parts = [expr.func] + list(expr.args) + [kw.value for kw in expr.keywords]
        return frozenset({id(expr)}).union(*(_expr_allocs(p, state, receiver) for p in parts))
    if isinstance(expr, ast.IfExp):
        return _expr_allocs(expr.body, state, receiver) | _expr_allocs(expr.orelse, state, receiver)
    if isinstance(expr, ast.BoolOp):
        return frozenset().union(*(_expr_allocs(v, state, receiver) for v in expr.values))
    if isinstance(expr, ast.BinOp):
        return _expr_allocs(expr.left, state, receiver) | _expr_allocs(expr.right, state, receiver)
    if isinstance(expr, ast.UnaryOp):
        return _expr_allocs(expr.operand, state, receiver)
    return frozenset()


def _root_base_target(expr: ast.AST, receiver: str | None) -> tuple[str | None, str | None]:
    """Return (var_name, self_attr_name) at the base of an Attribute/Subscript chain."""
    cur = expr
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        if (
            receiver is not None
            and isinstance(cur, ast.Attribute)
            and isinstance(cur.value, ast.Name)
            and cur.value.id == receiver
        ):
            return None, cur.attr
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id, None
    return None, None


def _is_tainted_carrier_expr(
    expr: ast.AST | None,
    state: State,
    receiver: str | None = None,
    alias_memo: dict[int, bool] | None = None,
    seq_memo: dict[int, bool] | None = None,
) -> bool:
    """True when expr may evaluate to a container, object, iterator, or callable holding imported bindings."""
    if expr is None:
        return True
    if bool(_expr_allocs(expr, state, receiver) & state.tainted_allocs):
        return True
    if seq_memo is not None and id(expr) in seq_memo:
        return seq_memo[id(expr)]
    if isinstance(expr, ast.Name):
        return expr.id in state.tainted_containers
    if isinstance(expr, ast.Attribute):
        if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
            return expr.attr in state.tainted_container_attrs
        return _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.Starred):
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo) or _is_tainted_carrier_expr(
            expr.value, state, receiver, alias_memo, seq_memo
        )
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return any(
            _is_imported_alias_expr(e, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(e, state, receiver, alias_memo, seq_memo)
            for e in expr.elts
        )
    if isinstance(expr, ast.Dict):
        parts = [k for k in expr.keys if k is not None] + [v for v in expr.values if v is not None]
        return any(
            _is_imported_alias_expr(p, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(p, state, receiver, alias_memo, seq_memo)
            for p in parts
        )
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp, ast.Lambda)):
        return _expr_touches_imported(expr, state, receiver)
    if isinstance(expr, ast.Subscript):
        return _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.Call):
        if _is_tainted_carrier_expr(expr.func, state, receiver, alias_memo, seq_memo):
            return True
        call_args = list(expr.args) + [kw.value for kw in expr.keywords]
        return any(
            _is_imported_alias_expr(a, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(a, state, receiver, alias_memo, seq_memo)
            for a in call_args
        )
    if isinstance(expr, ast.BinOp):
        return _is_tainted_carrier_expr(expr.left, state, receiver, alias_memo, seq_memo) or _is_tainted_carrier_expr(
            expr.right, state, receiver, alias_memo, seq_memo
        )
    if isinstance(expr, ast.UnaryOp):
        return _is_tainted_carrier_expr(expr.operand, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.FormattedValue):
        return _is_imported_alias_expr(
            expr.value, state, receiver, alias_memo, seq_memo
        ) or _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.JoinedStr):
        return any(
            _is_imported_alias_expr(v, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(v, state, receiver, alias_memo, seq_memo)
            for v in expr.values
        )
    if isinstance(expr, ast.IfExp):
        return _is_tainted_carrier_expr(expr.body, state, receiver, alias_memo, seq_memo) or _is_tainted_carrier_expr(
            expr.orelse, state, receiver, alias_memo, seq_memo
        )
    if isinstance(expr, ast.BoolOp):
        return any(_is_tainted_carrier_expr(v, state, receiver, alias_memo, seq_memo) for v in expr.values)
    if isinstance(expr, ast.Await):
        return _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.NamedExpr):
        return _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
    return False


def _is_imported_alias_expr(
    expr: ast.AST | None,
    state: State,
    receiver: str | None = None,
    alias_memo: dict[int, bool] | None = None,
    seq_memo: dict[int, bool] | None = None,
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
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo) or _is_tainted_carrier_expr(
            expr.value, state, receiver, alias_memo, seq_memo
        )
    if isinstance(expr, ast.Call):
        call_args = list(expr.args) + [kw.value for kw in expr.keywords]
        any_arg_tainted = any(
            _is_imported_alias_expr(a, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(a, state, receiver, alias_memo, seq_memo)
            for a in call_args
        )
        if any_arg_tainted:
            return True
        if _is_tainted_carrier_expr(expr.func, state, receiver, alias_memo, seq_memo):
            return True
        if isinstance(expr.func, ast.Name):
            if expr.func.id in {"__import__", "eval"}:
                return True
            if expr.func.id == "import_module" and _is_imported_alias_expr(
                expr.func, state, receiver, alias_memo, seq_memo
            ):
                return True
        if isinstance(expr.func, ast.Attribute):
            if expr.func.attr in {"import_module", "__import__", "eval"} and _is_imported_alias_expr(
                expr.func.value, state, receiver, alias_memo, seq_memo
            ):
                return True
            if _is_tainted_carrier_expr(expr.func.value, state, receiver, alias_memo, seq_memo):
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
            and (
                _is_imported_alias_expr(expr.value.value, state, receiver, alias_memo, seq_memo)
                or _is_tainted_carrier_expr(expr.value.value, state, receiver, alias_memo, seq_memo)
            )
        ):
            return True
        if _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo):
            return True
        if _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo):
            is_symbolic_grade_lookup = (
                isinstance(expr.value, ast.Name)
                and not _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
                and isinstance(expr.slice, ast.Name)
                and expr.slice.id in state.imported
                and not _is_tainted_carrier_expr(expr.slice, state, receiver, alias_memo, seq_memo)
            )
            return not is_symbolic_grade_lookup
        return False
    if isinstance(expr, ast.UnaryOp):
        return _is_imported_alias_expr(
            expr.operand, state, receiver, alias_memo, seq_memo
        ) or _is_tainted_carrier_expr(expr.operand, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.BinOp):
        return (
            _is_imported_alias_expr(expr.left, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(expr.left, state, receiver, alias_memo, seq_memo)
            or _is_imported_alias_expr(expr.right, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(expr.right, state, receiver, alias_memo, seq_memo)
        )
    if isinstance(expr, ast.Compare):
        parts = [expr.left] + list(expr.comparators)
        return any(
            _is_imported_alias_expr(p, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(p, state, receiver, alias_memo, seq_memo)
            for p in parts
        )
    if isinstance(expr, ast.FormattedValue):
        return _is_imported_alias_expr(
            expr.value, state, receiver, alias_memo, seq_memo
        ) or _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.JoinedStr):
        return any(
            _is_imported_alias_expr(v, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(v, state, receiver, alias_memo, seq_memo)
            for v in expr.values
        )
    if isinstance(expr, ast.IfExp):
        return _is_imported_alias_expr(expr.body, state, receiver, alias_memo, seq_memo) or _is_imported_alias_expr(
            expr.orelse, state, receiver, alias_memo, seq_memo
        )
    if isinstance(expr, ast.BoolOp):
        return any(_is_imported_alias_expr(v, state, receiver, alias_memo, seq_memo) for v in expr.values)
    if isinstance(expr, ast.Await):
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.NamedExpr):
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo)
    return False


def _sequence_may_contain_imported(
    expr: ast.AST | None,
    state: State,
    receiver: str | None = None,
    alias_memo: dict[int, bool] | None = None,
    seq_memo: dict[int, bool] | None = None,
) -> bool:
    return _is_imported_alias_expr(expr, state, receiver, alias_memo, seq_memo) or _is_tainted_carrier_expr(
        expr, state, receiver, alias_memo, seq_memo
    )


def _expr_touches_imported(expr: ast.AST | None, state: State, receiver: str | None = None) -> bool:
    if expr is None:
        return False
    if bool(_expr_allocs(expr, state, receiver) & state.tainted_allocs):
        return True
    if isinstance(expr, ast.Name):
        return (
            expr.id in state.imported
            or expr.id in state.tainted_containers
            or (state.wildcard_imported and expr.id not in state.defined)
        )
    if (
        receiver is not None
        and isinstance(expr, ast.Attribute)
        and isinstance(expr.value, ast.Name)
        and expr.value.id == receiver
    ):
        return expr.attr in state.tainted_attrs or expr.attr in state.tainted_container_attrs
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in {"__import__", "eval"}:
        return True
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
    t_cont = (inner.tainted_containers - comp_locals) | (outer.tainted_containers & comp_locals)
    v_alloc = frozenset((v, aid) for (v, aid) in inner.var_allocs if v not in comp_locals) | frozenset(
        (v, aid) for (v, aid) in outer.var_allocs if v in comp_locals
    )
    dfn_base = outer.defined if is_genexp else inner.defined
    dfn = ((dfn_base - comp_locals) | (outer.defined & comp_locals)) - imp
    return State(
        imported=imp,
        tainted_containers=t_cont,
        defined=dfn,
        tainted_attrs=inner.tainted_attrs,
        tainted_container_attrs=inner.tainted_container_attrs,
        defined_attrs=(outer.defined_attrs if is_genexp else inner.defined_attrs) - inner.tainted_attrs,
        var_allocs=v_alloc,
        attr_allocs=inner.attr_allocs,
        linked_allocs=inner.linked_allocs,
        tainted_allocs=inner.tainted_allocs,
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
    """Evaluate expression side-effects (walrus :=, container mutations) in Python order and memoize taint."""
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
        val_alias = _is_imported_alias_expr(expr.value, cur, receiver, alias_memo, seq_memo)
        val_carrier = _is_tainted_carrier_expr(expr.value, cur, receiver, alias_memo, seq_memo)
        val_allocs = _expr_allocs(expr.value, cur, receiver)
        if isinstance(expr.target, ast.Name):
            cur = _bind_var(cur, expr.target.id, tainted=val_alias, carrier=val_carrier, allocs=val_allocs)
            obs.append(cur)
        alias_memo[id(expr)] = val_alias
        seq_memo[id(expr)] = val_carrier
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
            first_allocs = _expr_allocs(expr.generators[0].iter, cur, receiver)
            inner, _ = _bind_arbitrary_target(
                expr.generators[0].target,
                tainted=first_tainted,
                carrier=first_tainted,
                allocs=first_allocs,
                state=cur,
                receiver=None,
            )
            for cond in expr.generators[0].ifs:
                inner, oc = _eval_expr(cond, inner, receiver, alias_memo, seq_memo)
                obs.extend(oc)
            for gen in expr.generators[1:]:
                inner, og = _eval_expr(gen.iter, inner, receiver, alias_memo, seq_memo)
                obs.extend(og)
                g_tainted = _expr_touches_imported(gen.iter, inner, receiver)
                g_allocs = _expr_allocs(gen.iter, inner, receiver)
                inner, _ = _bind_arbitrary_target(
                    gen.target,
                    tainted=g_tainted,
                    carrier=g_tainted,
                    allocs=g_allocs,
                    state=inner,
                    receiver=None,
                )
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
    elif isinstance(expr, ast.Call):
        cur, f_obs = _eval_expr(expr.func, cur, receiver, alias_memo, seq_memo)
        obs.extend(f_obs)
        call_args = list(expr.args) + [kw.value for kw in expr.keywords]
        for a in call_args:
            cur, a_obs = _eval_expr(a, cur, receiver, alias_memo, seq_memo)
            obs.extend(a_obs)
        all_arg_allocs = frozenset().union(*(_expr_allocs(a, cur, receiver) for a in call_args))
        fn_var, fn_attr = _root_base_target(expr.func, receiver)
        is_local_callable = (
            isinstance(expr.func, ast.Lambda)
            or bool(_expr_allocs(expr.func, cur, receiver))
            or (fn_var is not None and fn_var in cur.defined and not isinstance(expr.func, ast.Attribute))
        )
        is_unbound_mutator = isinstance(expr.func, ast.Attribute) and (
            is_local_callable
            or (isinstance(expr.func.value, ast.Name) and expr.func.value.id in {"list", "dict", "set"} | set(cur.imported))
        )
        if (is_local_callable or is_unbound_mutator) and len(call_args) >= 2 and all_arg_allocs:
            cur = _link_allocs(cur, all_arg_allocs, all_arg_allocs)
            obs.append(cur)
        if isinstance(expr.func, ast.Attribute) and all_arg_allocs:
            recv_allocs = _expr_allocs(expr.func.value, cur, receiver)
            if recv_allocs:
                cur = _link_allocs(cur, recv_allocs, all_arg_allocs)
                obs.append(cur)
        if isinstance(expr.func, ast.Name) and expr.func.id == "setattr" and len(expr.args) >= 3:
            cur = _link_allocs(
                cur,
                _expr_allocs(expr.args[0], cur, receiver),
                _expr_allocs(expr.args[2], cur, receiver),
            )
            obs.append(cur)
        any_arg_tainted = any(
            _is_imported_alias_expr(a, cur, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(a, cur, receiver, alias_memo, seq_memo)
            for a in call_args
        )
        if any_arg_tainted:
            cur = _taint_allocs(cur, _expr_allocs(expr.func, cur, receiver) | all_arg_allocs)
            if is_local_callable:
                if fn_var is not None and not isinstance(expr.func, ast.Attribute):
                    cur = _taint_carrier_var(cur, fn_var, receiver)
                elif fn_attr is not None and not isinstance(expr.func, ast.Attribute):
                    cur = _taint_carrier_attr(cur, fn_attr)
            for a in call_args:
                if _expr_allocs(a, cur, receiver):
                    r_var, r_attr = _root_base_target(a, receiver)
                    if r_var is not None:
                        cur = _taint_carrier_var(cur, r_var, receiver)
                    elif r_attr is not None:
                        cur = _taint_carrier_attr(cur, r_attr)
            obs.append(cur)
        if isinstance(expr.func, ast.Attribute) and any_arg_tainted:
            if (
                isinstance(expr.func.value, ast.Call)
                and isinstance(expr.func.value.func, ast.Name)
                and expr.func.value.func.id in {"globals", "locals", "vars"}
            ):
                cur = State(
                    imported=cur.imported,
                    tainted_containers=cur.tainted_containers,
                    defined=frozenset(),
                    tainted_attrs=cur.tainted_attrs,
                    tainted_container_attrs=cur.tainted_container_attrs,
                    defined_attrs=cur.defined_attrs,
                    var_allocs=cur.var_allocs,
                    attr_allocs=cur.attr_allocs,
                    linked_allocs=cur.linked_allocs,
                    tainted_allocs=cur.tainted_allocs,
                    class_members=frozenset(),
                    wildcard_imported=True,
                )
                obs.append(cur)
            else:
                cur = _taint_allocs(cur, _expr_allocs(expr.func.value, cur, receiver))
                r_var, r_attr = _root_base_target(expr.func.value, receiver)
                if r_var is not None:
                    cur = _taint_carrier_var(cur, r_var, receiver)
                elif r_attr is not None:
                    cur = _taint_carrier_attr(cur, r_attr)
                obs.append(cur)
        if (
            isinstance(expr.func, ast.Name)
            and expr.func.id == "exec"
            or (
                isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "exec"
                and _is_imported_alias_expr(expr.func.value, cur, receiver, alias_memo, seq_memo)
            )
        ):
            cur = State(
                imported=cur.imported,
                tainted_containers=cur.tainted_containers,
                defined=frozenset(),
                tainted_attrs=cur.tainted_attrs,
                tainted_container_attrs=cur.tainted_container_attrs,
                defined_attrs=cur.defined_attrs,
                var_allocs=cur.var_allocs,
                attr_allocs=cur.attr_allocs,
                linked_allocs=cur.linked_allocs,
                tainted_allocs=cur.tainted_allocs,
                class_members=frozenset(),
                wildcard_imported=True,
            )
            obs.append(cur)
        if isinstance(expr.func, ast.Name) and expr.func.id == "setattr" and len(expr.args) >= 3:
            val_tainted = _is_imported_alias_expr(
                expr.args[2], cur, receiver, alias_memo, seq_memo
            ) or _is_tainted_carrier_expr(expr.args[2], cur, receiver, alias_memo, seq_memo)
            if val_tainted:
                cur = _taint_allocs(cur, _expr_allocs(expr.args[0], cur, receiver))
                r_var, r_attr = _root_base_target(expr.args[0], receiver)
                if r_var is not None:
                    cur = _taint_carrier_var(cur, r_var, receiver)
                elif r_attr is not None:
                    cur = _taint_carrier_attr(cur, r_attr)
                if isinstance(expr.args[1], ast.Constant) and isinstance(expr.args[1].value, str):
                    if isinstance(expr.args[0], ast.Subscript):
                        cur = _bind_var(cur, expr.args[1].value, tainted=True, carrier=True)
                obs.append(cur)
        if _is_imported_alias_expr(expr.func, cur, receiver, alias_memo, seq_memo) or _is_tainted_carrier_expr(
            expr.func, cur, receiver, alias_memo, seq_memo
        ):
            if is_local_callable and all_arg_allocs:
                cur = _taint_allocs(cur, all_arg_allocs)
                for a in call_args:
                    if _expr_allocs(a, cur, receiver):
                        r_var, r_attr = _root_base_target(a, receiver)
                        if r_var is not None:
                            cur = _taint_carrier_var(cur, r_var, receiver)
                        elif r_attr is not None:
                            cur = _taint_carrier_attr(cur, r_attr)
                obs.append(cur)
    else:
        for child in ast.iter_child_nodes(expr):
            if isinstance(getattr(child, "ctx", None), (ast.Store, ast.Del)):
                continue
            cur, c_obs = _eval_expr(child, cur, receiver, alias_memo, seq_memo)
            obs.extend(c_obs)

    alias_memo[id(expr)] = _is_imported_alias_expr(expr, cur, receiver, alias_memo, seq_memo)
    seq_memo[id(expr)] = _is_tainted_carrier_expr(expr, cur, receiver, alias_memo, seq_memo)
    return cur, obs


def _bind_arbitrary_target(
    target: ast.AST,
    *,
    tainted: bool,
    carrier: bool = False,
    allocs: frozenset[int] = frozenset(),
    state: State,
    receiver: str | None,
) -> tuple[State, list[State]]:
    """Bind all variables / self-attrs in target to (tainted, carrier, allocs), emitting intermediate states."""
    obs: list[State] = []
    cur = state
    if isinstance(target, ast.Name):
        cur = _bind_var(cur, target.id, tainted=tainted, carrier=carrier, allocs=allocs)
        obs.append(cur)
    elif (
        receiver is not None
        and isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == receiver
    ):
        cur = _bind_attr(cur, target.attr, tainted=tainted, carrier=carrier, allocs=allocs)
        obs.append(cur)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            cur, e_obs = _bind_arbitrary_target(
                elt, tainted=tainted, carrier=carrier, allocs=allocs, state=cur, receiver=receiver
            )
            obs.extend(e_obs)
    elif isinstance(target, ast.Starred):
        cur, e_obs = _bind_arbitrary_target(
            target.value, tainted=tainted, carrier=carrier, allocs=allocs, state=cur, receiver=receiver
        )
        obs.extend(e_obs)
    elif isinstance(target, (ast.Attribute, ast.Subscript)):
        a_memo: dict[int, bool] = {}
        s_memo: dict[int, bool] = {}
        cur, sub_obs = _eval_expr(target.value, cur, receiver, a_memo, s_memo)
        obs.extend(sub_obs)
        if isinstance(target, ast.Subscript):
            cur, sl_obs = _eval_expr(target.slice, cur, receiver, a_memo, s_memo)
            obs.extend(sl_obs)
            if (
                isinstance(target.value, ast.Call)
                and isinstance(target.value.func, ast.Name)
                and target.value.func.id in {"globals", "locals", "vars"}
            ):
                if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                    cur = _bind_var(
                        cur,
                        target.slice.value,
                        tainted=(tainted or carrier),
                        carrier=carrier,
                        allocs=allocs,
                    )
                    obs.append(cur)
                    return cur, obs
                if tainted or carrier:
                    cur = State(
                        imported=cur.imported,
                        tainted_containers=cur.tainted_containers,
                        defined=frozenset(),
                        tainted_attrs=cur.tainted_attrs,
                        tainted_container_attrs=cur.tainted_container_attrs,
                        defined_attrs=cur.defined_attrs,
                        var_allocs=cur.var_allocs,
                        attr_allocs=cur.attr_allocs,
                        linked_allocs=cur.linked_allocs,
                        tainted_allocs=cur.tainted_allocs,
                        class_members=frozenset(),
                        wildcard_imported=True,
                    )
                    obs.append(cur)
                    return cur, obs
        base_allocs = _expr_allocs(target.value, cur, receiver)
        if allocs:
            cur = _link_allocs(cur, base_allocs, allocs)
            obs.append(cur)
        if tainted or carrier:
            cur = _taint_allocs(cur, base_allocs)
            r_var, r_attr = _root_base_target(target, receiver)
            if r_var is not None:
                cur = _taint_carrier_var(cur, r_var, receiver)
            elif r_attr is not None:
                cur = _taint_carrier_attr(cur, r_attr)
            obs.append(cur)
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
    rhs_allocs = _expr_allocs(value, rhs_state, receiver)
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
        return _bind_arbitrary_target(
            target,
            tainted=rhs_tainted,
            carrier=rhs_tainted,
            allocs=rhs_allocs,
            state=bind_state,
            receiver=receiver,
        )

    rhs_tainted = _is_imported_alias_expr(value, rhs_state, receiver, alias_memo, seq_memo)
    rhs_carrier = _is_tainted_carrier_expr(value, rhs_state, receiver, alias_memo, seq_memo)
    return _bind_arbitrary_target(
        target,
        tainted=rhs_tainted,
        carrier=rhs_carrier,
        allocs=rhs_allocs,
        state=bind_state,
        receiver=receiver,
    )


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
    fallback_allocs: frozenset[int],
    state: State,
    receiver: str | None,
    alias_memo: dict[int, bool],
    seq_memo: dict[int, bool],
) -> State:
    cur = state
    if isinstance(pattern, ast.MatchAs):
        if pattern.pattern is not None:
            cur = _bind_match_pattern(
                pattern.pattern,
                subject,
                fallback_tainted=fallback_tainted,
                fallback_allocs=fallback_allocs,
                state=cur,
                receiver=receiver,
                alias_memo=alias_memo,
                seq_memo=seq_memo,
            )
        if pattern.name is not None:
            if subject is not None:
                tainted = _is_imported_alias_expr(subject, cur, receiver, alias_memo, seq_memo)
                carrier = _is_tainted_carrier_expr(subject, cur, receiver, alias_memo, seq_memo)
                allocs = _expr_allocs(subject, cur, receiver)
            else:
                tainted = fallback_tainted
                carrier = fallback_tainted
                allocs = fallback_allocs
            cur = _bind_var(cur, pattern.name, tainted=tainted, carrier=carrier, allocs=allocs)
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name is not None:
            cur = _bind_var(
                cur,
                pattern.name,
                tainted=fallback_tainted,
                carrier=fallback_tainted,
                allocs=fallback_allocs,
            )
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
                    fallback_allocs=_expr_allocs(s_elt, cur, receiver),
                    state=cur,
                    receiver=receiver,
                    alias_memo=alias_memo,
                    seq_memo=seq_memo,
                )
        else:
            for p_elt in pattern.patterns:
                cur = _bind_match_pattern(
                    p_elt,
                    None,
                    fallback_tainted=fallback_tainted,
                    fallback_allocs=fallback_allocs,
                    state=cur,
                    receiver=receiver,
                    alias_memo=alias_memo,
                    seq_memo=seq_memo,
                )
    elif isinstance(pattern, ast.MatchMapping):
        for p_elt in pattern.patterns:
            cur = _bind_match_pattern(
                p_elt,
                None,
                fallback_tainted=fallback_tainted,
                fallback_allocs=fallback_allocs,
                state=cur,
                receiver=receiver,
                alias_memo=alias_memo,
                seq_memo=seq_memo,
            )
        if pattern.rest is not None:
            cur = _bind_var(
                cur,
                pattern.rest,
                tainted=fallback_tainted,
                carrier=fallback_tainted,
                allocs=fallback_allocs,
            )
    elif isinstance(pattern, ast.MatchClass):
        for p_elt in list(pattern.patterns) + list(pattern.kwd_patterns):
            cur = _bind_match_pattern(
                p_elt,
                None,
                fallback_tainted=fallback_tainted,
                fallback_allocs=fallback_allocs,
                state=cur,
                receiver=receiver,
                alias_memo=alias_memo,
                seq_memo=seq_memo,
            )
    elif isinstance(pattern, ast.MatchOr):
        cur = _join(
            _bind_match_pattern(
                alt,
                subject,
                fallback_tainted=fallback_tainted,
                fallback_allocs=fallback_allocs,
                state=state,
                receiver=receiver,
                alias_memo=alias_memo,
                seq_memo=seq_memo,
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
    late_module_containers: frozenset[str] = frozenset()
    pinned_containers: frozenset[str] = frozenset()
    pinned_allocs: frozenset[int] = frozenset()
    late_module_wildcard: bool = False


def _body_touches_taint(node: ast.AST, state: State, ctx: _ScopeCtx) -> bool:
    tainted_names = (
        state.imported
        | state.tainted_containers
        | ctx.late_module_imports
        | ctx.late_module_containers
    )
    tainted_aids = state.tainted_allocs | ctx.pinned_allocs
    wild = state.wildcard_imported or ctx.late_module_wildcard
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            return True
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in {"__import__", "eval"}:
            return True
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            if (
                sub.id in tainted_names
                or bool(_var_alloc_ids(state, sub.id) & tainted_aids)
                or (wild and sub.id not in state.defined)
            ):
                return True
    return False


def _scan_function_global_taints(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    outer_state: State,
    late_module_imports: frozenset[str] = frozenset(),
    late_module_containers: frozenset[str] = frozenset(),
    pinned_allocs: frozenset[int] = frozenset(),
    late_module_wildcard: bool = False,
) -> tuple[set[str], set[str], set[int]]:
    global_names = {
        name
        for node in ast.walk(fn)
        if isinstance(node, ast.Global)
        for name in node.names
    }
    local_assigned: set[str] = {
        a.arg
        for a in (list(fn.args.posonlyargs) + list(fn.args.args) + list(fn.args.kwonlyargs))
    }
    if fn.args.vararg is not None:
        local_assigned.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        local_assigned.add(fn.args.kwarg.arg)
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            if sub.id not in global_names:
                local_assigned.add(sub.id)

    outer_var_allocs = frozenset((v, aid) for (v, aid) in outer_state.var_allocs if v not in local_assigned)
    fn_entry = State(
        imported=outer_state.imported | late_module_imports,
        tainted_containers=outer_state.tainted_containers | late_module_containers,
        var_allocs=outer_var_allocs,
        linked_allocs=outer_state.linked_allocs,
        tainted_allocs=_propagate_tainted_allocs(
            outer_state.tainted_allocs | pinned_allocs, outer_state.linked_allocs
        ),
        wildcard_imported=outer_state.wildcard_imported or late_module_wildcard,
    )
    probe_ctx = _ScopeCtx(
        in_class=False,
        receiver=None,
        global_taints=set(),
        late_module_imports=late_module_imports,
        late_module_containers=late_module_containers,
        pinned_allocs=pinned_allocs,
        late_module_wildcard=late_module_wildcard,
    )
    if not global_names and not _body_touches_taint(fn, outer_state, probe_ctx):
        return set(), set(), set()

    nested_taints: set[str] = set()
    fn_ctx = _ScopeCtx(
        in_class=False,
        receiver=None,
        global_taints=nested_taints,
        late_module_imports=late_module_imports,
        late_module_containers=late_module_containers,
        pinned_allocs=pinned_allocs,
        late_module_wildcard=late_module_wildcard,
    )
    fn_res = _exec_stmts(fn.body, fn_entry, fn_ctx)
    all_states = list(fn_res.observed) + list(fn_res.returns) + ([fn_res.normal] if fn_res.normal is not None else [])
    tainted_globals: set[str] = set(nested_taints)
    tainted_global_containers: set[str] = set()
    tainted_global_allocs: set[int] = set()
    baseline_containers = fn_entry.tainted_containers
    for s in all_states:
        tainted_globals.update(global_names & s.imported)
        tainted_global_containers.update(global_names & s.tainted_containers)
        tainted_global_containers.update((s.tainted_containers - baseline_containers) - local_assigned)
        tainted_global_allocs.update(s.tainted_allocs)
        if s.wildcard_imported:
            tainted_globals.update(global_names - s.defined)
    return tainted_globals, tainted_global_containers, tainted_global_allocs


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
        tainted_containers=(outer_state.tainted_containers | ctx.late_module_containers) - arg_names,
        defined=frozenset(arg_names),
        var_allocs=frozenset((v, aid) for (v, aid) in outer_state.var_allocs if v not in arg_names),
        linked_allocs=outer_state.linked_allocs,
        tainted_allocs=_propagate_tainted_allocs(
            outer_state.tainted_allocs | ctx.pinned_allocs, outer_state.linked_allocs
        ),
        wildcard_imported=outer_state.wildcard_imported or ctx.late_module_wildcard,
    )
    method_ctx = _ScopeCtx(
        in_class=False,
        receiver=receiver,
        global_taints=ctx.global_taints,
        late_module_imports=ctx.late_module_imports,
        late_module_containers=ctx.late_module_containers,
        pinned_allocs=ctx.pinned_allocs,
        late_module_wildcard=ctx.late_module_wildcard,
    )
    res = _exec_stmts(fn.body, method_entry, method_ctx)
    exits = ([res.normal] if res.normal is not None else []) + list(res.returns)
    if not exits:
        return set()
    joined = _join(exits)
    return set(joined.defined_attrs)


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
                    tainted_containers=cur.tainted_containers,
                    defined=frozenset(),
                    tainted_attrs=cur.tainted_attrs,
                    tainted_container_attrs=cur.tainted_container_attrs,
                    defined_attrs=cur.defined_attrs,
                    var_allocs=cur.var_allocs,
                    attr_allocs=cur.attr_allocs,
                    linked_allocs=cur.linked_allocs,
                    tainted_allocs=cur.tainted_allocs,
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
        if any(isinstance(sub, ast.Global) for sub in ast.walk(stmt)):
            g_vars, _, _ = _scan_function_global_taints(
                stmt,
                cur,
                late_module_imports=ctx.late_module_imports,
                late_module_containers=ctx.late_module_containers,
                pinned_allocs=ctx.pinned_allocs,
                late_module_wildcard=ctx.late_module_wildcard,
            )
            ctx.global_taints.update(g_vars)
        dec_tainted = any(_is_tainted_carrier_expr(dec, cur, receiver, a_memo, s_memo) for dec in stmt.decorator_list)
        method_attrs = _scan_method_self_attrs(stmt, cur, ctx) if (ctx.in_class and receiver is None and not dec_tainted) else set()
        fn_carrier = dec_tainted or _body_touches_taint(stmt, cur, ctx)
        cur = _bind_var(cur, stmt.name, tainted=dec_tainted, carrier=fn_carrier, allocs=frozenset({id(stmt)}))
        if method_attrs:
            cur = State(
                imported=cur.imported,
                tainted_containers=cur.tainted_containers,
                defined=cur.defined,
                tainted_attrs=cur.tainted_attrs,
                tainted_container_attrs=cur.tainted_container_attrs,
                defined_attrs=cur.defined_attrs,
                var_allocs=cur.var_allocs,
                attr_allocs=cur.attr_allocs,
                linked_allocs=cur.linked_allocs,
                tainted_allocs=cur.tainted_allocs,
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
        class_entry = State(
            imported=cur.imported,
            tainted_containers=cur.tainted_containers,
            var_allocs=cur.var_allocs,
            linked_allocs=cur.linked_allocs,
            tainted_allocs=cur.tainted_allocs,
            wildcard_imported=cur.wildcard_imported,
        )
        class_ctx = _ScopeCtx(
            in_class=True,
            receiver=None,
            global_taints=ctx.global_taints,
            late_module_imports=ctx.late_module_imports,
            late_module_containers=ctx.late_module_containers,
            pinned_allocs=ctx.pinned_allocs,
            late_module_wildcard=ctx.late_module_wildcard,
        )
        class_res = _exec_stmts(stmt.body, class_entry, class_ctx)
        dec_tainted = any(_is_tainted_carrier_expr(dec, cur, receiver, a_memo, s_memo) for dec in stmt.decorator_list)
        cls_carrier = dec_tainted or _body_touches_taint(stmt, cur, ctx)
        cls_body_allocs = (
            frozenset(
                aid
                for (v, aid) in class_res.normal.var_allocs
                if (v, aid) not in class_entry.var_allocs
            )
            if class_res.normal is not None
            else frozenset()
        )
        cur = _bind_var(
            cur,
            stmt.name,
            tainted=dec_tainted,
            carrier=cls_carrier,
            allocs=frozenset({id(stmt)}) | cls_body_allocs,
        )
        if class_res.normal is not None and not dec_tainted:
            sub_members = {
                m
                for (c, m) in class_res.normal.class_members
                if c in class_res.normal.defined and m not in class_res.normal.imported
            }
            own_members = (class_res.normal.defined | sub_members) - class_res.normal.imported
            cur = State(
                imported=cur.imported,
                tainted_containers=cur.tainted_containers,
                defined=cur.defined,
                tainted_attrs=cur.tainted_attrs,
                tainted_container_attrs=cur.tainted_container_attrs,
                defined_attrs=cur.defined_attrs,
                var_allocs=cur.var_allocs,
                attr_allocs=cur.attr_allocs,
                linked_allocs=cur.linked_allocs | class_res.normal.linked_allocs,
                tainted_allocs=_propagate_tainted_allocs(
                    cur.tainted_allocs | class_res.normal.tainted_allocs,
                    cur.linked_allocs | class_res.normal.linked_allocs,
                ),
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
            tainted = _is_imported_alias_expr(stmt.value, cur, receiver, a_memo, s_memo)
            carrier = _is_tainted_carrier_expr(stmt.value, cur, receiver, a_memo, s_memo)
            cur = _bind_var(
                cur,
                stmt.name.id,
                tainted=tainted,
                carrier=carrier,
                allocs=_expr_allocs(stmt.value, cur, receiver),
            )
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
            if ctx.pinned_containers and receiver is None:
                for p in ctx.pinned_containers:
                    cur = _taint_carrier_var(cur, p, None)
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
            if ctx.pinned_containers and receiver is None:
                for p in ctx.pinned_containers:
                    cur = _taint_carrier_var(cur, p, None)
            obs.extend(t_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.AugAssign):
        a_memo = {}
        s_memo = {}
        cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo)
        obs.extend(v_obs)
        target_allocs = _expr_allocs(stmt.target, cur, receiver)
        val_allocs = _expr_allocs(stmt.value, cur, receiver)
        if val_allocs:
            cur = _link_allocs(cur, target_allocs, val_allocs)
            obs.append(cur)
        val_tainted = _is_imported_alias_expr(stmt.value, cur, receiver, a_memo, s_memo)
        val_carrier = _is_tainted_carrier_expr(stmt.value, cur, receiver, a_memo, s_memo)
        if val_tainted:
            cur = _taint_allocs(cur, target_allocs)
            cur, t_obs = _bind_arbitrary_target(
                stmt.target,
                tainted=True,
                carrier=True,
                allocs=target_allocs | val_allocs,
                state=cur,
                receiver=receiver,
            )
            obs.extend(t_obs)
        elif val_carrier:
            cur = _taint_allocs(cur, target_allocs)
            r_var, r_attr = _root_base_target(stmt.target, receiver)
            if r_var is not None:
                cur = _taint_carrier_var(cur, r_var, receiver)
            elif r_attr is not None:
                cur = _taint_carrier_attr(cur, r_attr)
            obs.append(cur)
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
        iter_allocs = _expr_allocs(stmt.iter, cur, receiver)
        head = cur
        loop_obs: list[State] = list(obs)
        while True:
            body_entry, bind_obs = _bind_arbitrary_target(
                stmt.target,
                tainted=iter_tainted,
                carrier=iter_tainted,
                allocs=iter_allocs,
                state=head,
                receiver=receiver,
            )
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
                cm_allocs = _expr_allocs(item.context_expr, cur, receiver)
                cur, b_obs = _bind_arbitrary_target(
                    item.optional_vars,
                    tainted=cm_tainted,
                    carrier=cm_tainted,
                    allocs=cm_allocs,
                    state=cur,
                    receiver=receiver,
                )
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

    is_trystar = hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)
    if isinstance(stmt, ast.Try) or is_trystar:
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
            if is_trystar:
                # PEP 654: multiple except* clauses can match sub-exceptions of the same ExceptionGroup
                # sequentially, even when an earlier except* handler raises.
                running_base = _join((cur,) + body_res.observed)
                any_handler_normal = False
                for h in stmt.handlers:
                    after_type = running_base
                    if h.type is not None:
                        after_type, ht_obs = _eval_expr(h.type, after_type, receiver, {}, {})
                        pre_observed.extend(ht_obs)
                    h_entry = _delete_var(after_type, h.name) if h.name else after_type
                    h_res = _exec_stmts(h.body, h_entry, ctx)
                    if h.name:
                        h_norm = _delete_var(h_res.normal, h.name) if h_res.normal is not None else None
                        h_obs = [_delete_var(s, h.name) for s in h_res.observed]
                        pre_breaks.extend(_delete_var(s, h.name) for s in h_res.breaks)
                        pre_continues.extend(_delete_var(s, h.name) for s in h_res.continues)
                        pre_returns.extend(_delete_var(s, h.name) for s in h_res.returns)
                    else:
                        h_norm = h_res.normal
                        h_obs = list(h_res.observed)
                        pre_breaks.extend(h_res.breaks)
                        pre_continues.extend(h_res.continues)
                        pre_returns.extend(h_res.returns)
                    pre_observed.extend(h_obs)
                    if h_norm is not None:
                        any_handler_normal = True
                    running_base = _join([after_type] + ([h_norm] if h_norm is not None else []) + h_obs)
                if any_handler_normal:
                    pre_normals.append(running_base)
            else:
                handler_type_cur = _join((cur,) + body_res.observed)
                for h in stmt.handlers:
                    if h.type is not None:
                        handler_type_cur, ht_obs = _eval_expr(h.type, handler_type_cur, receiver, {}, {})
                        pre_observed.extend(ht_obs)
                    h_entry = _delete_var(handler_type_cur, h.name) if h.name else handler_type_cur
                    h_res = _exec_stmts(h.body, h_entry, ctx)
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
        subj_allocs = _expr_allocs(stmt.subject, cur, receiver)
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
                fallback_allocs=subj_allocs,
                state=fallthrough,
                receiver=receiver,
                alias_memo=a_memo,
                seq_memo=s_memo,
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

    all_mod_imp = frozenset().union(*(s.imported for s in res.observed))
    all_mod_cont = frozenset().union(*(s.tainted_containers for s in res.observed))
    all_mod_v_alloc = frozenset().union(*(s.var_allocs for s in res.observed))
    all_mod_l_alloc = frozenset().union(*(s.linked_allocs for s in res.observed))
    all_mod_t_alloc = frozenset().union(*(s.tainted_allocs for s in res.observed))
    all_mod_wild = any(s.wildcard_imported for s in res.observed)
    top_fn_cls_names = {
        stmt.name
        for stmt in tree.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    mod_mutable_vars = {v for (v, _) in all_mod_v_alloc} - top_fn_cls_names
    candidate_fns = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and (
            any(isinstance(sub, ast.Global) for sub in ast.walk(node))
            or (
                bool(mod_mutable_vars)
                and any(isinstance(sub, ast.Name) and sub.id in mod_mutable_vars for sub in ast.walk(node))
            )
        )
    ]
    global_container_taints: set[str] = set()
    global_alloc_taints: set[int] = set(all_mod_t_alloc)
    while candidate_fns:
        base_state = State(
            imported=all_mod_imp | frozenset(global_taints),
            tainted_containers=all_mod_cont | frozenset(global_taints) | frozenset(global_container_taints),
            var_allocs=all_mod_v_alloc,
            linked_allocs=all_mod_l_alloc,
            tainted_allocs=_propagate_tainted_allocs(global_alloc_taints, all_mod_l_alloc),
            wildcard_imported=all_mod_wild,
        )
        added_vars: set[str] = set()
        added_conts: set[str] = set()
        added_allocs: set[int] = set()
        for fn in candidate_fns:
            gv, gc, ga = _scan_function_global_taints(fn, base_state)
            added_vars.update(gv)
            added_conts.update(gc)
            added_allocs.update(ga)
        if (
            added_vars.issubset(global_taints)
            and added_conts.issubset(global_container_taints)
            and added_allocs.issubset(global_alloc_taints)
        ):
            break
        global_taints.update(added_vars)
        global_container_taints.update(added_conts)
        global_alloc_taints.update(added_allocs)

    pinned = frozenset(global_container_taints)
    pinned_allocs = _propagate_tainted_allocs(global_alloc_taints, all_mod_l_alloc)
    late_imp = all_mod_imp | res.normal.imported | frozenset(global_taints)
    late_cont = all_mod_cont | res.normal.tainted_containers | frozenset(global_taints) | pinned
    late_wild = all_mod_wild or res.normal.wildcard_imported
    while late_imp or late_cont or late_wild or pinned or pinned_allocs:
        pass_ctx = _ScopeCtx(
            in_class=False,
            receiver=None,
            global_taints=global_taints,
            late_module_imports=late_imp,
            late_module_containers=late_cont,
            pinned_containers=pinned,
            pinned_allocs=pinned_allocs,
            late_module_wildcard=late_wild,
        )
        res = _exec_stmts(
            tree.body,
            State(tainted_containers=pinned, linked_allocs=all_mod_l_alloc, tainted_allocs=pinned_allocs),
            pass_ctx,
        )
        if res.normal is None:
            return set()
        next_imp = late_imp | frozenset().union(*(s.imported for s in res.observed)) | res.normal.imported | frozenset(global_taints)
        next_cont = (
            late_cont
            | frozenset().union(*(s.tainted_containers for s in res.observed))
            | res.normal.tainted_containers
            | frozenset(global_taints)
            | pinned
        )
        next_links = all_mod_l_alloc | frozenset().union(*(s.linked_allocs for s in res.observed)) | res.normal.linked_allocs
        next_allocs = _propagate_tainted_allocs(
            pinned_allocs | frozenset().union(*(s.tainted_allocs for s in res.observed)) | res.normal.tainted_allocs,
            next_links,
        )
        next_wild = late_wild or any(s.wildcard_imported for s in res.observed) or res.normal.wildcard_imported
        if (next_imp, next_cont, next_allocs, next_wild) == (late_imp, late_cont, pinned_allocs, late_wild):
            break
        late_imp, late_cont, pinned_allocs, all_mod_l_alloc, late_wild = (
            next_imp,
            next_cont,
            next_allocs,
            next_links,
            next_wild,
        )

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
