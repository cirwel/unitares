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
from dataclasses import dataclass, replace
import re
import sys
from typing import Iterable
from pathlib import Path

root = Path(sys.argv[1])
manifest = Path(sys.argv[2])
ident_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_PURE_BUILTIN_CALLS = frozenset(
    {"frozenset", "tuple", "int", "float", "str", "bool", "bytes", "len"}
)
_REFLECTIVE_CALLS = frozenset(
    {"__import__", "eval", "exec", "globals", "locals", "vars", "getattr", "setattr", "delattr", "compile"}
)
_MUTATING_REFLECTIVE_CALLS = frozenset(
    {"eval", "exec", "globals", "locals", "vars", "setattr", "delattr"}
)
_CONTAINER_MUTATOR_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "add",
        "update",
        "setdefault",
        "clear",
        "pop",
        "popitem",
        "remove",
        "discard",
        "setitem",
        "delitem",
        "__setitem__",
        "__delitem__",
        "__setattr__",
        "__delattr__",
    }
)
_GLOBALS_DICT_ALLOC_ID = -1
_BUILTIN_EXEC_EVAL_ID = -2
_BUILTIN_GLOBALS_FN_ID = -3
_BUILTIN_VARS_FN_ID = -4
_BUILTIN_SETATTR_FN_ID = -5
_BUILTIN_DELATTR_FN_ID = -6
_BUILTIN_GETATTR_FN_ID = -7
_BOUND_GLOBALS_MUTATOR_ID = -8
_BOUND_CLS_METHOD_MARKER_ID = -9
_UNBOUND_MUTATOR_FN_ID = -10
_BUILTIN_LOCALS_FN_ID = -11
_SELF_DICT_ALLOC_ID = -12
_NONSUPPRESSING_CM_FN_ID = -13
_CONTEXTLIB_MOD_ID = -14
_NONSUPPRESSING_CM_OBJ_ID = -15
_TEMPFILE_MOD_ID = -16
_CONTEXTMANAGER_DEC_ID = -17
_UNKNOWN_IMPORT_ALLOC_ID = -18
_ABC_MOD_ID = -19
_IO_MOD_ID = -20
_STDLIB_CM_CANONICAL_IDS: dict[tuple[str, str], int] = {
    ("contextlib", "nullcontext"): 1,
    ("contextlib", "closing"): 2,
    ("contextlib", "redirect_stdout"): 3,
    ("contextlib", "redirect_stderr"): 4,
    ("tempfile", "TemporaryDirectory"): 5,
    ("tempfile", "NamedTemporaryFile"): 6,
}
_STDLIB_CONTEXTMANAGER_CANONICAL_ID = 9
_STDLIB_GEN_CM_CLS_CANONICAL_ID = 10
_STDLIB_MOD_CANONICAL_IDS: dict[str, int] = {
    "contextlib": 7,
    "tempfile": 8,
    "abc": 11,
    "io": 12,
    "_io": 12,
}
_STDLIB_MOD_SENTINEL_TO_NAME: dict[int, str] = {
    _CONTEXTLIB_MOD_ID: "contextlib",
    _TEMPFILE_MOD_ID: "tempfile",
    _ABC_MOD_ID: "abc",
    _IO_MOD_ID: "io",
}
_STDLIB_MOD_OWNED_CM_IDS: dict[str, frozenset[int]] = {
    "contextlib": frozenset({1, 2, 3, 4, 7, 9, 10}),
    "tempfile": frozenset({5, 6, 8}),
    "abc": frozenset({1, 2, 3, 4, 10, 11}),
    "io": frozenset({6, 12}),
    "_io": frozenset({6, 12}),
}
_STDLIB_MOD_ATTR_AFFECTED_CM_IDS: dict[tuple[str, str], frozenset[int]] = {
    ("contextlib", "nullcontext"): frozenset({1}),
    ("contextlib", "closing"): frozenset({2}),
    ("contextlib", "redirect_stdout"): frozenset({3}),
    ("contextlib", "redirect_stderr"): frozenset({4}),
    ("contextlib", "_RedirectStream"): frozenset({3, 4}),
    ("contextlib", "AbstractContextManager"): frozenset({1, 2, 3, 4, 10}),
    ("contextlib", "AbstractAsyncContextManager"): frozenset({1}),
    ("contextlib", "contextmanager"): frozenset({9}),
    ("contextlib", "wraps"): frozenset({9}),
    ("contextlib", "_GeneratorContextManager"): frozenset({10}),
    ("contextlib", "_GeneratorContextManagerBase"): frozenset({10}),
    ("contextlib", "ContextDecorator"): frozenset({10}),
    **{
        ("contextlib", k): frozenset()
        for k in (
            "suppress",
            "ExitStack",
            "AsyncExitStack",
            "_BaseExitStack",
            "aclosing",
            "asynccontextmanager",
            "_AsyncGeneratorContextManager",
            "AsyncContextDecorator",
            "chdir",
        )
    },
    ("tempfile", "TemporaryDirectory"): frozenset({5}),
    ("tempfile", "mkdtemp"): frozenset({5}),
    ("tempfile", "NamedTemporaryFile"): frozenset({6}),
    ("tempfile", "_TemporaryFileWrapper"): frozenset({6}),
    ("tempfile", "_TemporaryFileCloser"): frozenset({6}),
    **{
        ("tempfile", k): frozenset()
        for k in (
            "TemporaryFile",
            "SpooledTemporaryFile",
            "mkstemp",
            "mktemp",
            "gettempdir",
            "gettempdirb",
            "gettempprefix",
            "gettempprefixb",
            "tempdir",
            "template",
        )
    },
}
_CM_PROTOCOL_MEMBER_NAMES = frozenset(
    {
        "__enter__",
        "__exit__",
        "__aenter__",
        "__aexit__",
        "__new__",
        "__init__",
        "__call__",
        "__getattribute__",
        "__getattr__",
    }
)
_BENIGN_METADATA_DUNDERS = frozenset(
    {
        "__doc__",
        "__name__",
        "__qualname__",
        "__module__",
        "__annotations__",
        "__annotate__",
        "__type_params__",
        "__firstlineno__",
        "__static_attributes__",
    }
)
_ALL_STDLIB_CM_IDS = frozenset(range(1, 13))


def _stdlib_mod_attr_cm_ids(mod_name: str, attr_name: str | None) -> frozenset[int]:
    if attr_name is not None and attr_name in _BENIGN_METADATA_DUNDERS:
        return frozenset()
    if attr_name is not None and (mod_name, attr_name) in _STDLIB_MOD_ATTR_AFFECTED_CM_IDS:
        return _STDLIB_MOD_ATTR_AFFECTED_CM_IDS[(mod_name, attr_name)]
    return _STDLIB_MOD_OWNED_CM_IDS[mod_name]
_ALL_REFLECTIVE_SENTINELS = frozenset(
    {
        _BUILTIN_EXEC_EVAL_ID,
        _BUILTIN_GLOBALS_FN_ID,
        _BUILTIN_LOCALS_FN_ID,
        _BUILTIN_VARS_FN_ID,
        _BUILTIN_SETATTR_FN_ID,
        _BUILTIN_DELATTR_FN_ID,
        _BUILTIN_GETATTR_FN_ID,
    }
)
_REFLECTIVE_OR_MUTATOR_SENTINELS = _ALL_REFLECTIVE_SENTINELS | frozenset(
    {
        _GLOBALS_DICT_ALLOC_ID,
        _BOUND_GLOBALS_MUTATOR_ID,
        _BOUND_CLS_METHOD_MARKER_ID,
        _UNBOUND_MUTATOR_FN_ID,
    }
)
_TREE_FILE_PATH: Path | None = None
_TREE_CLS_IDS: frozenset[int] = frozenset()
_TREE_DEF_IDS: frozenset[int] = frozenset()
_TREE_TOUCHES_BUILTINS: bool = False
_TREE_PARAM_MUTATOR_IDS: frozenset[int] = frozenset()
_TREE_CM_DUNDER_MUTATOR_IDS: frozenset[int] = frozenset()
_TREE_CM_DUNDER_MUTATOR_NAMES: frozenset[str] = frozenset()
_TREE_LEXICAL_TRIGGERS: "_LexicalTriggerInfo | None" = None
_TREE_DEAD_NESTED_FN_IDS: frozenset[int] = frozenset()
_TREE_PARAM_ATTR_DELETER_IDS: frozenset[int] = frozenset()
_TREE_INST_CLS_MUTATOR_IDS: frozenset[int] = frozenset()
_CUR_SCOPE_KIND: str = "module"
_CUR_ENCLOSING_CLS_ID: int | None = None
_TREE_FN_WIPED_MODULE: bool = False
_TREE_READONLY_VARS: frozenset[str] = frozenset()
_MANIFEST_DECLARED_PY_SYMBOLS: dict[Path, set[str]] = {}
_POLICY_TABLE_KEYS_CACHE: dict[tuple[Path, str], frozenset[str] | None] = {}
_ACTIVE_SYMBOL_FILES: set[Path] = set()
py_cache: dict[Path, set[str]] = {}


def _is_cm_dunder_or_stdlib_attr(name: str) -> bool:
    if name in _BENIGN_METADATA_DUNDERS:
        return False
    return (
        (name.startswith("__") and name.endswith("__"))
        or name in _CM_DUNDER_ATTRS
        or any(attr == name for (_, attr) in _STDLIB_MOD_ATTR_AFFECTED_CM_IDS)
    )
_CM_DUNDER_ATTRS = frozenset(
    {
        "__exit__",
        "__enter__",
        "__aexit__",
        "__aenter__",
        "__class__",
        "__dict__",
        "__new__",
        "__init__",
        "__call__",
        "__getattribute__",
        "__getattr__",
        "__code__",
        "__defaults__",
        "__kwdefaults__",
        "__closure__",
        "__wrapped__",
        "__func__",
        "nullcontext",
        "closing",
        "redirect_stdout",
        "redirect_stderr",
        "TemporaryDirectory",
        "NamedTemporaryFile",
        "contextmanager",
        "_GeneratorContextManager",
    }
)
_SAFE_BUILTIN_DECORATORS = frozenset({"staticmethod", "classmethod", "property"})
_SAFE_BUILTIN_BASES = frozenset(
    {
        "object",
        "Exception",
        "BaseException",
        "ValueError",
        "RuntimeError",
        "TypeError",
        "KeyError",
        "LookupError",
        "AttributeError",
        "OSError",
        "ArithmeticError",
        "AssertionError",
        "NotImplementedError",
        "StopIteration",
    }
)
_TRUSTED_STDLIB_DECORATORS = frozenset(
    {
        ("dataclasses", "dataclass"),
        ("functools", "lru_cache"),
        ("functools", "cache"),
        ("functools", "cached_property"),
        ("functools", "wraps"),
        ("contextlib", "contextmanager"),
        ("contextlib", "asynccontextmanager"),
    }
)


@dataclass(frozen=True)
class State:
    imported: frozenset[str] = frozenset()
    raw_imports: frozenset[str] = frozenset()
    import_origins: frozenset[tuple[str, str, str]] = frozenset()
    trusted_decorators: frozenset[str] = frozenset()
    tainted_containers: frozenset[str] = frozenset()
    defined: frozenset[str] = frozenset()
    deleted_vars: frozenset[str] = frozenset()
    tainted_attrs: frozenset[str] = frozenset()
    tainted_container_attrs: frozenset[str] = frozenset()
    defined_attrs: frozenset[str] = frozenset()
    deleted_attrs: frozenset[str] = frozenset()
    wiped_attrs: bool = False
    tainted_init_cls_ids: frozenset[int] = frozenset()
    var_allocs: frozenset[tuple[str, int]] = frozenset()
    attr_allocs: frozenset[tuple[str, int]] = frozenset()
    linked_allocs: frozenset[tuple[int, int]] = frozenset()
    tainted_allocs: frozenset[int] = frozenset()
    mutated_tainted_allocs: frozenset[int] = frozenset()
    tainted_member_allocs: frozenset[tuple[int, str]] = frozenset()
    wiped_member_allocs: frozenset[int] = frozenset()
    mutated_cm_allocs: frozenset[int] = frozenset()
    nonsuppressing_cls_ids: frozenset[int] = frozenset()
    nonsuppressing_cls_allocs: frozenset[tuple[int, int]] = frozenset()
    cls_member_def_allocs: frozenset[tuple[int, str, int]] = frozenset()
    nonsuppressing_cm_fn_ids: frozenset[int] = frozenset()
    nonsuppressing_raw_gen_fn_ids: frozenset[int] = frozenset()
    class_members: frozenset[tuple[str, str]] = frozenset()
    module_invalid_vars: frozenset[str] = frozenset()
    module_wiped: bool = False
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
    new_seeds = set(seeds) - tainted
    if not new_seeds:
        return existing
    tainted.update(new_seeds)
    if not linked:
        return frozenset(tainted)
    adj: dict[int, list[int]] = {}
    for p_id, c_id in linked:
        if c_id not in tainted:
            adj.setdefault(p_id, []).append(c_id)
    if not adj:
        return frozenset(tainted)
    queue = [aid for aid in tainted if aid in adj]
    while queue:
        cur_id = queue.pop()
        for c_id in adj.get(cur_id, ()):
            if c_id not in tainted:
                tainted.add(c_id)
                if c_id in adj:
                    queue.append(c_id)
    return frozenset(tainted)


def _filter_live_class_members(
    members: frozenset[tuple[str, str]],
    defined: frozenset[str],
    imported: frozenset[str],
    var_allocs: frozenset[tuple[str, int]],
    tainted_member_allocs: frozenset[tuple[int, str]],
    wiped_member_allocs: frozenset[int],
) -> frozenset[tuple[str, str]]:
    if not members:
        return members
    allocs_by_var: dict[str, set[int]] = {}
    for v, aid in var_allocs:
        allocs_by_var.setdefault(v, set()).add(aid)
    return frozenset(
        (c, m)
        for (c, m) in members
        if c in defined
        and c not in imported
        and m not in imported
        and not any(
            (aid, m) in tainted_member_allocs or aid in wiped_member_allocs
            for aid in allocs_by_var.get(c, ())
        )
    )


def _prune_class_members(state: State) -> State:
    cleaned = _filter_live_class_members(
        state.class_members,
        state.defined,
        state.imported,
        state.var_allocs,
        state.tainted_member_allocs,
        state.wiped_member_allocs,
    )
    if cleaned == state.class_members:
        return state
    return replace(state, class_members=cleaned)


def _join(states: Iterable[State]) -> State:
    items = list(states)
    if not items:
        return State()
    if len(items) == 1:
        s = items[0]
        mod_inv_single = s.module_invalid_vars if _CUR_SCOPE_KIND == "module" else frozenset()
        dfn_single = s.defined - s.imported - s.deleted_vars - mod_inv_single
        raw_single = s.raw_imports - s.tainted_containers - dfn_single
        return replace(
            s,
            raw_imports=raw_single,
            import_origins=frozenset(t for t in s.import_origins if t[0] in raw_single),
            trusted_decorators=s.trusted_decorators - s.tainted_containers - dfn_single,
            defined=dfn_single,
            defined_attrs=(
                (s.defined_attrs - s.tainted_attrs - s.deleted_attrs)
                if not s.wiped_attrs
                else frozenset()
            ),
            class_members=_filter_live_class_members(
                s.class_members,
                dfn_single,
                s.imported,
                s.var_allocs,
                s.tainted_member_allocs,
                s.wiped_member_allocs,
            ),
        )
    imp = frozenset().union(*(s.imported for s in items))
    t_cont = frozenset().union(*(s.tainted_containers for s in items))
    del_v = frozenset().union(*(s.deleted_vars for s in items))
    mod_inv = frozenset().union(*(s.module_invalid_vars for s in items))
    mod_wiped = any(s.module_wiped for s in items)
    dfn = (
        frozenset.intersection(*(s.defined for s in items))
        - imp
        - del_v
        - (mod_inv if _CUR_SCOPE_KIND == "module" else frozenset())
    )
    raw_imp = frozenset.intersection(*(s.raw_imports for s in items)) - t_cont - dfn - del_v
    imp_orig = frozenset(
        t for t in frozenset.intersection(*(s.import_origins for s in items)) if t[0] in raw_imp
    )
    t_decs = frozenset.intersection(*(s.trusted_decorators for s in items)) - t_cont - dfn - del_v
    t_attr = frozenset().union(*(s.tainted_attrs for s in items))
    tc_attr = frozenset().union(*(s.tainted_container_attrs for s in items))
    del_a = frozenset().union(*(s.deleted_attrs for s in items))
    w_attr = any(s.wiped_attrs for s in items)
    t_init_cls = frozenset().union(*(s.tainted_init_cls_ids for s in items))
    d_attr = (
        (frozenset.intersection(*(s.defined_attrs for s in items)) - t_attr - del_a)
        if not w_attr
        else frozenset()
    )
    v_alloc = frozenset().union(*(s.var_allocs for s in items))
    a_alloc = frozenset().union(*(s.attr_allocs for s in items))
    l_alloc = frozenset().union(*(s.linked_allocs for s in items))
    raw_t_alloc = frozenset().union(*(s.tainted_allocs for s in items))
    t_alloc = _propagate_tainted_allocs(raw_t_alloc, l_alloc)
    mt_alloc = frozenset().union(*(s.mutated_tainted_allocs for s in items))
    tm_alloc = frozenset().union(*(s.tainted_member_allocs for s in items))
    wm_alloc = frozenset().union(*(s.wiped_member_allocs for s in items))
    mcm_alloc = frozenset().union(*(s.mutated_cm_allocs for s in items))
    ns_cls = frozenset().union(*(s.nonsuppressing_cls_ids for s in items))
    ns_cls_alloc = frozenset().union(*(s.nonsuppressing_cls_allocs for s in items))
    cls_mdef_alloc = frozenset().union(*(s.cls_member_def_allocs for s in items))
    ns_cm_fn = frozenset().union(*(s.nonsuppressing_cm_fn_ids for s in items))
    ns_raw_gen = frozenset().union(*(s.nonsuppressing_raw_gen_fn_ids for s in items))
    raw_c_mem = frozenset.intersection(*(s.class_members for s in items))
    c_mem = _filter_live_class_members(raw_c_mem, dfn, imp, v_alloc, tm_alloc, wm_alloc)
    wild = any(s.wildcard_imported for s in items)
    return State(
        imported=imp,
        raw_imports=raw_imp,
        import_origins=imp_orig,
        trusted_decorators=t_decs,
        tainted_containers=t_cont,
        defined=dfn,
        deleted_vars=del_v,
        tainted_attrs=t_attr,
        tainted_container_attrs=tc_attr,
        defined_attrs=d_attr,
        deleted_attrs=del_a,
        wiped_attrs=w_attr,
        tainted_init_cls_ids=t_init_cls,
        var_allocs=v_alloc,
        attr_allocs=a_alloc,
        linked_allocs=l_alloc,
        tainted_allocs=t_alloc,
        mutated_tainted_allocs=mt_alloc,
        tainted_member_allocs=tm_alloc,
        wiped_member_allocs=wm_alloc,
        mutated_cm_allocs=mcm_alloc,
        nonsuppressing_cls_ids=ns_cls,
        nonsuppressing_cls_allocs=ns_cls_alloc,
        cls_member_def_allocs=cls_mdef_alloc,
        nonsuppressing_cm_fn_ids=ns_cm_fn,
        nonsuppressing_raw_gen_fn_ids=ns_raw_gen,
        class_members=c_mem,
        module_invalid_vars=mod_inv,
        module_wiped=mod_wiped,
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


def _heap_container_allocs(allocs: Iterable[int], def_node_ids: frozenset[int]) -> frozenset[int]:
    return frozenset(
        aid for aid in allocs if aid > 0 and aid not in _ALL_STDLIB_CM_IDS and aid not in def_node_ids
    )


def _taint_allocs(state: State, allocs: Iterable[int]) -> State:
    pos_allocs = [aid for aid in allocs if aid > 0 and aid not in _ALL_STDLIB_CM_IDS]
    if not pos_allocs:
        return state
    next_tainted = _propagate_tainted_allocs(pos_allocs, state.linked_allocs, state.tainted_allocs)
    if next_tainted == state.tainted_allocs:
        return state
    return replace(state, tainted_allocs=next_tainted)


def _taint_member_allocs(state: State, allocs: Iterable[int], attr: str) -> State:
    pos_allocs = [aid for aid in allocs if aid > 0]
    if not pos_allocs:
        return state
    reachable = _propagate_tainted_allocs(pos_allocs, state.linked_allocs)
    if not reachable:
        return state
    added = frozenset((aid, attr) for aid in reachable if aid > 0) - state.tainted_member_allocs
    if not added:
        return _prune_class_members(state)
    return _prune_class_members(replace(state, tainted_member_allocs=state.tainted_member_allocs | added))


def _wipe_member_allocs(state: State, allocs: Iterable[int]) -> State:
    pos_allocs = [aid for aid in allocs if aid > 0]
    if not pos_allocs:
        return state
    reachable = _propagate_tainted_allocs(pos_allocs, state.linked_allocs)
    if not reachable:
        return state
    added = frozenset(aid for aid in reachable if aid > 0) - state.wiped_member_allocs
    if not added:
        return _prune_class_members(state)
    return _prune_class_members(replace(state, wiped_member_allocs=state.wiped_member_allocs | added))


def _link_allocs(state: State, parents: Iterable[int], children: Iterable[int]) -> State:
    p_set = {p for p in parents if p > 0 and p not in _ALL_STDLIB_CM_IDS}
    c_set = {c for c in children if c > 0 and c not in _ALL_STDLIB_CM_IDS}
    if not p_set or not c_set:
        return state
    pairs = {(p, c) for p in p_set for c in c_set if p != c} | {(c, p) for p in p_set for c in c_set if p != c}
    added = frozenset(pairs) - state.linked_allocs
    if not added:
        return state
    next_linked = state.linked_allocs | added
    next_tainted = _propagate_tainted_allocs(state.tainted_allocs, next_linked)
    return _prune_class_members(replace(state, linked_allocs=next_linked, tainted_allocs=next_tainted))


def _bind_var(
    state: State,
    name: str,
    *,
    tainted: bool,
    carrier: bool = False,
    allocs: frozenset[int] = frozenset(),
    raw_import: bool = False,
    import_origin: tuple[str, str] | None = None,
    trusted_decorator: bool = False,
) -> State:
    cleaned_members = _strip_class_owner(state.class_members, name)
    next_containers = (state.tainted_containers | {name}) if carrier else (state.tainted_containers - {name})
    next_raw = (
        (state.raw_imports | {name})
        if (tainted and raw_import and not carrier)
        else (state.raw_imports - {name})
    )
    stripped_origins = frozenset(t for t in state.import_origins if t[0] != name)
    next_origins = (
        (stripped_origins | {(name, import_origin[0], import_origin[1])})
        if (tainted and raw_import and not carrier and import_origin is not None)
        else stripped_origins
    )
    next_trusted_dec = (
        (state.trusted_decorators | {name})
        if (tainted and trusted_decorator and not carrier)
        else (state.trusted_decorators - {name})
    )
    next_v_allocs = frozenset((v, aid) for (v, aid) in state.var_allocs if v != name) | frozenset(
        (name, aid) for aid in allocs
    )
    if tainted:
        return replace(
            state,
            imported=state.imported | {name},
            raw_imports=next_raw,
            import_origins=next_origins,
            trusted_decorators=next_trusted_dec,
            tainted_containers=next_containers,
            defined=state.defined - {name},
            deleted_vars=state.deleted_vars - {name},
            var_allocs=next_v_allocs,
            class_members=cleaned_members,
        )
    return _prune_class_members(
        replace(
            state,
            imported=state.imported - {name},
            raw_imports=next_raw,
            import_origins=next_origins,
            trusted_decorators=next_trusted_dec,
            tainted_containers=next_containers,
            defined=state.defined | {name},
            deleted_vars=state.deleted_vars - {name},
            var_allocs=next_v_allocs,
            class_members=cleaned_members,
            module_invalid_vars=(
                (state.module_invalid_vars - {name})
                if _CUR_SCOPE_KIND == "module"
                else state.module_invalid_vars
            ),
        )
    )


def _strip_raw_import_var(state: State, name: str | None) -> State:
    if name is None or (name not in state.raw_imports and name not in state.trusted_decorators):
        return state
    return replace(
        state,
        raw_imports=state.raw_imports - {name},
        import_origins=frozenset(t for t in state.import_origins if t[0] != name),
        trusted_decorators=state.trusted_decorators - {name},
    )


def _taint_carrier_var(
    state: State,
    name: str,
    receiver: str | None = None,
    exclude_allocs: frozenset[int] = frozenset(),
) -> State:
    if receiver is not None and name == receiver:
        return state
    s = _taint_allocs(state, _var_alloc_ids(state, name) - exclude_allocs)
    return replace(
        s,
        raw_imports=s.raw_imports - {name},
        import_origins=frozenset(t for t in s.import_origins if t[0] != name),
        trusted_decorators=s.trusted_decorators - {name},
        tainted_containers=s.tainted_containers | {name},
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
        return replace(
            state,
            tainted_attrs=state.tainted_attrs | {attr},
            tainted_container_attrs=next_c_attrs,
            defined_attrs=state.defined_attrs - {attr},
            deleted_attrs=state.deleted_attrs - {attr},
            attr_allocs=next_a_allocs,
        )
    return replace(
        state,
        tainted_attrs=state.tainted_attrs - {attr},
        tainted_container_attrs=next_c_attrs,
        defined_attrs=state.defined_attrs | {attr},
        deleted_attrs=state.deleted_attrs - {attr},
        attr_allocs=next_a_allocs,
    )


def _taint_carrier_attr(state: State, attr: str) -> State:
    s = _taint_allocs(state, _attr_alloc_ids(state, attr))
    return replace(s, tainted_container_attrs=s.tainted_container_attrs | {attr})


def _delete_var(state: State, name: str) -> State:
    return replace(
        state,
        imported=state.imported - {name},
        raw_imports=state.raw_imports - {name},
        import_origins=frozenset(t for t in state.import_origins if t[0] != name),
        trusted_decorators=state.trusted_decorators - {name},
        tainted_containers=state.tainted_containers - {name},
        defined=state.defined - {name},
        deleted_vars=state.deleted_vars | {name},
        var_allocs=frozenset((v, aid) for (v, aid) in state.var_allocs if v != name),
        class_members=_strip_class_owner(state.class_members, name),
    )


def _delete_attr(state: State, attr: str) -> State:
    return replace(
        state,
        tainted_attrs=state.tainted_attrs - {attr},
        tainted_container_attrs=state.tainted_container_attrs - {attr},
        defined_attrs=state.defined_attrs - {attr},
        deleted_attrs=state.deleted_attrs | {attr},
        attr_allocs=frozenset((a, aid) for (a, aid) in state.attr_allocs if a != attr),
    )


def _taint_module_var(
    state: State,
    name: str,
    *,
    allocs: frozenset[int] = frozenset(),
) -> State:
    s = replace(state, module_invalid_vars=state.module_invalid_vars | {name})
    if _CUR_SCOPE_KIND == "module":
        return _bind_var(s, name, tainted=True, carrier=True, allocs=allocs)
    return s


def _delete_module_var(state: State, name: str) -> State:
    s = replace(state, module_invalid_vars=state.module_invalid_vars | {name})
    if _CUR_SCOPE_KIND == "module":
        return _delete_var(s, name)
    return s


def _wipe_module_scope(state: State) -> State:
    if _CUR_SCOPE_KIND == "module":
        return replace(
            state,
            raw_imports=frozenset(),
            import_origins=frozenset(),
            trusted_decorators=frozenset(),
            defined=frozenset(),
            class_members=frozenset(),
            wildcard_imported=True,
            module_wiped=True,
        )
    return replace(
        state,
        wildcard_imported=True,
        module_wiped=True,
    )


def _locals_dict_allocs() -> frozenset[int]:
    if _CUR_SCOPE_KIND == "module":
        return frozenset({_GLOBALS_DICT_ALLOC_ID})
    if _CUR_SCOPE_KIND == "class" and _CUR_ENCLOSING_CLS_ID is not None:
        return frozenset({_CUR_ENCLOSING_CLS_ID})
    return frozenset()


def _current_module_names() -> frozenset[str]:
    if _TREE_FILE_PATH is None:
        return frozenset()
    names = {_TREE_FILE_PATH.stem}
    try:
        rel = _TREE_FILE_PATH.resolve().relative_to(root.resolve())
        parts = list(rel.with_suffix("").parts)
        if parts:
            names.add(".".join(parts))
            if parts[-1] == "__init__" and len(parts) > 1:
                names.add(".".join(parts[:-1]))
    except ValueError:
        pass
    return frozenset(names)


def _builtin_name_sentinel(name: str) -> frozenset[int]:
    if name in {"exec", "eval"}:
        return frozenset({_BUILTIN_EXEC_EVAL_ID})
    if name == "globals":
        return frozenset({_BUILTIN_GLOBALS_FN_ID})
    if name == "locals":
        return frozenset({_BUILTIN_LOCALS_FN_ID})
    if name == "vars":
        return frozenset({_BUILTIN_VARS_FN_ID})
    if name == "setattr":
        return frozenset({_BUILTIN_SETATTR_FN_ID})
    if name == "delattr":
        return frozenset({_BUILTIN_DELATTR_FN_ID})
    if name in {"getattr", "__import__"}:
        return frozenset({_BUILTIN_GETATTR_FN_ID})
    return frozenset()


def _expr_allocs(expr: ast.AST | None, state: State, receiver: str | None = None) -> frozenset[int]:
    """Over-approximate AST allocation IDs that expr may alias or contain."""
    if expr is None or isinstance(expr, ast.Constant):
        return frozenset()
    if isinstance(expr, ast.Name):
        v_aids = _var_alloc_ids(state, expr.id)
        if expr.id in state.imported and not v_aids:
            return frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
        if expr.id not in state.defined and expr.id not in state.imported:
            if state.wildcard_imported:
                return v_aids | frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
            bs = _builtin_name_sentinel(expr.id)
            if (
                bs
                or expr.id in _SAFE_BUILTIN_BASES
                or expr.id in _SAFE_BUILTIN_DECORATORS
                or expr.id in _PURE_BUILTIN_CALLS
                or expr.id
                in {
                    "open",
                    "isinstance",
                    "issubclass",
                    "hasattr",
                    "hash",
                    "id",
                    "repr",
                    "type",
                    "object",
                    "property",
                    "cached_property",
                    "builtins",
                    "__builtins__",
                }
            ):
                return v_aids | bs
            return v_aids | frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
        return v_aids
    if isinstance(expr, ast.Attribute):
        if expr.attr in {"__globals__", "f_globals"}:
            return frozenset({_GLOBALS_DICT_ALLOC_ID})
        if expr.attr == "f_locals":
            return _locals_dict_allocs()
        if expr.attr == "__dict__":
            if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
                return frozenset({_SELF_DICT_ALLOC_ID})
            inner_aids = _expr_allocs(expr.value, state, receiver)
            return inner_aids | _inst_to_cls_ids(inner_aids)
        sent = (
            _builtin_name_sentinel(expr.attr)
            if (
                not isinstance(expr.value, ast.Name)
                or expr.value.id in {"builtins", "__builtins__"}
                or expr.value.id in state.imported
            )
            else frozenset()
        )
        if (
            isinstance(expr.value, ast.Name)
            and expr.value.id in {"object", "type", "builtins", "__builtins__"}
            and expr.attr == "__setattr__"
        ):
            sent = sent | frozenset({_BUILTIN_SETATTR_FN_ID})
        elif (
            isinstance(expr.value, ast.Name)
            and expr.value.id in {"object", "type", "builtins", "__builtins__"}
            and expr.attr == "__delattr__"
        ):
            sent = sent | frozenset({_BUILTIN_DELATTR_FN_ID})
        elif (
            isinstance(expr.value, ast.Name)
            and expr.value.id in {"dict", "list", "set"}
            and expr.attr in _CONTAINER_MUTATOR_METHODS
        ):
            sent = sent | frozenset({_UNBOUND_MUTATOR_FN_ID})
        base_mod_aids = _expr_allocs(expr.value, state, receiver)
        if base_mod_aids == frozenset({_CONTEXTLIB_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["contextlib"]}):
            if expr.attr in {"nullcontext", "closing", "redirect_stdout", "redirect_stderr"}:
                return frozenset(
                    {
                        _NONSUPPRESSING_CM_FN_ID,
                        _STDLIB_CM_CANONICAL_IDS[("contextlib", expr.attr)],
                    }
                )
            if expr.attr == "contextmanager":
                return frozenset(
                    {
                        _CONTEXTMANAGER_DEC_ID,
                        _STDLIB_CONTEXTMANAGER_CANONICAL_ID,
                    }
                )
            sub_cm_ids = _stdlib_mod_attr_cm_ids("contextlib", expr.attr) - frozenset(
                {_STDLIB_MOD_CANONICAL_IDS["contextlib"]}
            )
            return sub_cm_ids | frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
        if base_mod_aids == frozenset({_TEMPFILE_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["tempfile"]}):
            if expr.attr in {"TemporaryDirectory", "NamedTemporaryFile"}:
                return frozenset(
                    {
                        _NONSUPPRESSING_CM_FN_ID,
                        _STDLIB_CM_CANONICAL_IDS[("tempfile", expr.attr)],
                    }
                )
            sub_tf_ids = _stdlib_mod_attr_cm_ids("tempfile", expr.attr) - frozenset(
                {_STDLIB_MOD_CANONICAL_IDS["tempfile"]}
            )
            return sub_tf_ids | frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
        if base_mod_aids == frozenset({_ABC_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["abc"]}):
            return _STDLIB_MOD_OWNED_CM_IDS["abc"] | frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
        if base_mod_aids == frozenset({_IO_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["io"]}):
            return _STDLIB_MOD_OWNED_CM_IDS["io"] | frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
        if expr.attr == "__class__":
            if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
                return _attr_alloc_ids(state, "__class__") | sent
            inst_cids = _inst_to_cls_ids(base_mod_aids)
            if inst_cids:
                return inst_cids | (base_mod_aids & _ALL_STDLIB_CM_IDS) | sent
        if expr.attr in _CONTAINER_MUTATOR_METHODS:
            val_aids = _propagate_tainted_allocs(base_mod_aids, state.linked_allocs)
            if _GLOBALS_DICT_ALLOC_ID in val_aids or _is_globals_dict_expr(expr.value):
                sent = sent | frozenset({_BOUND_GLOBALS_MUTATOR_ID})
            cls_owner_aids = (val_aids & _TREE_CLS_IDS) | _inst_to_cls_ids(val_aids)
            if cls_owner_aids:
                sent = sent | frozenset({_BOUND_CLS_METHOD_MARKER_ID}) | cls_owner_aids
        if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
            return _attr_alloc_ids(state, expr.attr) | sent
        attr_cls_owners = (base_mod_aids & _TREE_CLS_IDS) | _inst_to_cls_ids(base_mod_aids)
        if attr_cls_owners:
            member_defs = frozenset(
                aid
                for (cid, m_name, aid) in state.cls_member_def_allocs
                if cid in attr_cls_owners and m_name == expr.attr
            )
            non_def_passthrough = frozenset(
                aid
                for aid in base_mod_aids
                if aid not in _TREE_DEF_IDS
                and aid not in _TREE_CLS_IDS
                and not (aid < -100 and (-aid) in _TREE_CLS_IDS)
            )
            return member_defs | non_def_passthrough | sent
        return (
            frozenset(
                aid
                for aid in base_mod_aids
                if aid not in _TREE_CLS_IDS and not (aid < -100 and (-aid) in _TREE_CLS_IDS)
            )
            | sent
        )
    if isinstance(expr, ast.Subscript):
        sub_sent = frozenset()
        if isinstance(expr.value, ast.Name) and expr.value.id == "__builtins__":
            if isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, str):
                sub_sent = _builtin_name_sentinel(expr.slice.value)
            else:
                sub_sent = _ALL_REFLECTIVE_SENTINELS
        elif (isinstance(expr.value, ast.Attribute) and expr.value.attr == "modules") or (
            isinstance(expr.value, ast.Name)
            and expr.value.id == "modules"
            and expr.value.id in state.imported
        ):
            if not (
                isinstance(expr.slice, ast.Constant)
                and isinstance(expr.slice.value, str)
                and expr.slice.value not in _current_module_names()
            ):
                sub_sent = frozenset({_GLOBALS_DICT_ALLOC_ID})
        if isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, str):
            sub_cls_owners = _dict_owner_cls_allocs(expr.value, state, receiver)
            if sub_cls_owners:
                sub_member_defs = frozenset(
                    aid
                    for (cid, m_name, aid) in state.cls_member_def_allocs
                    if cid in sub_cls_owners and m_name == expr.slice.value
                )
                sub_non_def = frozenset(
                    aid
                    for aid in _expr_allocs(expr.value, state, receiver)
                    if aid not in _TREE_DEF_IDS
                    and aid not in _TREE_CLS_IDS
                    and not (aid < -100 and (-aid) in _TREE_CLS_IDS)
                )
                return sub_member_defs | sub_non_def | sub_sent
        return _expr_allocs(expr.value, state, receiver) | sub_sent
    if isinstance(expr, (ast.Starred, ast.Await)):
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
            _expr_allocs(sub, state, receiver)
            for sub in ast.walk(expr)
            if isinstance(sub, ast.Name)
        ]
        return frozenset({id(expr)}).union(*sub_allocs)
    if isinstance(expr, ast.Call):
        fn_raw_allocs = _propagate_tainted_allocs(_expr_allocs(expr.func, state, receiver), state.linked_allocs)
        if _BUILTIN_GLOBALS_FN_ID in fn_raw_allocs:
            return frozenset({_GLOBALS_DICT_ALLOC_ID})
        if _BUILTIN_LOCALS_FN_ID in fn_raw_allocs:
            return _locals_dict_allocs()
        if _BUILTIN_VARS_FN_ID in fn_raw_allocs:
            if not expr.args and not expr.keywords:
                return _locals_dict_allocs()
            if len(expr.args) == 1 and not expr.keywords:
                if receiver is not None and isinstance(expr.args[0], ast.Name) and expr.args[0].id == receiver:
                    return frozenset({_SELF_DICT_ALLOC_ID})
                inner_aids = _expr_allocs(expr.args[0], state, receiver)
                return inner_aids | _inst_to_cls_ids(inner_aids)
        if isinstance(expr.func, ast.Name) and expr.func.id not in state.defined:
            if expr.func.id == "globals":
                return frozenset({_GLOBALS_DICT_ALLOC_ID})
            if expr.func.id == "locals":
                return _locals_dict_allocs()
            if expr.func.id == "vars":
                if not expr.args and not expr.keywords:
                    return _locals_dict_allocs()
                if len(expr.args) == 1 and not expr.keywords:
                    if receiver is not None and isinstance(expr.args[0], ast.Name) and expr.args[0].id == receiver:
                        return frozenset({_SELF_DICT_ALLOC_ID})
                    inner_aids = _expr_allocs(expr.args[0], state, receiver)
                    return inner_aids | _inst_to_cls_ids(inner_aids)
        mod_lookup_sent = frozenset()
        if (
            (isinstance(expr.func, ast.Name) and expr.func.id in {"__import__", "import_module"})
            or (isinstance(expr.func, ast.Attribute) and expr.func.attr in {"__import__", "import_module"})
            or (
                isinstance(expr.func, ast.Attribute)
                and (
                    expr.func.attr in {"get", "pop", "setdefault", "values", "items", "copy"}
                )
                and (
                    (isinstance(expr.func.value, ast.Attribute) and expr.func.value.attr == "modules")
                    or (
                        isinstance(expr.func.value, ast.Name)
                        and expr.func.value.id == "modules"
                        and expr.func.value.id in state.imported
                    )
                )
            )
            or (isinstance(expr.func, ast.Name) and expr.func.id == "getmodule")
            or (isinstance(expr.func, ast.Attribute) and expr.func.attr == "getmodule")
        ):
            if not (
                expr.args
                and isinstance(expr.args[0], ast.Constant)
                and isinstance(expr.args[0].value, str)
                and expr.args[0].value not in _current_module_names()
            ):
                mod_lookup_sent = frozenset({_GLOBALS_DICT_ALLOC_ID})
        if (
            isinstance(expr.func, ast.Name)
            and expr.func.id == "type"
            and len(expr.args) == 1
            and not expr.keywords
            and "type" not in state.defined
            and "type" not in state.imported
        ):
            if receiver is not None and isinstance(expr.args[0], ast.Name) and expr.args[0].id == receiver:
                return _attr_alloc_ids(state, "__class__")
            t_arg = _expr_allocs(expr.args[0], state, receiver)
            t_cids = _inst_to_cls_ids(t_arg)
            if t_cids or (t_arg & _ALL_STDLIB_CM_IDS):
                return t_cids | (t_arg & _ALL_STDLIB_CM_IDS)
        if (
            (
                (isinstance(expr.func, ast.Name) and expr.func.id == "getattr" and "getattr" not in state.defined)
                or (_BUILTIN_GETATTR_FN_ID in fn_raw_allocs)
            )
            and len(expr.args) in {2, 3}
            and not expr.keywords
            and isinstance(expr.args[1], ast.Constant)
            and isinstance(expr.args[1].value, str)
        ):
            ga_raw = _expr_allocs(expr.args[0], state, receiver)
            ga_cls = (ga_raw & _TREE_CLS_IDS) | _inst_to_cls_ids(ga_raw)
            if ga_cls:
                ga_defs = frozenset(
                    aid
                    for (cid, m_name, aid) in state.cls_member_def_allocs
                    if cid in ga_cls and m_name == expr.args[1].value
                )
                ga_non_def = frozenset(
                    aid
                    for aid in ga_raw
                    if aid not in _TREE_DEF_IDS
                    and aid not in _TREE_CLS_IDS
                    and not (aid < -100 and (-aid) in _TREE_CLS_IDS)
                )
                ga_default = _expr_allocs(expr.args[2], state, receiver) if len(expr.args) == 3 else frozenset()
                return ga_defs | ga_non_def | ga_default
        if (
            not _TREE_TOUCHES_BUILTINS
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "open"
            and "open" not in state.imported
            and "open" not in state.defined
            and "open" not in state.tainted_containers
            and not state.wildcard_imported
            and _STDLIB_MOD_CANONICAL_IDS["io"] not in state.mutated_cm_allocs
        ):
            return frozenset({_NONSUPPRESSING_CM_OBJ_ID})
        raw_fn_only = _expr_allocs(expr.func, state, receiver)
        if (
            _CONTEXTMANAGER_DEC_ID in raw_fn_only
            and all(
                aid == _CONTEXTMANAGER_DEC_ID
                or (
                    aid in _ALL_STDLIB_CM_IDS
                    and aid not in state.mutated_cm_allocs
                    and aid not in state.wiped_member_allocs
                )
                for aid in raw_fn_only
            )
            and len(expr.args) == 1
            and not expr.keywords
        ):
            gen_aids = _expr_allocs(expr.args[0], state, receiver)
            if (
                gen_aids
                and gen_aids.issubset(state.nonsuppressing_raw_gen_fn_ids)
                and not (gen_aids & (state.mutated_cm_allocs | state.wiped_member_allocs))
            ):
                return frozenset({_NONSUPPRESSING_CM_FN_ID, _STDLIB_GEN_CM_CLS_CANONICAL_ID}) | gen_aids
        if _NONSUPPRESSING_CM_FN_ID in raw_fn_only and all(
            aid == _NONSUPPRESSING_CM_FN_ID
            or aid in _ALL_STDLIB_CM_IDS
            or aid in (state.nonsuppressing_cm_fn_ids | state.nonsuppressing_raw_gen_fn_ids)
            for aid in raw_fn_only
        ):
            tracked_fn_ids = frozenset(
                aid for aid in raw_fn_only if aid > 0 and aid in (_TREE_DEF_IDS | _ALL_STDLIB_CM_IDS)
            )
            return frozenset({_NONSUPPRESSING_CM_OBJ_ID}) | tracked_fn_ids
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
        raw_fn_allocs = _expr_allocs(expr.func, state, receiver)
        direct_cls = raw_fn_allocs & _TREE_CLS_IDS
        allowed_cls_aids = frozenset(
            aid for (cid, aid) in state.nonsuppressing_cls_allocs if cid in direct_cls
        )
        if (
            direct_cls
            and direct_cls.issubset(state.nonsuppressing_cls_ids)
            and raw_fn_allocs.issubset(allowed_cls_aids)
        ):
            direct_inst_sent = frozenset(-cid for cid in direct_cls)
            cls_protocol_fn_ids = frozenset(
                aid
                for (cid, m_name, aid) in state.cls_member_def_allocs
                if cid in direct_cls and m_name in _CM_PROTOCOL_MEMBER_NAMES
            )
            return frozenset({_NONSUPPRESSING_CM_OBJ_ID}) | direct_inst_sent | cls_protocol_fn_ids
        instantiated_cls = _propagate_tainted_allocs(raw_fn_allocs, state.linked_allocs) & _TREE_CLS_IDS
        inst_sent = frozenset(-cid for cid in instantiated_cls)
        fn_part_allocs = frozenset(
            aid
            for aid in raw_fn_allocs
            if aid not in _TREE_CLS_IDS and not (aid < -100 and (-aid) in _TREE_CLS_IDS)
        )
        arg_parts = list(expr.args) + [kw.value for kw in expr.keywords]
        return (
            frozenset({id(expr)})
            | inst_sent
            | mod_lookup_sent
            | fn_part_allocs
            | frozenset().union(*(_expr_allocs(p, state, receiver) for p in arg_parts))
        )
    if isinstance(expr, ast.IfExp):
        return _expr_allocs(expr.body, state, receiver) | _expr_allocs(expr.orelse, state, receiver)
    if isinstance(expr, ast.BoolOp):
        return frozenset().union(*(_expr_allocs(v, state, receiver) for v in expr.values))
    if isinstance(expr, ast.BinOp):
        return _expr_allocs(expr.left, state, receiver) | _expr_allocs(expr.right, state, receiver)
    if isinstance(expr, ast.UnaryOp):
        return _expr_allocs(expr.operand, state, receiver)
    return frozenset()


def _inst_to_cls_ids(aids: Iterable[int]) -> frozenset[int]:
    return frozenset(-aid for aid in aids if aid < -100 and (-aid) in _TREE_CLS_IDS)


def _owner_cls_or_inst_allocs(expr: ast.AST, state: State, receiver: str | None) -> frozenset[int]:
    raw = _propagate_tainted_allocs(_expr_allocs(expr, state, receiver), state.linked_allocs)
    return (raw & _TREE_CLS_IDS) | _inst_to_cls_ids(raw)


def _is_self_dict_expr(expr: ast.AST, state: State, receiver: str | None) -> bool:
    if receiver is None:
        return False
    if (
        isinstance(expr, ast.Attribute)
        and expr.attr == "__dict__"
        and isinstance(expr.value, ast.Name)
        and expr.value.id == receiver
    ):
        return True
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "vars"
        and len(expr.args) == 1
        and not expr.keywords
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id == receiver
        and expr.func.id not in state.defined
    ):
        return True
    aids = _propagate_tainted_allocs(_expr_allocs(expr, state, receiver), state.linked_allocs)
    return _SELF_DICT_ALLOC_ID in aids


def _taint_expr_member_chains(
    expr: ast.AST,
    state: State,
    receiver: str | None,
    *,
    include_instances: bool = False,
) -> State:
    """Invalidate class members along any Attribute/Subscript chain mutated or deleted."""
    cur_e = expr
    cur_s = state
    while isinstance(cur_e, (ast.Attribute, ast.Subscript)):
        if isinstance(cur_e, ast.Attribute):
            if receiver is not None and isinstance(cur_e.value, ast.Name) and cur_e.value.id == receiver:
                return cur_s
            owner_aids = (
                _owner_cls_or_inst_allocs(cur_e.value, cur_s, receiver)
                if include_instances
                else _expr_allocs(cur_e.value, cur_s, receiver)
            )
            cur_s = _taint_member_allocs(cur_s, owner_aids, cur_e.attr)
        cur_e = cur_e.value
    return cur_s


def _is_globals_dict_expr(
    expr: ast.AST,
    state: State | None = None,
    receiver: str | None = None,
) -> bool:
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        if expr.func.id == "globals" and (state is None or expr.func.id not in state.defined):
            return True
        if (
            expr.func.id == "locals"
            and _CUR_SCOPE_KIND == "module"
            and (state is None or expr.func.id not in state.defined)
        ):
            return True
        if (
            expr.func.id == "vars"
            and not expr.args
            and not expr.keywords
            and _CUR_SCOPE_KIND == "module"
            and (state is None or expr.func.id not in state.defined)
        ):
            return True
    if isinstance(expr, ast.Attribute) and expr.attr in {"__globals__", "f_globals"}:
        return True
    if isinstance(expr, ast.Attribute) and expr.attr == "f_locals" and _CUR_SCOPE_KIND == "module":
        return True
    if state is not None:
        aids = _propagate_tainted_allocs(_expr_allocs(expr, state, receiver), state.linked_allocs)
        if _GLOBALS_DICT_ALLOC_ID in aids:
            return True
    return False


def _dict_owner_cls_allocs(expr: ast.AST, state: State, receiver: str | None) -> frozenset[int]:
    return _propagate_tainted_allocs(_expr_allocs(expr, state, receiver), state.linked_allocs) & _TREE_CLS_IDS


def _update_cls_member_def_allocs(
    state: State,
    cls_owners: frozenset[int],
    attr_name: str,
    val_allocs: frozenset[int],
    def_node_ids: frozenset[int],
) -> State:
    if not cls_owners:
        return state
    def_vals = val_allocs & def_node_ids
    base = (
        frozenset(
            t
            for t in state.cls_member_def_allocs
            if not (t[0] in cls_owners and t[1] == attr_name)
        )
        if len(cls_owners) == 1
        else state.cls_member_def_allocs
    )
    updated = base | frozenset((cid, attr_name, aid) for cid in cls_owners for aid in def_vals)
    if updated == state.cls_member_def_allocs:
        return state
    return replace(state, cls_member_def_allocs=updated)


def _record_cm_dunder_mutation(
    state: State,
    target_expr: ast.AST,
    attr_or_key: ast.AST | str | None,
    receiver: str | None,
    def_node_ids: frozenset[int],
    *,
    is_dict_target: bool = False,
) -> State:
    key_name: str | None = None
    if isinstance(attr_or_key, str):
        key_name = attr_or_key
        hits = _is_cm_dunder_or_stdlib_attr(key_name)
    elif isinstance(attr_or_key, ast.Constant) and isinstance(attr_or_key.value, str):
        key_name = attr_or_key.value
        hits = _is_cm_dunder_or_stdlib_attr(key_name)
    else:
        hits = True
    raw_target_aids = _expr_allocs(target_expr, state, receiver)
    hit_mod_sents = [s for s in _STDLIB_MOD_SENTINEL_TO_NAME if s in raw_target_aids]
    if not hits and not hit_mod_sents:
        return state
    tracked = def_node_ids | _ALL_STDLIB_CM_IDS
    mod_cids_for_sents = frozenset(
        _STDLIB_MOD_CANONICAL_IDS[_STDLIB_MOD_SENTINEL_TO_NAME[s]] for s in hit_mod_sents
    )
    owners = (
        (
            (
                _dict_owner_cls_allocs(target_expr, state, receiver)
                if is_dict_target
                else _owner_cls_or_inst_allocs(target_expr, state, receiver)
            )
            | ((raw_target_aids & tracked) - mod_cids_for_sents)
        )
        if hits
        else frozenset()
    )
    for mod_sent in hit_mod_sents:
        mod_name = _STDLIB_MOD_SENTINEL_TO_NAME[mod_sent]
        owners = owners | _stdlib_mod_attr_cm_ids(mod_name, key_name)
    if not owners or owners.issubset(state.mutated_cm_allocs):
        return state
    return replace(state, mutated_cm_allocs=state.mutated_cm_allocs | owners)
def _resolve_import_from_path(cur_file: Path | None, module: str | None, level: int) -> str | None:
    if level == 0:
        if not module:
            return None
        base = root / Path(*module.split("."))
    else:
        if cur_file is None:
            return None
        anchor = cur_file.parent
        for _ in range(level - 1):
            anchor = anchor.parent
        base = (anchor / Path(*module.split("."))) if module else anchor
    for cand in (base.with_suffix(".py"), base / "__init__.py"):
        if cand.is_file():
            try:
                return str(cand.resolve().relative_to(root.resolve()))
            except ValueError:
                return None
    return None


def _collect_all_stored_or_deleted_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            names.add(sub.attr)
        elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(sub.name)
        elif isinstance(sub, (ast.Import, ast.ImportFrom)):
            for alias in sub.names:
                if alias.name != "*":
                    names.add(
                        alias.asname
                        or (alias.name.split(".")[0] if isinstance(sub, ast.Import) else alias.name)
                    )
        elif isinstance(sub, ast.ExceptHandler) and sub.name:
            names.add(sub.name)
        elif hasattr(ast, "MatchAs") and isinstance(sub, (ast.MatchAs, ast.MatchStar)) and sub.name:
            names.add(sub.name)
        elif hasattr(ast, "MatchMapping") and isinstance(sub, ast.MatchMapping) and sub.rest:
            names.add(sub.rest)
        elif hasattr(ast, "TypeAlias") and isinstance(sub, ast.TypeAlias) and isinstance(sub.name, ast.Name):
            names.add(sub.name.id)
    return names


def _verified_policy_table_key_names(mod_path: Path, table_sym: str) -> frozenset[str] | None:
    cache_key = (mod_path, table_sym)
    if cache_key in _POLICY_TABLE_KEYS_CACHE:
        return _POLICY_TABLE_KEYS_CACHE[cache_key]
    if mod_path in _ACTIVE_SYMBOL_FILES:
        return None
    if table_sym not in _MANIFEST_DECLARED_PY_SYMBOLS.get(mod_path, set()):
        _POLICY_TABLE_KEYS_CACHE[cache_key] = None
        return None
    if mod_path not in py_cache:
        py_cache[mod_path] = defined_python_symbols(mod_path)
    defined_syms = py_cache[mod_path]
    if table_sym not in defined_syms:
        _POLICY_TABLE_KEYS_CACHE[cache_key] = None
        return None
    mod_tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    global_declared: set[str] = set()
    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(mod_tree):
        if isinstance(parent, ast.Global):
            global_declared.update(parent.names)
        if isinstance(parent, ast.Name) and parent.id in (
            _MUTATING_REFLECTIVE_CALLS | {"__builtins__", "__import__", "import_module", "getmodule"}
        ):
            _POLICY_TABLE_KEYS_CACHE[cache_key] = None
            return None
        if isinstance(parent, ast.Attribute) and parent.attr in {
            "__globals__",
            "f_globals",
            "f_locals",
            "__dict__",
            "__setattr__",
            "__delattr__",
            "modules",
            "import_module",
            "__import__",
            "getmodule",
        }:
            _POLICY_TABLE_KEYS_CACHE[cache_key] = None
            return None
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent
    if table_sym in global_declared:
        _POLICY_TABLE_KEYS_CACHE[cache_key] = None
        return None

    top_body_set = set(mod_tree.body)
    for node in ast.walk(mod_tree):
        if not (isinstance(node, ast.Name) and node.id == table_sym):
            continue
        par = parent_map.get(node)
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            is_top_assign = (
                isinstance(par, ast.Assign)
                and par in top_body_set
                and len(par.targets) == 1
                and par.targets[0] is node
            ) or (
                isinstance(par, ast.AnnAssign)
                and par in top_body_set
                and par.target is node
                and par.value is not None
            )
            if not is_top_assign:
                _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                return None
        elif isinstance(node.ctx, ast.Load):
            gpar = parent_map.get(par) if par is not None else None
            allowed_read = (
                (isinstance(par, ast.Subscript) and par.value is node and isinstance(par.ctx, ast.Load))
                or (
                    isinstance(par, ast.Attribute)
                    and par.value is node
                    and isinstance(par.ctx, ast.Load)
                    and par.attr in {"get", "keys", "values", "items", "copy"}
                    and isinstance(gpar, ast.Call)
                    and gpar.func is par
                )
                or (
                    isinstance(par, ast.Compare)
                    and node in par.comparators
                    and all(isinstance(op, (ast.In, ast.NotIn)) for op in par.ops)
                )
                or (
                    isinstance(par, ast.Call)
                    and isinstance(par.func, ast.Name)
                    and par.func.id in {"len", "iter", "tuple", "frozenset"}
                    and par.args == [node]
                    and not par.keywords
                )
                or (isinstance(par, (ast.For, ast.AsyncFor)) and par.iter is node)
            )
            if not allowed_read:
                _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                return None

    live_scalars: dict[str, int | float | str] = {}
    constructed_keys: set[int | float | str] | None = None
    for s in mod_tree.body:
        has_named_expr = any(isinstance(sub, ast.NamedExpr) for sub in ast.walk(s))
        simple_pair: tuple[str, ast.AST] | None = None
        if not has_named_expr:
            if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
                simple_pair = (s.targets[0].id, s.value)
            elif isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is not None:
                simple_pair = (s.target.id, s.value)

        if simple_pair is not None:
            t_name, val = simple_pair
            if t_name == table_sym:
                if (
                    constructed_keys is not None
                    or not isinstance(val, ast.Dict)
                    or len(val.keys) < 2
                    or any(k is None for k in val.keys)
                ):
                    _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                    return None
                snap_keys: set[int | float | str] = set()
                for k_node, v_node in zip(val.keys, val.values):
                    if not isinstance(v_node, ast.Constant) or not isinstance(
                        v_node.value, (int, float, str, bool)
                    ):
                        _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                        return None
                    if (
                        isinstance(k_node, ast.Constant)
                        and isinstance(k_node.value, (int, float, str))
                        and not isinstance(k_node.value, bool)
                    ):
                        snap_keys.add(k_node.value)
                    elif isinstance(k_node, ast.Name) and k_node.id in live_scalars:
                        snap_keys.add(live_scalars[k_node.id])
                    else:
                        _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                        return None
                constructed_keys = snap_keys
                live_scalars.pop(t_name, None)
            elif (
                t_name not in global_declared
                and t_name in defined_syms
                and isinstance(val, ast.Constant)
                and isinstance(val.value, (int, float, str))
                and not isinstance(val.value, bool)
            ):
                live_scalars[t_name] = val.value
            else:
                live_scalars.pop(t_name, None)
        else:
            if any(
                isinstance(sub, ast.ImportFrom) and any(a.name == "*" for a in sub.names)
                for sub in ast.walk(s)
            ):
                _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                return None
            if isinstance(s, (ast.Return, ast.Raise)) or (
                isinstance(s, ast.Assert)
                and isinstance(s.test, ast.Constant)
                and not bool(s.test.value)
            ):
                _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                return None
            touched = _collect_all_stored_or_deleted_names(s)
            if table_sym in touched:
                _POLICY_TABLE_KEYS_CACHE[cache_key] = None
                return None
            for nm in touched:
                live_scalars.pop(nm, None)

    if constructed_keys is None:
        _POLICY_TABLE_KEYS_CACHE[cache_key] = None
        return None
    valid_key_syms = frozenset(
        name
        for name, final_val in live_scalars.items()
        if name in defined_syms and name not in global_declared and final_val in constructed_keys
    )
    _POLICY_TABLE_KEYS_CACHE[cache_key] = valid_key_syms
    return valid_key_syms


def _compute_readonly_vars(mod_tree: ast.Module) -> frozenset[str]:
    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(mod_tree):
        if isinstance(parent, ast.Name) and parent.id in (_MUTATING_REFLECTIVE_CALLS | {"__builtins__"}):
            return frozenset()
        if isinstance(parent, ast.Attribute) and parent.attr in {
            "__globals__",
            "f_globals",
            "f_locals",
            "__dict__",
        }:
            return frozenset()
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent
    candidates: set[str] = set()
    disqualified: set[str] = set()
    for node in ast.walk(mod_tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    candidates.add(alias.asname or alias.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            par = parent_map.get(node)
            gpar = parent_map.get(par) if par is not None else None
            allowed_read = (
                (isinstance(par, ast.Subscript) and par.value is node and isinstance(par.ctx, ast.Load))
                or (
                    isinstance(par, ast.Attribute)
                    and par.value is node
                    and isinstance(par.ctx, ast.Load)
                    and par.attr in {"get", "keys", "values", "items", "copy"}
                    and isinstance(gpar, ast.Call)
                    and gpar.func is par
                )
                or (
                    isinstance(par, ast.Compare)
                    and node in par.comparators
                    and all(isinstance(op, (ast.In, ast.NotIn)) for op in par.ops)
                )
                or (
                    isinstance(par, ast.Call)
                    and isinstance(par.func, ast.Name)
                    and par.func.id in {"len", "iter", "tuple", "frozenset"}
                    and par.args == [node]
                    and not par.keywords
                )
                or (isinstance(par, (ast.For, ast.AsyncFor)) and par.iter is node)
            )
            if not allowed_read:
                disqualified.add(node.id)
    return frozenset(candidates - disqualified)


def _resolve_manifest_policy_lookup(
    table_var: str,
    key_var: str,
    state: State,
) -> tuple[str, str] | None:
    if table_var not in _TREE_READONLY_VARS:
        return None
    t_matches = [(rel, orig) for (loc, rel, orig) in state.import_origins if loc == table_var]
    k_matches = [(rel, orig) for (loc, rel, orig) in state.import_origins if loc == key_var]
    if len(t_matches) != 1 or len(k_matches) != 1:
        return None
    (t_rel, t_orig), (k_rel, k_orig) = t_matches[0], k_matches[0]
    if t_rel != k_rel or t_orig == k_orig:
        return None
    mod_path = (root / t_rel).resolve()
    valid_keys = _verified_policy_table_key_names(mod_path, t_orig)
    if valid_keys is None or k_orig not in valid_keys:
        return None
    return t_orig, k_orig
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
    if not isinstance(expr, (ast.Tuple, ast.List, ast.Set, ast.Dict)) and bool(
        _expr_allocs(expr, state, receiver) & state.tainted_allocs
    ):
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
    """True unless expr is a positively verified local operative value construction."""
    if expr is None:
        return True
    if alias_memo is not None and id(expr) in alias_memo:
        return alias_memo[id(expr)]
    if _is_tainted_carrier_expr(expr, state, receiver, alias_memo, seq_memo):
        return True
    if isinstance(expr, ast.Constant):
        return False
    if isinstance(expr, ast.Slice):
        return any(
            part is not None and _is_imported_alias_expr(part, state, receiver, alias_memo, seq_memo)
            for part in (expr.lower, expr.upper, expr.step)
        )
    if isinstance(expr, ast.Name):
        return (
            expr.id in state.imported
            or expr.id in state.tainted_containers
            or expr.id not in state.defined
        )
    if isinstance(expr, ast.Attribute):
        if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
            return (
                expr.attr not in state.defined_attrs
                or expr.attr in state.tainted_attrs
                or expr.attr in state.tainted_container_attrs
            )
        return True
    if isinstance(expr, ast.Starred):
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return any(_is_imported_alias_expr(e, state, receiver, alias_memo, seq_memo) for e in expr.elts)
    if isinstance(expr, ast.Dict):
        parts = [k for k in expr.keys if k is not None] + [v for v in expr.values if v is not None]
        return any(_is_imported_alias_expr(p, state, receiver, alias_memo, seq_memo) for p in parts)
    if isinstance(expr, ast.Call):
        if not (
            isinstance(expr.func, ast.Name)
            and expr.func.id in _PURE_BUILTIN_CALLS
            and expr.func.id not in state.imported
            and expr.func.id not in state.defined
            and expr.func.id not in state.tainted_containers
            and not state.wildcard_imported
        ):
            return True
        call_args = list(expr.args) + [kw.value for kw in expr.keywords]
        return any(_is_imported_alias_expr(a, state, receiver, alias_memo, seq_memo) for a in call_args)
    if isinstance(expr, ast.Subscript):
        is_symbolic_grade_lookup = (
            isinstance(expr.value, ast.Name)
            and isinstance(expr.slice, ast.Name)
            and expr.value.id in state.raw_imports
            and expr.slice.id in state.raw_imports
            and expr.value.id != expr.slice.id
            and not _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
            and not _is_tainted_carrier_expr(expr.slice, state, receiver, alias_memo, seq_memo)
            and _resolve_manifest_policy_lookup(expr.value.id, expr.slice.id, state) is not None
        )
        if is_symbolic_grade_lookup:
            return False
        return (
            _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(expr.value, state, receiver, alias_memo, seq_memo)
            or _is_imported_alias_expr(expr.slice, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(expr.slice, state, receiver, alias_memo, seq_memo)
        )
    if isinstance(expr, ast.UnaryOp):
        return _is_imported_alias_expr(expr.operand, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.BinOp):
        return _is_imported_alias_expr(
            expr.left, state, receiver, alias_memo, seq_memo
        ) or _is_imported_alias_expr(expr.right, state, receiver, alias_memo, seq_memo)
    if isinstance(expr, ast.Compare):
        parts = [expr.left] + list(expr.comparators)
        return any(_is_imported_alias_expr(p, state, receiver, alias_memo, seq_memo) for p in parts)
    if isinstance(expr, ast.FormattedValue):
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo) or (
            expr.format_spec is not None
            and _is_imported_alias_expr(expr.format_spec, state, receiver, alias_memo, seq_memo)
        )
    if isinstance(expr, ast.JoinedStr):
        return any(_is_imported_alias_expr(v, state, receiver, alias_memo, seq_memo) for v in expr.values)
    if isinstance(expr, ast.IfExp):
        return _is_imported_alias_expr(expr.body, state, receiver, alias_memo, seq_memo) or _is_imported_alias_expr(
            expr.orelse, state, receiver, alias_memo, seq_memo
        )
    if isinstance(expr, ast.BoolOp):
        return any(_is_imported_alias_expr(v, state, receiver, alias_memo, seq_memo) for v in expr.values)
    if isinstance(expr, ast.NamedExpr):
        return _is_imported_alias_expr(expr.value, state, receiver, alias_memo, seq_memo)
    return True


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
    if isinstance(expr, ast.Attribute):
        if receiver is not None and isinstance(expr.value, ast.Name) and expr.value.id == receiver:
            return expr.attr in state.tainted_attrs or expr.attr in state.tainted_container_attrs
        if expr.attr.startswith("__"):
            return True
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in _REFLECTIVE_CALLS:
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
    raw_imp = (inner.raw_imports - comp_locals) | (outer.raw_imports & comp_locals)
    imp_orig = frozenset(t for t in inner.import_origins if t[0] not in comp_locals) | frozenset(
        t for t in outer.import_origins if t[0] in comp_locals
    )
    t_decs = (inner.trusted_decorators - comp_locals) | (outer.trusted_decorators & comp_locals)
    t_cont = (inner.tainted_containers - comp_locals) | (outer.tainted_containers & comp_locals)
    del_v = (inner.deleted_vars - comp_locals) | (outer.deleted_vars & comp_locals)
    v_alloc = frozenset((v, aid) for (v, aid) in inner.var_allocs if v not in comp_locals) | frozenset(
        (v, aid) for (v, aid) in outer.var_allocs if v in comp_locals
    )
    dfn_base = outer.defined if is_genexp else inner.defined
    dfn = ((dfn_base - comp_locals) | (outer.defined & comp_locals)) - imp - del_v
    kept_raw = raw_imp - t_cont - dfn - del_v
    return _prune_class_members(
        replace(
            inner,
            imported=imp,
            raw_imports=kept_raw,
            import_origins=frozenset(t for t in imp_orig if t[0] in kept_raw),
            trusted_decorators=t_decs - t_cont - dfn - del_v,
            tainted_containers=t_cont,
            defined=dfn,
            deleted_vars=del_v,
            defined_attrs=(
                (
                    (outer.defined_attrs if is_genexp else inner.defined_attrs)
                    - inner.tainted_attrs
                    - inner.deleted_attrs
                )
                if not inner.wiped_attrs
                else frozenset()
            ),
            var_allocs=v_alloc,
        )
    )


def _eval_expr(
    expr: ast.AST | None,
    state: State,
    receiver: str | None,
    alias_memo: dict[int, bool],
    seq_memo: dict[int, bool],
    def_node_ids: frozenset[int] = frozenset(),
    literal_container_ids: frozenset[int] = frozenset(),
) -> tuple[State, list[State]]:
    """Evaluate expression side-effects (walrus :=, container mutations) in Python order and memoize taint."""
    global _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID
    if expr is None:
        return state, []
    obs: list[State] = []
    cur = state

    if isinstance(expr, ast.Lambda):
        for d in expr.args.defaults + [x for x in expr.args.kw_defaults if x is not None]:
            cur, d_obs = _eval_expr(d, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids)
            obs.extend(d_obs)
        l_params = {
            a.arg
            for a in (list(expr.args.posonlyargs) + list(expr.args.args) + list(expr.args.kwonlyargs))
        }
        if expr.args.vararg is not None:
            l_params.add(expr.args.vararg.arg)
        if expr.args.kwarg is not None:
            l_params.add(expr.args.kwarg.arg)
        l_state = cur
        for lp in l_params:
            l_state = _bind_var(l_state, lp, tainted=True, carrier=True)
        prev_scope = (_CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID)
        _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = "function", None
        try:
            l_after, l_obs = _eval_expr(
                expr.body, l_state, None, {}, {}, def_node_ids, literal_container_ids
            )
        finally:
            _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = prev_scope
        projected = _restore_comp_locals(l_after, cur, l_params, is_genexp=True)
        if _CUR_SCOPE_KIND == "module":
            if projected.module_wiped:
                projected = _wipe_module_scope(projected)
            for mv in projected.module_invalid_vars - cur.module_invalid_vars:
                projected = _taint_module_var(projected, mv)
        for lo in l_obs:
            obs.append(_restore_comp_locals(lo, cur, l_params, is_genexp=True))
        obs.append(projected)
        cur = _join([cur, projected])
    elif isinstance(expr, ast.NamedExpr):
        cur, v_obs = _eval_expr(
            expr.value, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
        )
        obs.extend(v_obs)
        val_carrier = _is_tainted_carrier_expr(expr.value, cur, receiver, alias_memo, seq_memo)
        val_alias = _is_imported_alias_expr(expr.value, cur, receiver, alias_memo, seq_memo)
        val_allocs = _expr_allocs(expr.value, cur, receiver)
        if isinstance(expr.target, ast.Name):
            cur = _bind_var(
                cur,
                expr.target.id,
                tainted=(val_alias or val_carrier),
                carrier=(val_alias or val_carrier),
                allocs=val_allocs,
            )
            obs.append(cur)
        seq_memo[id(expr)] = val_carrier
        alias_memo[id(expr)] = val_alias
        return cur, obs
    elif isinstance(expr, ast.IfExp):
        s_test, o_test = _eval_expr(
            expr.test, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
        )
        obs.extend(o_test)
        s_body, o_body = _eval_expr(
            expr.body, s_test, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
        )
        s_else, o_else = _eval_expr(
            expr.orelse, s_test, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
        )
        obs.extend(o_body)
        obs.extend(o_else)
        cur = _join([s_body, s_else])
    elif isinstance(expr, ast.BoolOp):
        cur, o0 = _eval_expr(
            expr.values[0], cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
        )
        obs.extend(o0)
        for v in expr.values[1:]:
            sv, ov = _eval_expr(v, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids)
            obs.extend(ov)
            cur = _join([cur, sv])
    elif isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        is_genexp = isinstance(expr, ast.GeneratorExp)
        if expr.generators:
            comp_locals: set[str] = set()
            for gen in expr.generators:
                _collect_target_var_names(gen.target, comp_locals)
            cur, o_iter = _eval_expr(
                expr.generators[0].iter, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
            )
            obs.extend(o_iter)
            first_tainted = _expr_touches_imported(expr.generators[0].iter, cur, receiver)
            first_allocs = _expr_allocs(expr.generators[0].iter, cur, receiver)
            prev_scope = (_CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID)
            _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = "comp", None
            try:
                inner, _ = _bind_arbitrary_target(
                    expr.generators[0].target,
                    tainted=first_tainted,
                    carrier=first_tainted,
                    allocs=first_allocs,
                    state=cur,
                    receiver=None,
                    def_node_ids=def_node_ids,
                    literal_container_ids=literal_container_ids,
                )
                for cond in expr.generators[0].ifs:
                    inner, oc = _eval_expr(
                        cond, inner, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
                    )
                    obs.extend(oc)
                for gen in expr.generators[1:]:
                    inner, og = _eval_expr(
                        gen.iter, inner, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
                    )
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
                        def_node_ids=def_node_ids,
                        literal_container_ids=literal_container_ids,
                    )
                    for cond in gen.ifs:
                        inner, oc = _eval_expr(
                            cond, inner, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
                        )
                        obs.extend(oc)
                if isinstance(expr, ast.DictComp):
                    inner, ok = _eval_expr(
                        expr.key, inner, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
                    )
                    obs.extend(ok)
                    inner, ov = _eval_expr(
                        expr.value, inner, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
                    )
                    obs.extend(ov)
                else:
                    inner, oe = _eval_expr(
                        expr.elt, inner, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
                    )
                    obs.extend(oe)
            finally:
                _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = prev_scope
            projected = _restore_comp_locals(inner, cur, comp_locals, is_genexp=is_genexp)
            if _CUR_SCOPE_KIND == "module":
                if projected.module_wiped:
                    projected = _wipe_module_scope(projected)
                for mv in projected.module_invalid_vars - cur.module_invalid_vars:
                    projected = _taint_module_var(projected, mv)
            obs.append(projected)
            cur = _join([cur, projected])
    elif isinstance(expr, ast.Call):
        cur, f_obs = _eval_expr(
            expr.func, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
        )
        obs.extend(f_obs)
        call_args = list(expr.args) + [kw.value for kw in expr.keywords]
        for a in call_args:
            cur, a_obs = _eval_expr(a, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids)
            obs.extend(a_obs)
        all_arg_allocs = frozenset().union(*(_expr_allocs(a, cur, receiver) for a in call_args))
        mut_arg_allocs = all_arg_allocs - def_node_ids
        fn_var, fn_attr = _root_base_target(expr.func, receiver)
        is_local_callable = (
            isinstance(expr.func, ast.Lambda)
            or any(
                aid > 0 and aid not in _ALL_STDLIB_CM_IDS
                for aid in _expr_allocs(expr.func, cur, receiver)
            )
            or (fn_var is not None and fn_var in cur.defined and not isinstance(expr.func, ast.Attribute))
        )
        fn_allocs = _propagate_tainted_allocs(_expr_allocs(expr.func, cur, receiver), cur.linked_allocs)
        is_unbound_mutator = (
            (_UNBOUND_MUTATOR_FN_ID in fn_allocs)
            or (
                isinstance(expr.func, ast.Attribute)
                and (
                    is_local_callable
                    or (
                        isinstance(expr.func.value, ast.Name)
                        and expr.func.value.id in {"list", "dict", "set", "object", "type"}
                    )
                    or expr.func.attr
                    in {
                        "append",
                        "extend",
                        "insert",
                        "add",
                        "update",
                        "setdefault",
                        "setitem",
                        "__setitem__",
                        "__setattr__",
                    }
                )
            )
        )
        is_readonly_literal_method = False
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in {
            "get",
            "keys",
            "values",
            "items",
            "copy",
            "count",
            "index",
            "issubset",
            "issuperset",
            "isdisjoint",
            "union",
            "intersection",
            "difference",
            "symmetric_difference",
        }:
            recv_aids = _expr_allocs(expr.func.value, cur, receiver)
            if recv_aids and recv_aids.issubset(literal_container_ids):
                is_readonly_literal_method = True

        if (is_local_callable or is_unbound_mutator) and len(call_args) >= 2 and all_arg_allocs:
            cur = _link_allocs(cur, all_arg_allocs, all_arg_allocs)
            obs.append(cur)
        if isinstance(expr.func, ast.Attribute) and all_arg_allocs and not is_readonly_literal_method:
            recv_allocs = _expr_allocs(expr.func.value, cur, receiver)
            if recv_allocs:
                cur = _link_allocs(cur, recv_allocs, all_arg_allocs)
                obs.append(cur)

        # Handle setattr / __setattr__ and delattr / __delattr__ explicitly (including aliases).
        setattr_spec: tuple[ast.AST, ast.AST, ast.AST] | None = None
        if (
            isinstance(expr.func, ast.Name)
            and expr.func.id == "setattr"
            or _BUILTIN_SETATTR_FN_ID in fn_allocs
        ) and len(expr.args) >= 3:
            setattr_spec = (expr.args[0], expr.args[1], expr.args[2])
        elif isinstance(expr.func, ast.Attribute) and expr.func.attr == "__setattr__":
            if len(expr.args) >= 3:
                setattr_spec = (expr.args[0], expr.args[1], expr.args[2])
            elif len(expr.args) == 2:
                setattr_spec = (expr.func.value, expr.args[0], expr.args[1])

        if setattr_spec is not None:
            t_obj, a_expr, v_expr = setattr_spec
            sa_var, _ = _root_base_target(t_obj, receiver)
            cur = _strip_raw_import_var(cur, sa_var)
            cur = _record_cm_dunder_mutation(cur, t_obj, a_expr, receiver, def_node_ids)
            if isinstance(a_expr, ast.Constant) and isinstance(a_expr.value, str):
                cur = _update_cls_member_def_allocs(
                    cur,
                    _expr_allocs(t_obj, cur, receiver) & _TREE_CLS_IDS,
                    a_expr.value,
                    _expr_allocs(v_expr, cur, receiver),
                    def_node_ids,
                )
            obs.append(cur)
            cur = _link_allocs(cur, _expr_allocs(t_obj, cur, receiver), _expr_allocs(v_expr, cur, receiver))
            val_tainted = (
                _is_imported_alias_expr(v_expr, cur, receiver, alias_memo, seq_memo)
                or _is_tainted_carrier_expr(v_expr, cur, receiver, alias_memo, seq_memo)
                or _expr_touches_imported(v_expr, cur, receiver)
            )
            if val_tainted:
                was_module_target = _is_globals_dict_expr(t_obj, cur, receiver)
                owner_aids = _expr_allocs(t_obj, cur, receiver)
                cur = _taint_allocs(cur, owner_aids)
                cur = _taint_expr_member_chains(t_obj, cur, receiver)
                r_var, r_attr = _root_base_target(t_obj, receiver)
                if r_var is not None:
                    cur = _taint_carrier_var(cur, r_var, receiver)
                elif r_attr is not None:
                    cur = _taint_carrier_attr(cur, r_attr)
                if receiver is not None and isinstance(t_obj, ast.Name) and t_obj.id == receiver:
                    if isinstance(a_expr, ast.Constant) and isinstance(a_expr.value, str):
                        cur = _bind_attr(cur, a_expr.value, tainted=True, carrier=True)
                    else:
                        cur = replace(
                            cur,
                            tainted_attrs=cur.tainted_attrs | cur.defined_attrs,
                            defined_attrs=frozenset(),
                            wiped_attrs=True,
                        )
                elif isinstance(a_expr, ast.Constant) and isinstance(a_expr.value, str):
                    cur = _taint_member_allocs(cur, owner_aids, a_expr.value)
                    if was_module_target:
                        cur = _taint_module_var(cur, a_expr.value)
                else:
                    cur = _wipe_member_allocs(cur, owner_aids)
                    if was_module_target:
                        cur = _wipe_module_scope(cur)
                obs.append(cur)

        delattr_spec: tuple[ast.AST, ast.AST] | None = None
        if (
            isinstance(expr.func, ast.Name)
            and expr.func.id == "delattr"
            or _BUILTIN_DELATTR_FN_ID in fn_allocs
        ) and len(expr.args) >= 2:
            delattr_spec = (expr.args[0], expr.args[1])
        elif isinstance(expr.func, ast.Attribute) and expr.func.attr == "__delattr__":
            if len(expr.args) >= 2:
                delattr_spec = (expr.args[0], expr.args[1])
            elif len(expr.args) == 1:
                delattr_spec = (expr.func.value, expr.args[0])

        if delattr_spec is not None:
            t_obj, a_expr = delattr_spec
            da_var, _ = _root_base_target(t_obj, receiver)
            cur = _strip_raw_import_var(cur, da_var)
            cur = _record_cm_dunder_mutation(cur, t_obj, a_expr, receiver, def_node_ids)
            was_module_target = _is_globals_dict_expr(t_obj, cur, receiver)
            owner_aids = _owner_cls_or_inst_allocs(t_obj, cur, receiver) | _expr_allocs(t_obj, cur, receiver)
            if receiver is not None and isinstance(t_obj, ast.Name) and t_obj.id == receiver:
                if isinstance(a_expr, ast.Constant) and isinstance(a_expr.value, str):
                    cur = _delete_attr(cur, a_expr.value)
                else:
                    cur = replace(cur, defined_attrs=frozenset(), wiped_attrs=True)
            elif isinstance(a_expr, ast.Constant) and isinstance(a_expr.value, str):
                cur = _taint_member_allocs(cur, owner_aids, a_expr.value)
                if was_module_target:
                    cur = _delete_module_var(cur, a_expr.value)
            else:
                cur = _wipe_member_allocs(cur, owner_aids)
                if was_module_target:
                    cur = _wipe_module_scope(cur)
            obs.append(cur)

        if isinstance(expr.func, ast.Attribute) and expr.func.attr in _CONTAINER_MUTATOR_METHODS:
            mut_recv_var, _ = _root_base_target(expr.func.value, receiver)
            cur = _strip_raw_import_var(cur, mut_recv_var)
            mut_key_arg = (
                expr.args[0]
                if (
                    expr.func.attr in {"pop", "setdefault", "setitem", "delitem", "__setitem__", "__delitem__"}
                    and expr.args
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                )
                else None
            )
            cur = _record_cm_dunder_mutation(
                cur, expr.func.value, mut_key_arg, receiver, def_node_ids, is_dict_target=True
            )
            obs.append(cur)

        if isinstance(expr.func, ast.Attribute) and expr.func.attr in {"pop", "popitem", "clear", "update", "setdefault"}:
            if _is_globals_dict_expr(expr.func.value, cur, receiver):
                if (
                    expr.func.attr == "pop"
                    and expr.args
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                ):
                    cur = _delete_module_var(cur, expr.args[0].value)
                    obs.append(cur)
                elif expr.func.attr in {"pop", "popitem", "clear"}:
                    cur = _wipe_module_scope(cur)
                    obs.append(cur)
                elif expr.func.attr == "setdefault" and len(expr.args) >= 2:
                    sd_bad = (
                        _is_imported_alias_expr(expr.args[1], cur, receiver, alias_memo, seq_memo)
                        or _is_tainted_carrier_expr(expr.args[1], cur, receiver, alias_memo, seq_memo)
                    )
                    if sd_bad:
                        if isinstance(expr.args[0], ast.Constant) and isinstance(expr.args[0].value, str):
                            cur = _taint_module_var(cur, expr.args[0].value)
                        else:
                            cur = _wipe_module_scope(cur)
                        obs.append(cur)
                elif expr.func.attr == "update":
                    cur = _wipe_module_scope(cur)
                    obs.append(cur)
            elif _is_self_dict_expr(expr.func.value, cur, receiver):
                if (
                    expr.func.attr == "pop"
                    and expr.args
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                ):
                    cur = _delete_attr(cur, expr.args[0].value)
                elif (
                    expr.func.attr == "setdefault"
                    and len(expr.args) >= 2
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                ):
                    sd_bad = (
                        _is_imported_alias_expr(expr.args[1], cur, receiver, alias_memo, seq_memo)
                        or _is_tainted_carrier_expr(expr.args[1], cur, receiver, alias_memo, seq_memo)
                    )
                    if sd_bad:
                        cur = _bind_attr(cur, expr.args[0].value, tainted=True, carrier=True)
                else:
                    cur = replace(cur, defined_attrs=frozenset(), wiped_attrs=True)
                obs.append(cur)
            else:
                owner_aids = _dict_owner_cls_allocs(expr.func.value, cur, receiver)
                if owner_aids:
                    in_enclosing_cls = (
                        _CUR_SCOPE_KIND == "class"
                        and _CUR_ENCLOSING_CLS_ID is not None
                        and _CUR_ENCLOSING_CLS_ID in owner_aids
                    )
                    if (
                        expr.func.attr == "pop"
                        and expr.args
                        and isinstance(expr.args[0], ast.Constant)
                        and isinstance(expr.args[0].value, str)
                    ):
                        cur = _taint_member_allocs(cur, owner_aids, expr.args[0].value)
                        if in_enclosing_cls:
                            cur = _delete_var(cur, expr.args[0].value)
                    elif (
                        expr.func.attr == "setdefault"
                        and expr.args
                        and isinstance(expr.args[0], ast.Constant)
                        and isinstance(expr.args[0].value, str)
                    ):
                        cur = _taint_member_allocs(cur, owner_aids, expr.args[0].value)
                        if in_enclosing_cls:
                            cur = _bind_var(cur, expr.args[0].value, tainted=True, carrier=True)
                    else:
                        cur = _wipe_member_allocs(cur, owner_aids)
                        if in_enclosing_cls:
                            cur = replace(cur, defined=frozenset(), class_members=frozenset())
                    obs.append(cur)

        is_param_mutator = (
            bool(fn_allocs & _TREE_PARAM_MUTATOR_IDS)
            or (_UNBOUND_MUTATOR_FN_ID in fn_allocs)
            or (isinstance(expr.func, ast.Lambda) and id(expr.func) in _TREE_PARAM_MUTATOR_IDS)
        )
        is_param_attr_deleter = bool(fn_allocs & _TREE_PARAM_ATTR_DELETER_IDS) or (
            isinstance(expr.func, ast.Lambda) and id(expr.func) in _TREE_PARAM_ATTR_DELETER_IDS
        )
        is_inst_cls_mutator = bool(fn_allocs & _TREE_INST_CLS_MUTATOR_IDS) or (
            isinstance(expr.func, ast.Lambda) and id(expr.func) in _TREE_INST_CLS_MUTATOR_IDS
        )
        is_trusted_stdlib_cm_wrapper = _is_valid_contextmanager_dec_expr(expr.func, cur, receiver) or (
            _NONSUPPRESSING_CM_FN_ID in fn_allocs
            and all(
                aid == _NONSUPPRESSING_CM_FN_ID
                or (
                    aid in _ALL_STDLIB_CM_IDS
                    and aid not in cur.mutated_cm_allocs
                    and aid not in cur.wiped_member_allocs
                )
                for aid in fn_allocs
            )
        )
        fn_is_tainted = _expr_touches_imported(expr.func, cur, receiver) or _is_tainted_carrier_expr(
            expr.func, cur, receiver, alias_memo, seq_memo
        )
        any_arg_tainted = any(
            _expr_touches_imported(a, cur, receiver)
            or _is_tainted_carrier_expr(a, cur, receiver, alias_memo, seq_memo)
            for a in call_args
        )
        if any_arg_tainted:
            called_cls_aids = fn_allocs & _TREE_CLS_IDS
            if (
                not called_cls_aids
                and isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "__init__"
            ):
                called_cls_aids = _owner_cls_or_inst_allocs(expr.func.value, cur, receiver)
            if called_cls_aids:
                cur = replace(cur, tainted_init_cls_ids=cur.tainted_init_cls_ids | called_cls_aids)
                obs.append(cur)
        if _BOUND_CLS_METHOD_MARKER_ID in fn_allocs:
            bound_cls_aids = fn_allocs & _TREE_CLS_IDS
            if bound_cls_aids:
                cur = _wipe_member_allocs(cur, bound_cls_aids)
                obs.append(cur)
        if _BOUND_GLOBALS_MUTATOR_ID in fn_allocs and not isinstance(expr.func, ast.Attribute):
            if (
                len(expr.args) == 1
                and not expr.keywords
                and isinstance(expr.args[0], ast.Constant)
                and isinstance(expr.args[0].value, str)
                and not any_arg_tainted
            ):
                cur = _delete_module_var(cur, expr.args[0].value)
            elif (
                len(expr.args) == 2
                and not expr.keywords
                and isinstance(expr.args[0], ast.Constant)
                and isinstance(expr.args[0].value, str)
            ):
                cur = _taint_module_var(cur, expr.args[0].value)
            else:
                cur = _wipe_module_scope(cur)
            obs.append(cur)
        can_mutate_args = (
            is_local_callable
            or is_unbound_mutator
            or (isinstance(expr.func, ast.Name) and expr.func.id in cur.imported)
        )
        if (is_param_mutator or is_unbound_mutator or can_mutate_args) and not is_readonly_literal_method:
            for a in call_args:
                arg_var, _ = _root_base_target(a, receiver)
                cur = _strip_raw_import_var(cur, arg_var)
        if is_inst_cls_mutator and call_args:
            inst_cls_aids = frozenset().union(
                *(
                    _expr_allocs(sub.func, cur, receiver) & _TREE_CLS_IDS
                    for a in call_args
                    for sub in ast.walk(a)
                    if isinstance(sub, ast.Call)
                )
            )
            if inst_cls_aids:
                cur = _wipe_member_allocs(cur, inst_cls_aids)
                obs.append(cur)
        if (
            is_param_attr_deleter
            and receiver is not None
            and any(isinstance(a, ast.Name) and a.id == receiver for a in call_args)
        ):
            cur = replace(cur, defined_attrs=frozenset(), wiped_attrs=True)
            obs.append(cur)
        if isinstance(expr.func, ast.Attribute) and bool(fn_allocs & _TREE_CM_DUNDER_MUTATOR_IDS):
            recv_cm_owners = _owner_cls_or_inst_allocs(expr.func.value, cur, receiver) | (
                _expr_allocs(expr.func.value, cur, receiver) & (def_node_ids | _ALL_STDLIB_CM_IDS)
            )
            if recv_cm_owners and not recv_cm_owners.issubset(cur.mutated_cm_allocs):
                cur = replace(cur, mutated_cm_allocs=cur.mutated_cm_allocs | recv_cm_owners)
                obs.append(cur)
        if all_arg_allocs and not is_readonly_literal_method:
            reachable_arg_allocs = _propagate_tainted_allocs(all_arg_allocs, cur.linked_allocs)
            if _BUILTIN_EXEC_EVAL_ID in reachable_arg_allocs:
                cur = _wipe_module_scope(cur)
                obs.append(cur)
            if _GLOBALS_DICT_ALLOC_ID in reachable_arg_allocs and (
                is_param_mutator or is_unbound_mutator or (any_arg_tainted and can_mutate_args) or fn_is_tainted
            ):
                if (
                    (_UNBOUND_MUTATOR_FN_ID in fn_allocs)
                    and len(expr.args) in {2, 3}
                    and not expr.keywords
                    and _is_globals_dict_expr(expr.args[0], cur, receiver)
                    and isinstance(expr.args[1], ast.Constant)
                    and isinstance(expr.args[1].value, str)
                ):
                    if len(expr.args) == 2 and not any_arg_tainted:
                        cur = _delete_module_var(cur, expr.args[1].value)
                    else:
                        cur = _taint_module_var(cur, expr.args[1].value)
                else:
                    cur = _wipe_module_scope(cur)
                obs.append(cur)
            arg_cls_allocs = reachable_arg_allocs & _TREE_CLS_IDS
            arg_inst_cls_allocs = _inst_to_cls_ids(reachable_arg_allocs)
            if (
                is_unbound_mutator
                or (fn_is_tainted and not is_trusted_stdlib_cm_wrapper)
                or (
                    is_param_mutator
                    and (
                        (isinstance(expr.func, ast.Lambda) and id(expr.func) in _TREE_CM_DUNDER_MUTATOR_IDS)
                        or bool(fn_allocs & _TREE_CM_DUNDER_MUTATOR_IDS)
                    )
                )
            ):
                pm_cm_owners = (
                    arg_cls_allocs
                    | arg_inst_cls_allocs
                    | (reachable_arg_allocs & (def_node_ids | _ALL_STDLIB_CM_IDS))
                )
                for mod_name, mod_cid in _STDLIB_MOD_CANONICAL_IDS.items():
                    if mod_cid in pm_cm_owners:
                        pm_cm_owners = pm_cm_owners | _STDLIB_MOD_OWNED_CM_IDS[mod_name]
                if pm_cm_owners:
                    cur = replace(cur, mutated_cm_allocs=cur.mutated_cm_allocs | pm_cm_owners)
                    obs.append(cur)
            if arg_cls_allocs and not is_trusted_stdlib_cm_wrapper and (
                is_param_attr_deleter
                or (is_param_mutator and (any_arg_tainted or fn_is_tainted))
                or (any_arg_tainted and can_mutate_args)
                or fn_is_tainted
            ):
                cur = _wipe_member_allocs(cur, arg_cls_allocs)
                obs.append(cur)
            if arg_inst_cls_allocs and is_param_attr_deleter:
                cur = _wipe_member_allocs(cur, arg_inst_cls_allocs)
                obs.append(cur)
            if _SELF_DICT_ALLOC_ID in reachable_arg_allocs and (
                is_param_mutator or is_unbound_mutator or (any_arg_tainted and can_mutate_args) or fn_is_tainted
            ):
                if (
                    (_UNBOUND_MUTATOR_FN_ID in fn_allocs)
                    and len(expr.args) == 2
                    and not expr.keywords
                    and _is_self_dict_expr(expr.args[0], cur, receiver)
                    and isinstance(expr.args[1], ast.Constant)
                    and isinstance(expr.args[1].value, str)
                    and not any_arg_tainted
                ):
                    cur = _delete_attr(cur, expr.args[1].value)
                else:
                    cur = replace(cur, defined_attrs=frozenset(), wiped_attrs=True)
                obs.append(cur)
            if is_param_mutator and (fn_is_tainted or any_arg_tainted):
                direct_arg_allocs = frozenset().union(
                    *(
                        _expr_allocs(a, cur, receiver)
                        for a in call_args
                        if not isinstance(a, ast.Subscript)
                    )
                )
                param_mut_containers = _heap_container_allocs(direct_arg_allocs, def_node_ids)
                if param_mut_containers:
                    cur = _taint_allocs(cur, param_mut_containers)
                    cur = replace(
                        cur,
                        mutated_tainted_allocs=cur.mutated_tainted_allocs | param_mut_containers,
                    )
                    obs.append(cur)
        if any_arg_tainted and can_mutate_args and not is_readonly_literal_method:
            fn_default_allocs = _expr_allocs(expr.func, cur, receiver) - def_node_ids
            cur = _taint_allocs(cur, fn_default_allocs | mut_arg_allocs)
            if (
                isinstance(expr.func, ast.Attribute)
                and expr.func.attr in {"append", "extend", "insert", "add", "update", "setdefault", "setitem", "__setitem__"}
                and expr.args
            ):
                first_mut = _heap_container_allocs(_expr_allocs(expr.args[0], cur, receiver), def_node_ids)
                if first_mut and not is_local_callable:
                    cur = replace(cur, mutated_tainted_allocs=cur.mutated_tainted_allocs | first_mut)
            if is_local_callable:
                if fn_var is not None and not isinstance(expr.func, ast.Attribute):
                    cur = _taint_carrier_var(cur, fn_var, receiver, exclude_allocs=def_node_ids)
                elif fn_attr is not None and not isinstance(expr.func, ast.Attribute):
                    cur = _taint_carrier_attr(cur, fn_attr)
            for a in call_args:
                a_allocs = _expr_allocs(a, cur, receiver) - def_node_ids
                if a_allocs or isinstance(a, (ast.Attribute, ast.Subscript)):
                    cur = _taint_expr_member_chains(a, cur, receiver)
                if a_allocs:
                    r_var, r_attr = _root_base_target(a, receiver)
                    if r_var is not None:
                        cur = _taint_carrier_var(cur, r_var, receiver, exclude_allocs=def_node_ids)
                    elif r_attr is not None:
                        cur = _taint_carrier_attr(cur, r_attr)
            obs.append(cur)
        if isinstance(expr.func, ast.Attribute) and any_arg_tainted and not is_readonly_literal_method:
            if _is_globals_dict_expr(expr.func.value, cur, receiver):
                if (
                    expr.func.attr == "pop"
                    and len(expr.args) in {1, 2}
                    and not expr.keywords
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                ):
                    cur = _delete_module_var(cur, expr.args[0].value)
                elif (
                    expr.func.attr in {"setdefault", "__setitem__"}
                    and len(expr.args) in {1, 2}
                    and not expr.keywords
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                ):
                    cur = _taint_module_var(cur, expr.args[0].value)
                else:
                    cur = _wipe_module_scope(cur)
                obs.append(cur)
            elif _is_self_dict_expr(expr.func.value, cur, receiver):
                if (
                    expr.func.attr == "pop"
                    and len(expr.args) in {1, 2}
                    and not expr.keywords
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                ):
                    cur = _delete_attr(cur, expr.args[0].value)
                elif (
                    expr.func.attr in {"setdefault", "__setitem__"}
                    and len(expr.args) in {1, 2}
                    and not expr.keywords
                    and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str)
                ):
                    cur = _bind_attr(cur, expr.args[0].value, tainted=True, carrier=True)
                else:
                    cur = replace(cur, defined_attrs=frozenset(), wiped_attrs=True)
                obs.append(cur)
            else:
                owner_aids = _dict_owner_cls_allocs(expr.func.value, cur, receiver)
                if owner_aids:
                    cur = _wipe_member_allocs(cur, owner_aids)
                    if (
                        _CUR_SCOPE_KIND == "class"
                        and _CUR_ENCLOSING_CLS_ID is not None
                        and _CUR_ENCLOSING_CLS_ID in owner_aids
                    ):
                        cur = replace(cur, defined=frozenset(), class_members=frozenset())
                recv_mut_aids = _heap_container_allocs(
                    _expr_allocs(expr.func.value, cur, receiver), def_node_ids
                )
                cur = _taint_allocs(cur, recv_mut_aids)
                if recv_mut_aids and expr.func.attr in {
                    "append",
                    "extend",
                    "insert",
                    "add",
                    "update",
                    "setdefault",
                    "__setitem__",
                }:
                    cur = replace(cur, mutated_tainted_allocs=cur.mutated_tainted_allocs | recv_mut_aids)
                cur = _taint_expr_member_chains(expr.func.value, cur, receiver)
                r_var, r_attr = _root_base_target(expr.func.value, receiver)
                if r_var is not None:
                    cur = _taint_carrier_var(cur, r_var, receiver, exclude_allocs=def_node_ids)
                    if (
                        isinstance(expr.func.value, ast.Name)
                        and (receiver is None or r_var != receiver)
                        and expr.func.attr in {"append", "extend", "insert", "add", "update", "setdefault"}
                    ):
                        cur = _bind_var(
                            cur,
                            r_var,
                            tainted=True,
                            carrier=True,
                            allocs=_var_alloc_ids(cur, r_var),
                        )
                elif r_attr is not None:
                    cur = _taint_carrier_attr(cur, r_attr)
                obs.append(cur)
        if (
            (_BUILTIN_EXEC_EVAL_ID in fn_allocs)
            or (isinstance(expr.func, ast.Name) and expr.func.id in {"exec", "eval"})
            or (
                isinstance(expr.func, ast.Attribute)
                and expr.func.attr in {"exec", "eval"}
                and _expr_touches_imported(expr.func.value, cur, receiver)
            )
        ):
            cur = _wipe_module_scope(cur)
            obs.append(cur)
        if _expr_touches_imported(expr.func, cur, receiver) or _is_tainted_carrier_expr(
            expr.func, cur, receiver, alias_memo, seq_memo
        ):
            if is_local_callable and mut_arg_allocs:
                cur = _taint_allocs(cur, mut_arg_allocs)
                for a in call_args:
                    a_allocs = _expr_allocs(a, cur, receiver) - def_node_ids
                    if a_allocs:
                        cur = _taint_expr_member_chains(a, cur, receiver)
                        r_var, r_attr = _root_base_target(a, receiver)
                        if r_var is not None:
                            cur = _taint_carrier_var(cur, r_var, receiver, exclude_allocs=def_node_ids)
                        elif r_attr is not None:
                            cur = _taint_carrier_attr(cur, r_attr)
                obs.append(cur)
    else:
        for child in ast.iter_child_nodes(expr):
            if isinstance(getattr(child, "ctx", None), (ast.Store, ast.Del)):
                continue
            cur, c_obs = _eval_expr(
                child, cur, receiver, alias_memo, seq_memo, def_node_ids, literal_container_ids
            )
            obs.extend(c_obs)

    seq_memo[id(expr)] = _is_tainted_carrier_expr(expr, cur, receiver, alias_memo, seq_memo)
    alias_memo[id(expr)] = _is_imported_alias_expr(expr, cur, receiver, alias_memo, seq_memo)
    return cur, obs


def _bind_arbitrary_target(
    target: ast.AST,
    *,
    tainted: bool,
    carrier: bool = False,
    allocs: frozenset[int] = frozenset(),
    state: State,
    receiver: str | None,
    def_node_ids: frozenset[int] = frozenset(),
    literal_container_ids: frozenset[int] = frozenset(),
) -> tuple[State, list[State]]:
    """Bind all variables / self-attrs in target to (tainted, carrier, allocs), emitting intermediate states."""
    obs: list[State] = []
    cur = state
    is_bad = tainted or carrier
    if isinstance(target, ast.Name):
        cur = _bind_var(cur, target.id, tainted=is_bad, carrier=is_bad, allocs=allocs)
        obs.append(cur)
    elif (
        receiver is not None
        and isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == receiver
    ):
        cur = _bind_attr(cur, target.attr, tainted=is_bad, carrier=is_bad, allocs=allocs)
        obs.append(cur)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            cur, e_obs = _bind_arbitrary_target(
                elt,
                tainted=is_bad,
                carrier=is_bad,
                allocs=allocs,
                state=cur,
                receiver=receiver,
                def_node_ids=def_node_ids,
                literal_container_ids=literal_container_ids,
            )
            obs.extend(e_obs)
    elif isinstance(target, ast.Starred):
        cur, e_obs = _bind_arbitrary_target(
            target.value,
            tainted=is_bad,
            carrier=is_bad,
            allocs=allocs,
            state=cur,
            receiver=receiver,
            def_node_ids=def_node_ids,
            literal_container_ids=literal_container_ids,
        )
        obs.extend(e_obs)
    elif isinstance(target, (ast.Attribute, ast.Subscript)):
        t_root_var, _ = _root_base_target(target, receiver)
        cur = _strip_raw_import_var(cur, t_root_var)
        a_memo: dict[int, bool] = {}
        s_memo: dict[int, bool] = {}
        cur, sub_obs = _eval_expr(
            target.value, cur, receiver, a_memo, s_memo, def_node_ids, literal_container_ids
        )
        obs.extend(sub_obs)
        if isinstance(target, ast.Subscript):
            cur, sl_obs = _eval_expr(
                target.slice, cur, receiver, a_memo, s_memo, def_node_ids, literal_container_ids
            )
            obs.extend(sl_obs)
            if _is_globals_dict_expr(target.value, cur, receiver):
                if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                    if is_bad:
                        cur = _taint_module_var(cur, target.slice.value, allocs=allocs)
                    elif _CUR_SCOPE_KIND == "module":
                        cur = _bind_var(
                            cur,
                            target.slice.value,
                            tainted=False,
                            carrier=False,
                            allocs=allocs,
                        )
                    obs.append(cur)
                    return cur, obs
                cur = _wipe_module_scope(cur)
                obs.append(cur)
                return cur, obs
            if _is_self_dict_expr(target.value, cur, receiver):
                if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                    cur = _bind_attr(cur, target.slice.value, tainted=is_bad, carrier=is_bad, allocs=allocs)
                else:
                    cur = replace(cur, defined_attrs=frozenset(), wiped_attrs=True)
                obs.append(cur)
                return cur, obs
            owner_aids = _dict_owner_cls_allocs(target.value, cur, receiver)
            cur = _record_cm_dunder_mutation(
                cur, target.value, target.slice, receiver, def_node_ids, is_dict_target=True
            )
            if owner_aids and isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                cur = _update_cls_member_def_allocs(cur, owner_aids, target.slice.value, allocs, def_node_ids)
            obs.append(cur)
            if owner_aids and is_bad:
                in_enclosing_cls = (
                    _CUR_SCOPE_KIND == "class"
                    and _CUR_ENCLOSING_CLS_ID is not None
                    and _CUR_ENCLOSING_CLS_ID in owner_aids
                )
                if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                    cur = _taint_member_allocs(cur, owner_aids, target.slice.value)
                    if in_enclosing_cls:
                        cur = _bind_var(cur, target.slice.value, tainted=True, carrier=True)
                else:
                    cur = _wipe_member_allocs(cur, owner_aids)
                    if in_enclosing_cls:
                        cur = replace(cur, defined=frozenset(), class_members=frozenset())
                obs.append(cur)
        elif isinstance(target, ast.Attribute):
            cur = _record_cm_dunder_mutation(cur, target.value, target.attr, receiver, def_node_ids)
            cur = _update_cls_member_def_allocs(
                cur,
                _expr_allocs(target.value, cur, receiver) & _TREE_CLS_IDS,
                target.attr,
                allocs,
                def_node_ids,
            )
            obs.append(cur)
            if is_bad and _is_globals_dict_expr(target.value, cur, receiver):
                cur = _taint_module_var(cur, target.attr, allocs=allocs)
                obs.append(cur)
        base_allocs = _expr_allocs(target.value, cur, receiver)
        if allocs:
            cur = _link_allocs(cur, base_allocs, allocs)
            obs.append(cur)
        if is_bad:
            cur = _taint_allocs(cur, base_allocs)
            if isinstance(target, ast.Subscript):
                sub_mut = _heap_container_allocs(base_allocs, def_node_ids)
                if sub_mut:
                    cur = replace(cur, mutated_tainted_allocs=cur.mutated_tainted_allocs | sub_mut)
            cur = _taint_expr_member_chains(target, cur, receiver)
            r_var, r_attr = _root_base_target(target, receiver)
            if r_var is not None:
                cur = _taint_carrier_var(cur, r_var, receiver)
                if (receiver is None or r_var != receiver) and (
                    (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name))
                    or (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.attr.startswith("__")
                        and target.attr not in _BENIGN_METADATA_DUNDERS
                    )
                ):
                    cur = _bind_var(
                        cur,
                        r_var,
                        tainted=True,
                        carrier=True,
                        allocs=_var_alloc_ids(cur, r_var),
                    )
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
    def_node_ids: frozenset[int] = frozenset(),
    literal_container_ids: frozenset[int] = frozenset(),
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
                cur, e_obs = _bind_target_expr(
                    t_elt,
                    v_elt,
                    rhs_state,
                    cur,
                    receiver,
                    alias_memo,
                    seq_memo,
                    def_node_ids,
                    literal_container_ids,
                )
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
            def_node_ids=def_node_ids,
            literal_container_ids=literal_container_ids,
        )

    rhs_tainted = _is_imported_alias_expr(value, rhs_state, receiver, alias_memo, seq_memo)
    rhs_carrier = _is_tainted_carrier_expr(value, rhs_state, receiver, alias_memo, seq_memo)
    if (
        not rhs_tainted
        and isinstance(target, ast.Name)
        and isinstance(value, ast.Subscript)
        and isinstance(value.value, ast.Name)
        and isinstance(value.slice, ast.Name)
    ):
        pol = _resolve_manifest_policy_lookup(value.value.id, value.slice.id, rhs_state)
        if pol is not None and target.id in {value.value.id, value.slice.id, pol[0], pol[1]}:
            rhs_tainted = True
    return _bind_arbitrary_target(
        target,
        tainted=(rhs_tainted or rhs_carrier),
        carrier=(rhs_tainted or rhs_carrier),
        allocs=rhs_allocs,
        state=bind_state,
        receiver=receiver,
        def_node_ids=def_node_ids,
        literal_container_ids=literal_container_ids,
    )


def _delete_target(
    target: ast.AST,
    state: State,
    receiver: str | None,
    def_node_ids: frozenset[int] = frozenset(),
    literal_container_ids: frozenset[int] = frozenset(),
) -> tuple[State, list[State]]:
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
    elif isinstance(target, ast.Attribute):
        d_root_var, _ = _root_base_target(target, receiver)
        cur = _strip_raw_import_var(cur, d_root_var)
        cur, sub_obs = _eval_expr(target.value, cur, receiver, {}, {}, def_node_ids, literal_container_ids)
        obs.extend(sub_obs)
        cur = _record_cm_dunder_mutation(cur, target.value, target.attr, receiver, def_node_ids)
        cur = _taint_expr_member_chains(target, cur, receiver, include_instances=True)
        if _is_globals_dict_expr(target.value, cur, receiver):
            cur = _delete_module_var(cur, target.attr)
        obs.append(cur)
    elif isinstance(target, ast.Subscript):
        d_root_var, _ = _root_base_target(target, receiver)
        cur = _strip_raw_import_var(cur, d_root_var)
        cur, sub_obs = _eval_expr(target.value, cur, receiver, {}, {}, def_node_ids, literal_container_ids)
        obs.extend(sub_obs)
        cur, sl_obs = _eval_expr(target.slice, cur, receiver, {}, {}, def_node_ids, literal_container_ids)
        obs.extend(sl_obs)
        cur = _record_cm_dunder_mutation(
            cur, target.value, target.slice, receiver, def_node_ids, is_dict_target=True
        )
        if _is_globals_dict_expr(target.value, cur, receiver):
            if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                cur = _delete_module_var(cur, target.slice.value)
            else:
                cur = _wipe_module_scope(cur)
            obs.append(cur)
        elif _is_self_dict_expr(target.value, cur, receiver):
            if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                cur = _delete_attr(cur, target.slice.value)
            else:
                cur = replace(cur, defined_attrs=frozenset(), wiped_attrs=True)
            obs.append(cur)
        else:
            owner_aids = _dict_owner_cls_allocs(target.value, cur, receiver)
            if owner_aids:
                in_enclosing_cls = (
                    _CUR_SCOPE_KIND == "class"
                    and _CUR_ENCLOSING_CLS_ID is not None
                    and _CUR_ENCLOSING_CLS_ID in owner_aids
                )
                if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                    cur = _taint_member_allocs(cur, owner_aids, target.slice.value)
                    if in_enclosing_cls:
                        cur = _delete_var(cur, target.slice.value)
                else:
                    cur = _wipe_member_allocs(cur, owner_aids)
                    if in_enclosing_cls:
                        cur = replace(cur, defined=frozenset(), class_members=frozenset())
                obs.append(cur)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            cur, e_obs = _delete_target(elt, cur, receiver, def_node_ids, literal_container_ids)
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
                fallback_tainted=True,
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
    in_function: bool = False
    enclosing_cls_id: int | None = None
    late_module_imports: frozenset[str] = frozenset()
    late_module_containers: frozenset[str] = frozenset()
    pinned_containers: frozenset[str] = frozenset()
    pinned_nonlocals: frozenset[str] = frozenset()
    pinned_allocs: frozenset[int] = frozenset()
    def_node_ids: frozenset[int] = frozenset()
    literal_container_ids: frozenset[int] = frozenset()
    late_module_wildcard: bool = False


def _callable_mutates_params(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Attribute, ast.Subscript)) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            return True
        if isinstance(sub, ast.AugAssign) and isinstance(sub.target, (ast.Attribute, ast.Subscript)):
            return True
        if isinstance(sub, ast.Call):
            if isinstance(sub.func, ast.Name) and sub.func.id in {"setattr", "delattr", "exec", "eval"}:
                return True
            if isinstance(sub.func, ast.Attribute) and sub.func.attr in _CONTAINER_MUTATOR_METHODS:
                return True
    return False


def _call_may_mutate_cm_dunder(sub: ast.Call) -> bool:
    if isinstance(sub.func, ast.Name):
        if sub.func.id in {"exec", "eval"}:
            return True
        if sub.func.id in {"setattr", "delattr"}:
            if (
                len(sub.args) >= 2
                and isinstance(sub.args[1], ast.Constant)
                and isinstance(sub.args[1].value, str)
                and not _is_cm_dunder_or_stdlib_attr(sub.args[1].value)
            ):
                return False
            return True
    if isinstance(sub.func, ast.Attribute):
        if sub.func.attr in {"__setattr__", "__delattr__"}:
            attr_arg = (
                sub.args[1]
                if (
                    len(sub.args) >= 2
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id in {"object", "type", "builtins", "__builtins__"}
                )
                else (sub.args[0] if sub.args else None)
            )
            if (
                attr_arg is not None
                and isinstance(attr_arg, ast.Constant)
                and isinstance(attr_arg.value, str)
                and not _is_cm_dunder_or_stdlib_attr(attr_arg.value)
            ):
                return False
            return True
        if sub.func.attr in {"__setitem__", "__delitem__", "setitem", "delitem", "pop", "setdefault"}:
            if (
                sub.args
                and isinstance(sub.args[0], ast.Constant)
                and isinstance(sub.args[0].value, str)
                and not _is_cm_dunder_or_stdlib_attr(sub.args[0].value)
            ):
                return False
            return True
        if sub.func.attr in _CONTAINER_MUTATOR_METHODS:
            return True
    return False


_SINGLE_FRAME_REFL_BUILTINS = frozenset({"locals", "vars", "eval", "exec"})
_MULTI_FRAME_REFL_BUILTINS = frozenset(
    {
        "builtins",
        "__builtins__",
        "_getframe",
        "currentframe",
        "stack",
        "getouterframes",
        "walk_stack",
    }
)
_FRAME_REFLECTION_ATTRS = frozenset(
    {
        "locals",
        "vars",
        "eval",
        "exec",
        "f_locals",
        "f_back",
        "gi_frame",
        "cr_frame",
        "ag_frame",
        "_getframe",
        "currentframe",
        "stack",
        "getouterframes",
        "walk_stack",
    }
)
_ANNOTATION_EVAL_SEED_NAMES = frozenset(
    {
        "getattr",
        "hasattr",
        "get_annotations",
        "get_type_hints",
        "signature",
        "getfullargspec",
        "getmembers",
        "getmembers_static",
        "call_annotate_function",
        "annotationlib",
        "dataclass",
        "dataclasses",
        "NamedTuple",
        "TypedDict",
        "attrgetter",
    }
)
_ANNOTATION_EVAL_ATTRS = frozenset(
    {
        "__annotations__",
        "__annotate__",
        "__bound__",
        "__value__",
        "__constraints__",
        "__default__",
        "get_annotations",
        "get_type_hints",
        "signature",
        "getfullargspec",
        "getmembers",
        "getmembers_static",
        "call_annotate_function",
        "dataclass",
    }
)


@dataclass(frozen=True)
class _LexicalTriggerInfo:
    mod_id: int
    lexical_chains: dict[int, tuple[int, ...]]
    scope_bounds: dict[int, frozenset[str]]
    single_frame_refl_bindings: frozenset[tuple[int, str]]
    multi_frame_refl_bindings: frozenset[tuple[int, str]]
    ann_eval_bindings: frozenset[tuple[int, str]]
    single_arg_vars_ids: frozenset[int]
    benign_getattr_ids: frozenset[int]

    def resolve(self, scope_id: int, name: str) -> tuple[int, str]:
        chain = self.lexical_chains.get(scope_id, (self.mod_id,))
        for anc_id in reversed(chain):
            if name in self.scope_bounds.get(anc_id, ()):
                return (anc_id, name)
        return (0, name)

    def nodes_reflect_frame(self, scope_id: int, nodes: Iterable[ast.AST]) -> bool:
        all_refl = self.single_frame_refl_bindings | self.multi_frame_refl_bindings
        for n in nodes:
            if isinstance(n, ast.Attribute) and n.attr in _FRAME_REFLECTION_ATTRS:
                return True
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                if id(n) in self.single_arg_vars_ids:
                    continue
                if self.resolve(scope_id, n.id) in all_refl:
                    return True
        return False

    def nodes_eval_annotations(self, scope_id: int, nodes: Iterable[ast.AST]) -> bool:
        for n in nodes:
            if isinstance(n, ast.Attribute) and n.attr in _ANNOTATION_EVAL_ATTRS:
                return True
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in {
                "__getattribute__",
                "__getattr__",
            }:
                attr_arg = (
                    n.args[1]
                    if (
                        len(n.args) >= 2
                        and isinstance(n.func.value, ast.Name)
                        and n.func.value.id in {"object", "type", "builtins", "__builtins__"}
                    )
                    else (n.args[0] if n.args else None)
                )
                if not (
                    attr_arg is not None
                    and isinstance(attr_arg, ast.Constant)
                    and isinstance(attr_arg.value, str)
                    and attr_arg.value not in _ANNOTATION_EVAL_ATTRS
                ):
                    return True
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                if id(n) in self.benign_getattr_ids:
                    continue
                if self.resolve(scope_id, n.id) in self.ann_eval_bindings:
                    return True
        return False


def _collect_own_scope_lexical_bindings(
    scope_node: ast.AST,
) -> tuple[set[str], set[str], set[str]]:
    local_names: set[str] = set()
    globals_decl: set[str] = set()
    nonlocals_decl: set[str] = set()
    if isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        for a in (
            list(scope_node.args.posonlyargs)
            + list(scope_node.args.args)
            + list(scope_node.args.kwonlyargs)
            + ([scope_node.args.vararg] if scope_node.args.vararg is not None else [])
            + ([scope_node.args.kwarg] if scope_node.args.kwarg is not None else [])
        ):
            local_names.add(a.arg)

    def _walk_own(n: ast.AST) -> None:
        if isinstance(n, ast.Global):
            globals_decl.update(n.names)
            return
        if isinstance(n, ast.Nonlocal):
            nonlocals_decl.update(n.names)
            return
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_names.add(n.name)
            for dec in n.decorator_list:
                _walk_own(dec)
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                _walk_own(d)
            return
        if isinstance(n, ast.ClassDef):
            local_names.add(n.name)
            for dec in n.decorator_list:
                _walk_own(dec)
            for b in list(n.bases) + [kw.value for kw in n.keywords]:
                _walk_own(b)
            return
        if isinstance(n, ast.Lambda):
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                _walk_own(d)
            return
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for alias in n.names:
                if alias.name != "*":
                    local_names.add(
                        alias.asname
                        or (alias.name.split(".")[0] if isinstance(n, ast.Import) else alias.name)
                    )
            return
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            local_names.add(n.id)
            return
        if isinstance(n, ast.ExceptHandler) and n.name:
            local_names.add(n.name)
        elif hasattr(ast, "MatchAs") and isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            local_names.add(n.name)
        elif hasattr(ast, "MatchMapping") and isinstance(n, ast.MatchMapping) and n.rest:
            local_names.add(n.rest)
        elif hasattr(ast, "TypeAlias") and isinstance(n, ast.TypeAlias) and isinstance(n.name, ast.Name):
            local_names.add(n.name.id)
        for child in ast.iter_child_nodes(n):
            _walk_own(child)

    if isinstance(scope_node, ast.Module):
        for s in scope_node.body:
            _walk_own(s)
    elif isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for s in scope_node.body:
            _walk_own(s)
    elif isinstance(scope_node, ast.Lambda):
        _walk_own(scope_node.body)
    return local_names - globals_decl - nonlocals_decl, globals_decl, nonlocals_decl


def _build_lexical_trigger_info(tree: ast.AST) -> _LexicalTriggerInfo:
    mod_id = id(tree)
    lexical_chains: dict[int, tuple[int, ...]] = {mod_id: (mod_id,)}
    scope_nodes: list[ast.AST] = [tree]
    node_enclosing_scope: dict[int, int] = {}

    def _index_scopes(n: ast.AST, fn_chain: tuple[int, ...], cur_scope_id: int) -> None:
        node_enclosing_scope[id(n)] = cur_scope_id
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in n.decorator_list:
                _index_scopes(dec, fn_chain, cur_scope_id)
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                _index_scopes(d, fn_chain, cur_scope_id)
            new_chain = fn_chain + (id(n),)
            lexical_chains[id(n)] = new_chain
            scope_nodes.append(n)
            for s in n.body:
                _index_scopes(s, new_chain, id(n))
            return
        if isinstance(n, ast.Lambda):
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                _index_scopes(d, fn_chain, cur_scope_id)
            new_chain = fn_chain + (id(n),)
            lexical_chains[id(n)] = new_chain
            scope_nodes.append(n)
            _index_scopes(n.body, new_chain, id(n))
            return
        if isinstance(n, ast.ClassDef):
            for dec in n.decorator_list:
                _index_scopes(dec, fn_chain, cur_scope_id)
            for b in list(n.bases) + [kw.value for kw in n.keywords]:
                _index_scopes(b, fn_chain, cur_scope_id)
            # Class body statements execute in class scope, while nested functions resolve LEGB via fn_chain.
            lexical_chains[id(n)] = fn_chain + (id(n),)
            for s in n.body:
                _index_scopes(s, fn_chain, id(n))
            return
        for child in ast.iter_child_nodes(n):
            _index_scopes(child, fn_chain, cur_scope_id)

    for top_s in tree.body:
        _index_scopes(top_s, (mod_id,), mod_id)

    scope_bounds: dict[int, frozenset[str]] = {}
    scope_globals: dict[int, set[str]] = {}
    scope_nonlocals: dict[int, set[str]] = {}
    for sn in scope_nodes:
        loc, glb, nloc = _collect_own_scope_lexical_bindings(sn)
        scope_bounds[id(sn)] = frozenset(loc)
        scope_globals[id(sn)] = glb
        scope_nonlocals[id(sn)] = nloc
    for cn in ast.walk(tree):
        if isinstance(cn, ast.ClassDef):
            c_loc: set[str] = set()
            c_glb: set[str] = set()
            for cs in cn.body:
                if isinstance(cs, ast.Global):
                    c_glb.update(cs.names)
                elif isinstance(cs, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    c_loc.add(cs.name)
                elif isinstance(cs, ast.Assign):
                    for t in cs.targets:
                        _collect_target_var_names(t, c_loc)
                elif isinstance(cs, ast.AnnAssign) and isinstance(cs.target, ast.Name):
                    c_loc.add(cs.target.id)
            scope_bounds[id(cn)] = frozenset(c_loc - c_glb)
            scope_globals[id(cn)] = c_glb
            scope_nonlocals[id(cn)] = set()

    def _resolve_load(scope_id: int, name: str) -> tuple[int, str]:
        chain = lexical_chains.get(scope_id, (mod_id,))
        for anc_id in reversed(chain):
            if name in scope_bounds.get(anc_id, ()):
                return (anc_id, name)
        return (0, name)

    def _resolve_store(scope_id: int, name: str) -> tuple[int, str]:
        if name in scope_globals.get(scope_id, ()):
            return (mod_id, name)
        if name in scope_nonlocals.get(scope_id, ()):
            chain = lexical_chains.get(scope_id, (mod_id,))
            for anc_id in reversed(chain[:-1]):
                if anc_id != mod_id and name in scope_bounds.get(anc_id, ()):
                    return (anc_id, name)
        return (scope_id, name)

    single_arg_vars_ids: set[int] = set()
    direct_call_func_ids: set[int] = set()
    benign_getattr_ids: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            direct_call_func_ids.add(id(n.func))
            fn_scope = node_enclosing_scope.get(id(n.func), mod_id)
            resolved_fn = _resolve_load(fn_scope, n.func.id)
            if resolved_fn == (0, "vars") and len(n.args) == 1 and not n.keywords:
                single_arg_vars_ids.add(id(n.func))
            if (
                resolved_fn in {(0, "getattr"), (0, "hasattr")}
                and len(n.args) >= 2
                and isinstance(n.args[1], ast.Constant)
                and isinstance(n.args[1].value, str)
                and n.args[1].value not in _ANNOTATION_EVAL_ATTRS
            ):
                benign_getattr_ids.add(id(n.func))

    single_refl: set[tuple[int, str]] = {(0, k) for k in _SINGLE_FRAME_REFL_BUILTINS}
    multi_refl: set[tuple[int, str]] = {(0, k) for k in _MULTI_FRAME_REFL_BUILTINS}
    ann_eval: set[tuple[int, str]] = {(0, k) for k in _ANNOTATION_EVAL_SEED_NAMES}

    def _subtree_returns_single_refl(sub_root: ast.AST) -> bool:
        for sn in ast.walk(sub_root):
            if isinstance(sn, ast.Name) and isinstance(sn.ctx, ast.Load):
                if id(sn) in single_arg_vars_ids or id(sn) in direct_call_func_ids:
                    continue
                sc = node_enclosing_scope.get(id(sn), mod_id)
                if _resolve_load(sc, sn.id) in single_refl:
                    return True
        return False

    def _subtree_has_multi_refl(sub_root: ast.AST) -> bool:
        for sn in ast.walk(sub_root):
            if isinstance(sn, ast.Attribute) and sn.attr in _FRAME_REFLECTION_ATTRS:
                return True
            if isinstance(sn, ast.Name) and isinstance(sn.ctx, ast.Load):
                if id(sn) in single_arg_vars_ids:
                    continue
                sc = node_enclosing_scope.get(id(sn), mod_id)
                if _resolve_load(sc, sn.id) in multi_refl:
                    return True
        return False

    def _subtree_has_ann_eval(sub_root: ast.AST) -> bool:
        for sn in ast.walk(sub_root):
            if isinstance(sn, ast.Attribute) and sn.attr in _ANNOTATION_EVAL_ATTRS:
                return True
            if isinstance(sn, ast.Call) and isinstance(sn.func, ast.Attribute) and sn.func.attr in {
                "__getattribute__",
                "__getattr__",
            }:
                attr_arg = (
                    sn.args[1]
                    if (
                        len(sn.args) >= 2
                        and isinstance(sn.func.value, ast.Name)
                        and sn.func.value.id in {"object", "type", "builtins", "__builtins__"}
                    )
                    else (sn.args[0] if sn.args else None)
                )
                if not (
                    attr_arg is not None
                    and isinstance(attr_arg, ast.Constant)
                    and isinstance(attr_arg.value, str)
                    and attr_arg.value not in _ANNOTATION_EVAL_ATTRS
                ):
                    return True
            if isinstance(sn, ast.Name) and isinstance(sn.ctx, ast.Load):
                if id(sn) in benign_getattr_ids:
                    continue
                sc = node_enclosing_scope.get(id(sn), mod_id)
                if _resolve_load(sc, sn.id) in ann_eval:
                    return True
        return False

    changed = True
    while changed:
        changed = False
        for n in ast.walk(tree):
            sc = node_enclosing_scope.get(id(n), mod_id)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                b_key = _resolve_store(sc, n.name)
                if b_key not in multi_refl and (
                    _subtree_has_multi_refl(n) or _subtree_returns_single_refl(n)
                ):
                    multi_refl.add(b_key)
                    changed = True
                if b_key not in ann_eval and _subtree_has_ann_eval(n):
                    ann_eval.add(b_key)
                    changed = True
            elif isinstance(n, ast.ClassDef):
                b_key = _resolve_store(sc, n.name)
                if b_key not in multi_refl and (
                    _subtree_has_multi_refl(n) or _subtree_returns_single_refl(n)
                ):
                    multi_refl.add(b_key)
                    changed = True
                if b_key not in ann_eval and _subtree_has_ann_eval(n):
                    ann_eval.add(b_key)
                    changed = True
            elif isinstance(n, ast.Assign):
                is_sr = _subtree_returns_single_refl(n.value)
                is_mr = _subtree_has_multi_refl(n.value)
                is_ae = _subtree_has_ann_eval(n.value)
                if is_sr or is_mr or is_ae:
                    t_names: set[str] = set()
                    for t in n.targets:
                        _collect_target_var_names(t, t_names)
                    for tn in t_names:
                        tk = _resolve_store(sc, tn)
                        if is_sr and tk not in single_refl:
                            single_refl.add(tk)
                            changed = True
                        if is_mr and tk not in multi_refl:
                            multi_refl.add(tk)
                            changed = True
                        if is_ae and tk not in ann_eval:
                            ann_eval.add(tk)
                            changed = True
            elif isinstance(n, ast.AnnAssign) and n.value is not None:
                is_sr = _subtree_returns_single_refl(n.value)
                is_mr = _subtree_has_multi_refl(n.value)
                is_ae = _subtree_has_ann_eval(n.value)
                if is_sr or is_mr or is_ae:
                    t_names = set()
                    _collect_target_var_names(n.target, t_names)
                    for tn in t_names:
                        tk = _resolve_store(sc, tn)
                        if is_sr and tk not in single_refl:
                            single_refl.add(tk)
                            changed = True
                        if is_mr and tk not in multi_refl:
                            multi_refl.add(tk)
                            changed = True
                        if is_ae and tk not in ann_eval:
                            ann_eval.add(tk)
                            changed = True
            elif isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
                tk = _resolve_store(sc, n.target.id)
                if _subtree_returns_single_refl(n.value) and tk not in single_refl:
                    single_refl.add(tk)
                    changed = True
                if _subtree_has_multi_refl(n.value) and tk not in multi_refl:
                    multi_refl.add(tk)
                    changed = True
                if _subtree_has_ann_eval(n.value) and tk not in ann_eval:
                    ann_eval.add(tk)
                    changed = True
            elif isinstance(n, ast.ImportFrom):
                for alias in n.names:
                    if alias.name == "*":
                        continue
                    bn = alias.asname or alias.name
                    tk = _resolve_store(sc, bn)
                    if alias.name in _SINGLE_FRAME_REFL_BUILTINS and tk not in single_refl:
                        single_refl.add(tk)
                        changed = True
                    if alias.name in _MULTI_FRAME_REFL_BUILTINS and tk not in multi_refl:
                        multi_refl.add(tk)
                        changed = True
                    if (
                        alias.name in _ANNOTATION_EVAL_SEED_NAMES
                        or n.module in {"annotationlib", "dataclasses", "pydantic"}
                    ) and tk not in ann_eval:
                        ann_eval.add(tk)
                        changed = True
            elif isinstance(n, ast.Import):
                for alias in n.names:
                    bn = alias.asname or alias.name.split(".")[0]
                    if alias.name.split(".")[0] in {"annotationlib", "dataclasses", "pydantic"}:
                        tk = _resolve_store(sc, bn)
                        if tk not in ann_eval:
                            ann_eval.add(tk)
                            changed = True

    return _LexicalTriggerInfo(
        mod_id=mod_id,
        lexical_chains=lexical_chains,
        scope_bounds=scope_bounds,
        single_frame_refl_bindings=frozenset(single_refl),
        multi_frame_refl_bindings=frozenset(multi_refl),
        ann_eval_bindings=frozenset(ann_eval),
        single_arg_vars_ids=frozenset(single_arg_vars_ids),
        benign_getattr_ids=frozenset(benign_getattr_ids),
    )


def _iter_fn_own_executed_nodes(
    fn_node: ast.AST,
    *,
    include_annotations: bool = False,
) -> Iterable[ast.AST]:
    def _walk_node(n: ast.AST) -> Iterable[ast.AST]:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in n.decorator_list:
                yield from _walk_node(dec)
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                yield from _walk_node(d)
            if include_annotations:
                for arg_n in (
                    list(n.args.posonlyargs)
                    + list(n.args.args)
                    + list(n.args.kwonlyargs)
                    + ([n.args.vararg] if n.args.vararg is not None else [])
                    + ([n.args.kwarg] if n.args.kwarg is not None else [])
                ):
                    if arg_n.annotation is not None:
                        yield from _walk_node(arg_n.annotation)
                if n.returns is not None:
                    yield from _walk_node(n.returns)
                for tp in getattr(n, "type_params", ()):
                    yield from _walk_node(tp)
            return
        if isinstance(n, ast.Lambda):
            yield n
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                yield from _walk_node(d)
            return
        if isinstance(n, ast.ClassDef):
            for dec in n.decorator_list:
                yield from _walk_node(dec)
            if include_annotations:
                for tp in getattr(n, "type_params", ()):
                    yield from _walk_node(tp)
            for b in list(n.bases) + [kw.value for kw in n.keywords]:
                yield from _walk_node(b)
            for c_stmt in n.body:
                yield from _walk_node(c_stmt)
            return
        if isinstance(n, ast.AnnAssign):
            yield n
            yield from _walk_node(n.target)
            if include_annotations:
                yield from _walk_node(n.annotation)
            if n.value is not None:
                yield from _walk_node(n.value)
            return
        if hasattr(ast, "TypeAlias") and isinstance(n, ast.TypeAlias):
            yield n
            if include_annotations:
                for tp in getattr(n, "type_params", ()):
                    yield from _walk_node(tp)
                yield from _walk_node(n.value)
            return
        yield n
        for child in ast.iter_child_nodes(n):
            yield from _walk_node(child)

    body_items = fn_node.body if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)) else [fn_node.body]
    for item in body_items:
        yield from _walk_node(item)


def _collect_direct_nested_fns_and_classes(
    fn_node: ast.AST,
    *,
    include_annotations: bool = False,
) -> tuple[list[ast.FunctionDef | ast.AsyncFunctionDef], list[ast.ClassDef]]:
    fns: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    classes: list[ast.ClassDef] = []

    def _scan(n: ast.AST) -> None:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fns.append(n)
            for dec in n.decorator_list:
                _scan(dec)
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                _scan(d)
            if include_annotations:
                for arg_n in (
                    list(n.args.posonlyargs)
                    + list(n.args.args)
                    + list(n.args.kwonlyargs)
                    + ([n.args.vararg] if n.args.vararg is not None else [])
                    + ([n.args.kwarg] if n.args.kwarg is not None else [])
                ):
                    if arg_n.annotation is not None:
                        _scan(arg_n.annotation)
                if n.returns is not None:
                    _scan(n.returns)
                for tp in getattr(n, "type_params", ()):
                    _scan(tp)
            return
        if isinstance(n, ast.Lambda):
            for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                _scan(d)
            return
        if isinstance(n, ast.ClassDef):
            classes.append(n)
            for dec in n.decorator_list:
                _scan(dec)
            if include_annotations:
                for tp in getattr(n, "type_params", ()):
                    _scan(tp)
            for b in list(n.bases) + [kw.value for kw in n.keywords]:
                _scan(b)
            for c_stmt in n.body:
                _scan(c_stmt)
            return
        if isinstance(n, ast.AnnAssign):
            _scan(n.target)
            if include_annotations:
                _scan(n.annotation)
            if n.value is not None:
                _scan(n.value)
            return
        if hasattr(ast, "TypeAlias") and isinstance(n, ast.TypeAlias):
            if include_annotations:
                for tp in getattr(n, "type_params", ()):
                    _scan(tp)
                _scan(n.value)
            return
        for child in ast.iter_child_nodes(n):
            _scan(child)

    body_items = fn_node.body if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)) else [fn_node.body]
    for item in body_items:
        _scan(item)
    return fns, classes


def _compute_dead_nested_fn_ids(
    tree: ast.AST,
    trig_info: _LexicalTriggerInfo,
) -> frozenset[int]:
    dead: set[int] = set()
    for enc in ast.walk(tree):
        if not isinstance(enc, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if id(enc) in dead:
            continue
        prelim_nodes = list(_iter_fn_own_executed_nodes(enc, include_annotations=False))
        inc_ann = trig_info.nodes_eval_annotations(id(enc), prelim_nodes)
        direct_nested, direct_classes = _collect_direct_nested_fns_and_classes(
            enc, include_annotations=inc_ann
        )
        if not direct_nested:
            continue
        own_nodes = (
            list(_iter_fn_own_executed_nodes(enc, include_annotations=True))
            if inc_ann
            else prelim_nodes
        )
        if trig_info.nodes_reflect_frame(id(enc), own_nodes):
            continue
        own_loads = {n.id for n in own_nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        cls_method_ids: dict[int, set[int]] = {}
        live_cls_fn_ids: set[int] = set()
        for cls_n in direct_classes:
            m_ids = {
                id(sub)
                for sub in ast.walk(cls_n)
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            cls_method_ids[id(cls_n)] = m_ids
            if cls_n.decorator_list or cls_n.bases or cls_n.keywords or cls_n.name in own_loads:
                live_cls_fn_ids.update(m_ids)
        live_work: list[ast.FunctionDef | ast.AsyncFunctionDef] = [
            nf
            for nf in direct_nested
            if nf.decorator_list or nf.name in own_loads or id(nf) in live_cls_fn_ids
        ]
        live_ids = {id(nf) for nf in live_work}
        all_live = False
        while live_work:
            cur_nf = live_work.pop()
            if trig_info.nodes_reflect_frame(id(cur_nf), ast.walk(cur_nf)):
                all_live = True
                break
            if not inc_ann and trig_info.nodes_eval_annotations(id(cur_nf), ast.walk(cur_nf)):
                inc_ann = True
                direct_nested, direct_classes = _collect_direct_nested_fns_and_classes(
                    enc, include_annotations=True
                )
                for extra_n in _iter_fn_own_executed_nodes(enc, include_annotations=True):
                    if isinstance(extra_n, ast.Name) and isinstance(extra_n.ctx, ast.Load):
                        for cand in direct_nested:
                            if id(cand) not in live_ids and cand.name == extra_n.id:
                                live_ids.add(id(cand))
                                live_work.append(cand)
            sub_loads = {
                n.id
                for n in _iter_fn_own_executed_nodes(cur_nf, include_annotations=inc_ann)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
            }
            for cls_n in direct_classes:
                if cls_n.name in sub_loads:
                    for cand in direct_nested:
                        if id(cand) in cls_method_ids.get(id(cls_n), ()) and id(cand) not in live_ids:
                            live_ids.add(id(cand))
                            live_work.append(cand)
            for cand in direct_nested:
                if id(cand) not in live_ids and cand.name in sub_loads:
                    live_ids.add(id(cand))
                    live_work.append(cand)
        if all_live:
            continue
        for nf in direct_nested:
            if id(nf) not in live_ids:
                for sub in ast.walk(nf):
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                        dead.add(id(sub))
    return frozenset(dead)


def _callable_mutates_cm_dunders(node: ast.AST, dead_fn_ids: frozenset[int] = frozenset()) -> bool:
    def _walk(cur_n: ast.AST) -> bool:
        for sub in ast.iter_child_nodes(cur_n):
            if id(sub) in dead_fn_ids:
                continue
            if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                if _is_cm_dunder_or_stdlib_attr(sub.attr):
                    return True
            if isinstance(sub, ast.Subscript) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                if not (isinstance(sub.slice, ast.Constant) and isinstance(sub.slice.value, str)) or (
                    _is_cm_dunder_or_stdlib_attr(sub.slice.value)
                ):
                    return True
            if isinstance(sub, ast.Call) and _call_may_mutate_cm_dunder(sub):
                return True
            if _walk(sub):
                return True
        return False

    return _walk(node)


def _callable_deletes_param_attrs(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Del):
            return True
        if (
            isinstance(sub, ast.Subscript)
            and isinstance(sub.ctx, ast.Del)
            and (
                (isinstance(sub.value, ast.Attribute) and sub.value.attr == "__dict__")
                or (
                    isinstance(sub.value, ast.Call)
                    and isinstance(sub.value.func, ast.Name)
                    and sub.value.func.id == "vars"
                )
            )
        ):
            return True
        if isinstance(sub, ast.Call):
            if isinstance(sub.func, ast.Name) and sub.func.id == "delattr":
                return True
            if isinstance(sub.func, ast.Attribute):
                if sub.func.attr == "__delattr__":
                    return True
                if sub.func.attr in {"pop", "popitem", "clear"} and (
                    (isinstance(sub.func.value, ast.Attribute) and sub.func.value.attr == "__dict__")
                    or (
                        isinstance(sub.func.value, ast.Call)
                        and isinstance(sub.func.value.func, ast.Name)
                        and sub.func.value.func.id == "vars"
                    )
                ):
                    return True
    return False


def _callable_mutates_instance_cls(node: ast.AST) -> bool:
    if not _callable_mutates_params(node):
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr == "__class__":
            return True
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "type":
            return True
    return False


def _body_has_delete_effect(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Delete):
            return True
        if isinstance(sub, ast.Call):
            if isinstance(sub.func, ast.Name) and sub.func.id == "delattr":
                return True
            if isinstance(sub.func, ast.Attribute) and sub.func.attr in {
                "pop",
                "popitem",
                "clear",
                "__delattr__",
                "__delitem__",
            }:
                return True
    return False


def _body_touches_taint(node: ast.AST, state: State, ctx: _ScopeCtx) -> bool:
    tainted_names = (
        state.imported
        | state.tainted_containers
        | ctx.late_module_imports
        | ctx.late_module_containers
    )
    tainted_aids = state.tainted_allocs | ctx.pinned_allocs
    wild = state.wildcard_imported or ctx.late_module_wildcard
    walk_roots: list[ast.AST] = (
        list(node.body)
        + list(node.args.defaults)
        + [d for d in node.args.kw_defaults if d is not None]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        else [node]
    )
    for root_node in walk_roots:
        for sub in ast.walk(root_node):
            if isinstance(sub, (ast.Import, ast.ImportFrom)):
                return True
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in _REFLECTIVE_CALLS:
                return True
            if (
                isinstance(sub, ast.Name)
                and isinstance(sub.ctx, ast.Load)
                and sub.id in (_MUTATING_REFLECTIVE_CALLS | {"__builtins__", "__import__"})
            ):
                return True
            if isinstance(sub, ast.Attribute) and sub.attr.startswith("__"):
                return True
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if (
                    sub.id in tainted_names
                    or bool(_var_alloc_ids(state, sub.id) & (tainted_aids | _REFLECTIVE_OR_MUTATOR_SENTINELS))
                    or (wild and sub.id not in state.defined)
                ):
                    return True
    return False


def _is_valid_contextmanager_dec_expr(
    dec: ast.AST,
    state: State,
    receiver: str | None,
) -> bool:
    aids = _expr_allocs(dec, state, receiver)
    if _CONTEXTMANAGER_DEC_ID not in aids:
        return False
    for aid in aids:
        if aid == _CONTEXTMANAGER_DEC_ID:
            continue
        if aid in _ALL_STDLIB_CM_IDS:
            if aid in state.mutated_cm_allocs or aid in state.wiped_member_allocs:
                return False
        else:
            return False
    return True


def _is_tainted_decorator(
    dec: ast.AST,
    state: State,
    receiver: str | None,
    alias_memo: dict[int, bool],
    seq_memo: dict[int, bool],
) -> bool:
    if _is_valid_contextmanager_dec_expr(dec, state, receiver):
        return False
    if isinstance(dec, ast.Name):
        if (
            dec.id in _SAFE_BUILTIN_DECORATORS
            and dec.id not in state.imported
            and dec.id not in state.defined
            and dec.id not in state.tainted_containers
            and not state.wildcard_imported
        ):
            return False
        if dec.id in state.trusted_decorators and dec.id not in state.tainted_containers:
            return False
        return True
    if (
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Name)
        and dec.func.id in state.trusted_decorators
        and dec.func.id not in state.tainted_containers
    ):
        call_args = list(dec.args) + [kw.value for kw in dec.keywords]
        return any(
            _is_imported_alias_expr(a, state, receiver, alias_memo, seq_memo)
            or _is_tainted_carrier_expr(a, state, receiver, alias_memo, seq_memo)
            for a in call_args
        )
    return True


def _is_hollow_delegation_stub(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
    state: State,
    ctx: _ScopeCtx,
) -> bool:
    rem = list(stmt.body)
    if (
        rem
        and isinstance(rem[0], ast.Expr)
        and isinstance(rem[0].value, ast.Constant)
        and isinstance(rem[0].value.value, str)
    ):
        rem = rem[1:]
    local_imp: set[str] = set()
    local_wild = False
    while rem and isinstance(rem[0], (ast.Import, ast.ImportFrom)):
        imp_stmt = rem.pop(0)
        for alias in imp_stmt.names:
            if alias.name == "*":
                local_wild = True
            else:
                bound = alias.asname or (
                    alias.name.split(".")[0] if isinstance(imp_stmt, ast.Import) else alias.name
                )
                local_imp.add(bound)
    if len(rem) != 1 or not isinstance(rem[0], ast.Return) or rem[0].value is None:
        return False
    val = rem[0].value
    if isinstance(val, ast.Await):
        val = val.value
    tainted_names = (
        state.imported
        | state.tainted_containers
        | ctx.late_module_imports
        | ctx.late_module_containers
        | local_imp
    )
    wild = state.wildcard_imported or ctx.late_module_wildcard or local_wild
    if isinstance(val, ast.Name):
        all_params = {
            a.arg
            for a in (list(stmt.args.posonlyargs) + list(stmt.args.args) + list(stmt.args.kwonlyargs))
        }
        if stmt.args.vararg is not None:
            all_params.add(stmt.args.vararg.arg)
        if stmt.args.kwarg is not None:
            all_params.add(stmt.args.kwarg.arg)
        if val.id in all_params:
            return False
        return (
            val.id in tainted_names
            or bool(_var_alloc_ids(state, val.id) & (state.tainted_allocs | ctx.pinned_allocs))
            or (wild and val.id not in state.defined)
        )
    if isinstance(val, (ast.Attribute, ast.Subscript)):
        pos_args = list(stmt.args.posonlyargs) + list(stmt.args.args)
        recv_name = pos_args[0].arg if (ctx.in_class and pos_args) else None
        if recv_name is not None and isinstance(val, ast.Attribute) and isinstance(val.value, ast.Name) and val.value.id == recv_name:
            return False
        return _expr_touches_imported(val, state, None) or (
            isinstance(val, ast.Attribute)
            and isinstance(val.value, ast.Name)
            and val.value.id in tainted_names
        ) or (
            isinstance(val, ast.Subscript)
            and isinstance(val.value, ast.Name)
            and val.value.id in tainted_names
        )
    if not isinstance(val, ast.Call):
        return False
    func = val.func
    if isinstance(func, ast.Name):
        if func.id == stmt.name:
            return False
        return (
            func.id in tainted_names
            or bool(_var_alloc_ids(state, func.id) & (state.tainted_allocs | ctx.pinned_allocs))
            or (wild and func.id not in state.defined)
            or func.id in _REFLECTIVE_CALLS
        )
    return True


def _scan_function_global_taints(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    outer_state: State,
    late_module_imports: frozenset[str] = frozenset(),
    late_module_containers: frozenset[str] = frozenset(),
    pinned_allocs: frozenset[int] = frozenset(),
    def_node_ids: frozenset[int] = frozenset(),
    literal_container_ids: frozenset[int] = frozenset(),
    late_module_wildcard: bool = False,
) -> tuple[
    set[str],
    set[str],
    set[int],
    set[tuple[int, int]],
    set[tuple[int, str]],
    set[int],
    set[int],
    set[int],
    bool,
]:
    global _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID
    global_names = {
        name
        for node in ast.walk(fn)
        if isinstance(node, ast.Global)
        for name in node.names
    }
    nonlocal_names = frozenset(
        name
        for node in ast.walk(fn)
        if isinstance(node, ast.Nonlocal)
        for name in node.names
    )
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

    probe_ctx = _ScopeCtx(
        in_class=False,
        receiver=None,
        global_taints=set(),
        late_module_imports=late_module_imports,
        late_module_containers=late_module_containers,
        pinned_allocs=pinned_allocs,
        def_node_ids=def_node_ids,
        literal_container_ids=literal_container_ids,
        late_module_wildcard=late_module_wildcard,
    )
    touches = _body_touches_taint(fn, outer_state, probe_ctx)
    if (
        not global_names
        and not touches
        and not _body_has_delete_effect(fn)
        and not _callable_mutates_params(fn)
    ):
        return set(), set(), set(), set(), set(), set(), set(), set(), False

    pinned_nl = nonlocal_names if touches else frozenset()
    outer_var_allocs = frozenset((v, aid) for (v, aid) in outer_state.var_allocs if v not in local_assigned)
    fn_entry = State(
        imported=(outer_state.imported | late_module_imports | pinned_nl),
        raw_imports=outer_state.raw_imports - local_assigned,
        import_origins=frozenset(t for t in outer_state.import_origins if t[0] not in local_assigned),
        trusted_decorators=outer_state.trusted_decorators - local_assigned,
        tainted_containers=(outer_state.tainted_containers | late_module_containers | pinned_nl),
        defined=(outer_state.defined - local_assigned) - (outer_state.imported | late_module_imports | pinned_nl),
        var_allocs=outer_var_allocs,
        linked_allocs=outer_state.linked_allocs,
        tainted_allocs=_propagate_tainted_allocs(
            outer_state.tainted_allocs | pinned_allocs, outer_state.linked_allocs
        ),
        mutated_tainted_allocs=outer_state.mutated_tainted_allocs,
        tainted_member_allocs=outer_state.tainted_member_allocs,
        wiped_member_allocs=outer_state.wiped_member_allocs,
        mutated_cm_allocs=outer_state.mutated_cm_allocs,
        nonsuppressing_cls_ids=outer_state.nonsuppressing_cls_ids,
        nonsuppressing_cls_allocs=outer_state.nonsuppressing_cls_allocs,
        cls_member_def_allocs=outer_state.cls_member_def_allocs,
        nonsuppressing_cm_fn_ids=outer_state.nonsuppressing_cm_fn_ids,
        nonsuppressing_raw_gen_fn_ids=outer_state.nonsuppressing_raw_gen_fn_ids,
        wildcard_imported=outer_state.wildcard_imported or late_module_wildcard,
    )

    nested_taints: set[str] = set()
    fn_ctx = _ScopeCtx(
        in_class=False,
        receiver=None,
        global_taints=nested_taints,
        in_function=True,
        late_module_imports=late_module_imports,
        late_module_containers=late_module_containers,
        pinned_nonlocals=pinned_nl,
        pinned_allocs=pinned_allocs,
        def_node_ids=def_node_ids,
        literal_container_ids=literal_container_ids,
        late_module_wildcard=late_module_wildcard,
    )
    prev_scope = (_CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID)
    _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = "function", None
    try:
        fn_res = _exec_stmts(fn.body, fn_entry, fn_ctx)
    finally:
        _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = prev_scope
    all_states = list(fn_res.observed) + list(fn_res.returns) + ([fn_res.normal] if fn_res.normal is not None else [])
    tainted_globals: set[str] = set(nested_taints)
    tainted_global_containers: set[str] = set()
    tainted_global_allocs: set[int] = set()
    linked_out: set[tuple[int, int]] = set()
    tainted_members_out: set[tuple[int, str]] = set()
    wiped_members_out: set[int] = set()
    mutated_allocs_out: set[int] = set()
    mutated_cm_out: set[int] = set()
    module_wiped_out = False
    baseline_containers = fn_entry.tainted_containers
    for s in all_states:
        tainted_globals.update(global_names & (s.imported | s.deleted_vars))
        tainted_globals.update(s.module_invalid_vars)
        tainted_global_containers.update(global_names & s.tainted_containers)
        tainted_global_containers.update((s.tainted_containers - baseline_containers) - local_assigned)
        tainted_global_allocs.update(s.tainted_allocs)
        linked_out.update(s.linked_allocs)
        tainted_members_out.update(s.tainted_member_allocs)
        wiped_members_out.update(s.wiped_member_allocs)
        mutated_allocs_out.update(s.mutated_tainted_allocs)
        mutated_cm_out.update(s.mutated_cm_allocs)
        if s.module_wiped:
            module_wiped_out = True
        if s.wildcard_imported:
            tainted_globals.update(global_names - s.defined)
    return (
        tainted_globals,
        tainted_global_containers,
        tainted_global_allocs,
        linked_out,
        tainted_members_out,
        wiped_members_out,
        mutated_allocs_out,
        mutated_cm_out,
        module_wiped_out,
    )


def _scan_method_self_attrs(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    outer_state: State,
    ctx: _ScopeCtx,
) -> tuple[set[str], frozenset[tuple[int, str]], frozenset[int], frozenset[int], frozenset[int], frozenset[int]]:
    global _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID, _TREE_FN_WIPED_MODULE
    is_classmethod = any(isinstance(d, ast.Name) and d.id == "classmethod" for d in fn.decorator_list)
    is_staticmethod = any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in fn.decorator_list)
    all_args = list(fn.args.posonlyargs) + list(fn.args.args)
    if (not all_args or is_staticmethod) and not _body_touches_taint(fn, outer_state, ctx) and not _body_has_delete_effect(fn):
        return set(), frozenset(), frozenset(), frozenset(), frozenset(), frozenset()
    receiver = None if (is_classmethod or is_staticmethod or not all_args) else all_args[0].arg
    arg_names = {a.arg for a in all_args}
    if fn.args.vararg is not None:
        arg_names.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        arg_names.add(fn.args.kwarg.arg)
    arg_names.update(a.arg for a in fn.args.kwonlyargs)

    param_defaults: dict[str, ast.AST | None] = {}
    n_no_def = len(all_args) - len(fn.args.defaults)
    for idx, arg_obj in enumerate(all_args):
        param_defaults[arg_obj.arg] = fn.args.defaults[idx - n_no_def] if idx >= n_no_def else None
    for kw_arg, kw_def in zip(fn.args.kwonlyargs, fn.args.kw_defaults):
        param_defaults[kw_arg.arg] = kw_def
    if fn.args.vararg is not None:
        param_defaults[fn.args.vararg.arg] = None
    if fn.args.kwarg is not None:
        param_defaults[fn.args.kwarg.arg] = None

    cls_called_with_taint = (
        ctx.enclosing_cls_id is not None and ctx.enclosing_cls_id in outer_state.tainted_init_cls_ids
    )
    clean_params: set[str] = set()
    param_alloc_pairs: set[tuple[str, int]] = set()
    for p_name, def_expr in param_defaults.items():
        if def_expr is not None:
            for aid in _expr_allocs(def_expr, outer_state, None):
                param_alloc_pairs.add((p_name, aid))
        is_recv_or_cls = (p_name == receiver) or (is_classmethod and bool(all_args) and p_name == all_args[0].arg)
        if (
            not is_recv_or_cls
            and not cls_called_with_taint
            and def_expr is not None
            and not _is_imported_alias_expr(def_expr, outer_state, None)
            and not _is_tainted_carrier_expr(def_expr, outer_state, None)
            and not _expr_touches_imported(def_expr, outer_state, None)
            and not bool(
                (_expr_allocs(def_expr, outer_state, None) - ctx.def_node_ids)
                & outer_state.mutated_tainted_allocs
            )
        ):
            clean_params.add(p_name)

    tainted_params = arg_names - clean_params
    eff_imp = ((outer_state.imported | ctx.late_module_imports) - clean_params) | tainted_params
    eff_cont = ((outer_state.tainted_containers | ctx.late_module_containers) - clean_params) | tainted_params
    extra_v_allocs = (
        (
            frozenset({(all_args[0].arg, ctx.enclosing_cls_id)})
            if (is_classmethod and all_args and ctx.enclosing_cls_id is not None)
            else frozenset()
        )
        | (
            frozenset({(receiver, -ctx.enclosing_cls_id)})
            if (receiver is not None and ctx.enclosing_cls_id is not None)
            else frozenset()
        )
        | frozenset(param_alloc_pairs)
    )
    extra_a_allocs = (
        frozenset({("__class__", ctx.enclosing_cls_id)})
        if (receiver is not None and ctx.enclosing_cls_id is not None)
        else frozenset()
    )
    method_entry = State(
        imported=eff_imp,
        raw_imports=outer_state.raw_imports - arg_names,
        import_origins=frozenset(t for t in outer_state.import_origins if t[0] not in arg_names),
        trusted_decorators=outer_state.trusted_decorators - arg_names,
        tainted_containers=eff_cont,
        defined=((outer_state.defined - arg_names - eff_imp) | frozenset(clean_params)),
        var_allocs=frozenset((v, aid) for (v, aid) in outer_state.var_allocs if v not in arg_names)
        | extra_v_allocs,
        attr_allocs=extra_a_allocs,
        linked_allocs=outer_state.linked_allocs,
        tainted_allocs=_propagate_tainted_allocs(
            outer_state.tainted_allocs | ctx.pinned_allocs, outer_state.linked_allocs
        ),
        mutated_tainted_allocs=outer_state.mutated_tainted_allocs,
        tainted_member_allocs=outer_state.tainted_member_allocs,
        wiped_member_allocs=outer_state.wiped_member_allocs,
        mutated_cm_allocs=outer_state.mutated_cm_allocs,
        nonsuppressing_cls_ids=outer_state.nonsuppressing_cls_ids,
        nonsuppressing_cls_allocs=outer_state.nonsuppressing_cls_allocs,
        cls_member_def_allocs=outer_state.cls_member_def_allocs,
        nonsuppressing_cm_fn_ids=outer_state.nonsuppressing_cm_fn_ids,
        nonsuppressing_raw_gen_fn_ids=outer_state.nonsuppressing_raw_gen_fn_ids,
        tainted_init_cls_ids=outer_state.tainted_init_cls_ids,
        wildcard_imported=outer_state.wildcard_imported or ctx.late_module_wildcard,
    )
    method_ctx = replace(ctx, in_class=False, in_function=True, receiver=receiver)
    prev_scope = (_CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID)
    _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = "function", ctx.enclosing_cls_id
    try:
        res = _exec_stmts(fn.body, method_entry, method_ctx)
    finally:
        _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = prev_scope
    all_states = list(res.observed) + list(res.returns) + ([res.normal] if res.normal is not None else [])
    for s in all_states:
        ctx.global_taints.update(s.module_invalid_vars)
        if s.module_wiped:
            _TREE_FN_WIPED_MODULE = True
    tm_out = frozenset().union(*(s.tainted_member_allocs for s in all_states)) if all_states else frozenset()
    wm_out = frozenset().union(*(s.wiped_member_allocs for s in all_states)) if all_states else frozenset()
    mt_out = frozenset().union(*(s.mutated_tainted_allocs for s in all_states)) if all_states else frozenset()
    ti_out = frozenset().union(*(s.tainted_init_cls_ids for s in all_states)) if all_states else frozenset()
    mcm_out = frozenset().union(*(s.mutated_cm_allocs for s in all_states)) if all_states else frozenset()
    if ctx.enclosing_cls_id is not None and all_states:
        deleted_self_attrs = frozenset().union(*(s.deleted_attrs for s in all_states))
        if deleted_self_attrs:
            tm_out = tm_out | frozenset((ctx.enclosing_cls_id, a) for a in deleted_self_attrs)
        if any(s.wiped_attrs for s in all_states):
            wm_out = wm_out | frozenset({ctx.enclosing_cls_id})
    if receiver is None:
        return set(), tm_out, wm_out, mt_out, ti_out, mcm_out
    exits = ([res.normal] if res.normal is not None else []) + list(res.returns)
    if not exits:
        return set(), tm_out, wm_out, mt_out, ti_out, mcm_out
    joined = _join(exits)
    if fn.name not in {"__init__", "__post_init__"}:
        return set(), tm_out, wm_out, mt_out, ti_out, mcm_out
    if ctx.enclosing_cls_id is not None:
        init_bad_attrs = (
            frozenset().union(*(s.tainted_attrs | s.defined_attrs for s in all_states))
            - joined.defined_attrs
        )
        if init_bad_attrs:
            tm_out = tm_out | frozenset((ctx.enclosing_cls_id, a) for a in init_bad_attrs)
    return set(joined.defined_attrs), tm_out, wm_out, mt_out, ti_out, mcm_out


def _collect_direct_class_globals(stmts: list[ast.stmt], out: set[str]) -> None:
    for s in stmts:
        if isinstance(s, ast.Global):
            out.update(s.names)
        elif isinstance(s, ast.If):
            _collect_direct_class_globals(s.body, out)
            _collect_direct_class_globals(s.orelse, out)
        elif isinstance(s, (ast.For, ast.AsyncFor, ast.While)):
            _collect_direct_class_globals(s.body, out)
            _collect_direct_class_globals(s.orelse, out)
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            _collect_direct_class_globals(s.body, out)
        elif isinstance(s, ast.Try) or (hasattr(ast, "TryStar") and isinstance(s, ast.TryStar)):
            _collect_direct_class_globals(s.body, out)
            _collect_direct_class_globals(s.orelse, out)
            for h in s.handlers:
                _collect_direct_class_globals(h.body, out)
            _collect_direct_class_globals(s.finalbody, out)
        elif hasattr(ast, "Match") and isinstance(s, ast.Match):
            for case in s.cases:
                _collect_direct_class_globals(case.body, out)


def _collect_direct_class_bound_names(stmts: list[ast.stmt], out: set[str]) -> None:
    for s in stmts:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(s.name)
        elif isinstance(s, (ast.Import, ast.ImportFrom)):
            for alias in s.names:
                if alias.name != "*":
                    out.add(alias.asname or (alias.name.split(".")[0] if isinstance(s, ast.Import) else alias.name))
        elif isinstance(s, ast.Assign):
            for t in s.targets:
                _collect_target_var_names(t, out)
        elif isinstance(s, ast.AnnAssign) and s.value is not None:
            _collect_target_var_names(s.target, out)
        elif isinstance(s, ast.AugAssign):
            _collect_target_var_names(s.target, out)
        elif hasattr(ast, "TypeAlias") and isinstance(s, ast.TypeAlias) and isinstance(s.name, ast.Name):
            out.add(s.name.id)
        elif isinstance(s, ast.If):
            _collect_direct_class_bound_names(s.body, out)
            _collect_direct_class_bound_names(s.orelse, out)
        elif isinstance(s, (ast.For, ast.AsyncFor, ast.While)):
            if isinstance(s, (ast.For, ast.AsyncFor)):
                _collect_target_var_names(s.target, out)
            _collect_direct_class_bound_names(s.body, out)
            _collect_direct_class_bound_names(s.orelse, out)
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                if item.optional_vars is not None:
                    _collect_target_var_names(item.optional_vars, out)
            _collect_direct_class_bound_names(s.body, out)
        elif isinstance(s, ast.Try) or (hasattr(ast, "TryStar") and isinstance(s, ast.TryStar)):
            _collect_direct_class_bound_names(s.body, out)
            _collect_direct_class_bound_names(s.orelse, out)
            for h in s.handlers:
                _collect_direct_class_bound_names(h.body, out)
            _collect_direct_class_bound_names(s.finalbody, out)


def _reapply_pins(state: State, ctx: _ScopeCtx) -> State:
    cur = state
    if ctx.pinned_containers and ctx.receiver is None:
        for p in ctx.pinned_containers:
            cur = _taint_carrier_var(cur, p, None, exclude_allocs=ctx.def_node_ids)
    if ctx.pinned_nonlocals:
        for nl in ctx.pinned_nonlocals:
            cur = _bind_var(cur, nl, tainted=True, carrier=True)
    return cur


def _node_has_truthy_return_or_yield(node: ast.AST) -> bool:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(child, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(child, ast.Return):
            if child.value is not None and not (
                isinstance(child.value, ast.Constant) and not bool(child.value.value)
            ):
                return True
        if _node_has_truthy_return_or_yield(child):
            return True
    return False


def _class_is_nonsuppressing_cm(stmt: ast.ClassDef) -> bool:
    if stmt.decorator_list or stmt.keywords:
        return False
    if any(not (isinstance(b, ast.Name) and b.id == "object") for b in stmt.bases):
        return False
    enter_fns: list[ast.FunctionDef] = []
    exit_fns: list[ast.FunctionDef] = []
    own_methods: dict[str, list[ast.FunctionDef]] = {}
    forbidden_cls_names = {"__enter__", "__exit__", "__new__"}

    def _node_has_own_scope_cm_mutation(node: ast.AST, *, include_nested_defs: bool = False) -> bool:
        for child in ast.iter_child_nodes(node):
            if not include_nested_defs and isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            if isinstance(child, ast.Attribute) and isinstance(child.ctx, (ast.Store, ast.Del)):
                if _is_cm_dunder_or_stdlib_attr(child.attr):
                    return True
            elif isinstance(child, ast.Subscript) and isinstance(child.ctx, (ast.Store, ast.Del)):
                if (
                    (isinstance(child.value, ast.Attribute) and child.value.attr == "__dict__")
                    or (
                        isinstance(child.value, ast.Call)
                        and isinstance(child.value.func, ast.Name)
                        and child.value.func.id == "vars"
                    )
                ) and (
                    not (isinstance(child.slice, ast.Constant) and isinstance(child.slice.value, str))
                    or _is_cm_dunder_or_stdlib_attr(child.slice.value)
                ):
                    return True
            elif isinstance(child, ast.Call) and _call_may_mutate_cm_dunder(child):
                if isinstance(child.func, ast.Name) or (
                    isinstance(child.func, ast.Attribute)
                    and child.func.attr in {"__setattr__", "__delattr__"}
                ) or (
                    isinstance(child.func, ast.Attribute)
                    and (
                        (isinstance(child.func.value, ast.Attribute) and child.func.value.attr == "__dict__")
                        or (
                            isinstance(child.func.value, ast.Call)
                            and isinstance(child.func.value.func, ast.Name)
                            and child.func.value.func.id == "vars"
                        )
                    )
                ):
                    return True
            if _node_has_own_scope_cm_mutation(child, include_nested_defs=include_nested_defs):
                return True
        return False

    def _scan_cls_stmts(stmts: list[ast.stmt], *, top_level: bool) -> bool:
        for item in stmts:
            if isinstance(item, ast.FunctionDef):
                if item.name == "__new__":
                    return False
                if item.name == "__init__" and (not top_level or item.decorator_list):
                    return False
                own_methods.setdefault(item.name, []).append(item)
                if item.name == "__enter__":
                    if not top_level or item.decorator_list:
                        return False
                    enter_fns.append(item)
                elif item.name == "__exit__":
                    if not top_level or item.decorator_list:
                        return False
                    exit_fns.append(item)
            elif isinstance(item, ast.AsyncFunctionDef):
                if item.name in (forbidden_cls_names | {"__init__"}):
                    return False
            elif isinstance(item, ast.ClassDef):
                if item.name in (forbidden_cls_names | {"__init__"}):
                    return False
            elif isinstance(item, (ast.Import, ast.ImportFrom)):
                for alias in item.names:
                    bound = alias.asname or (
                        alias.name.split(".")[0] if isinstance(item, ast.Import) else alias.name
                    )
                    if bound in (forbidden_cls_names | {"__init__"}) or alias.name == "*":
                        return False
            else:
                if _node_has_own_scope_cm_mutation(item):
                    return False
                for child in ast.iter_child_nodes(item):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        continue
                    for sub in ast.walk(child):
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            break
                        if (
                            isinstance(sub, ast.Name)
                            and isinstance(sub.ctx, (ast.Store, ast.Del))
                            and sub.id in (forbidden_cls_names | {"__init__"})
                        ):
                            return False
                    if isinstance(child, ast.stmt) and not _scan_cls_stmts([child], top_level=False):
                        return False
                    elif not isinstance(child, ast.stmt):
                        child_stmts = [
                            gc for gc in ast.iter_child_nodes(child) if isinstance(gc, ast.stmt)
                        ]
                        if child_stmts and not _scan_cls_stmts(child_stmts, top_level=False):
                            return False
        return True

    if not _scan_cls_stmts(stmt.body, top_level=True):
        return False
    if len(enter_fns) != 1 or len(exit_fns) != 1:
        return False
    reachable_names: set[str] = {"__init__", "__enter__", "__exit__"}
    queue = [m for m in ("__init__", "__enter__", "__exit__") if m in own_methods]
    visited_callables: set[int] = set()

    def _single_node_is_cm_mutation(n: ast.AST) -> bool:
        if isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del)):
            return _is_cm_dunder_or_stdlib_attr(n.attr)
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, (ast.Store, ast.Del)):
            if (
                (isinstance(n.value, ast.Attribute) and n.value.attr == "__dict__")
                or (
                    isinstance(n.value, ast.Call)
                    and isinstance(n.value.func, ast.Name)
                    and n.value.func.id == "vars"
                )
            ) and (
                not (isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str))
                or _is_cm_dunder_or_stdlib_attr(n.slice.value)
            ):
                return True
        if isinstance(n, ast.Call) and _call_may_mutate_cm_dunder(n):
            if (
                isinstance(n.func, ast.Name)
                or (isinstance(n.func, ast.Attribute) and n.func.attr in {"__setattr__", "__delattr__"})
                or (
                    isinstance(n.func, ast.Attribute)
                    and (
                        (isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "__dict__")
                        or (
                            isinstance(n.func.value, ast.Call)
                            and isinstance(n.func.value.func, ast.Name)
                            and n.func.value.func.id == "vars"
                        )
                    )
                )
            ):
                return True
        return False

    def _check_reachable_fn(
        fn_obj: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        visible_fns: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda, ...]],
        recv_name: str | None,
    ) -> bool:
        if id(fn_obj) in visited_callables:
            return True
        visited_callables.add(id(fn_obj))
        prelim_exec = list(_iter_fn_own_executed_nodes(fn_obj, include_annotations=False))
        inc_ann = (
            _TREE_LEXICAL_TRIGGERS.nodes_eval_annotations(id(fn_obj), prelim_exec)
            if _TREE_LEXICAL_TRIGGERS is not None
            else False
        )
        direct_nested, direct_classes = _collect_direct_nested_fns_and_classes(
            fn_obj, include_annotations=inc_ann
        )
        local_map: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda]] = {}
        for nf in direct_nested:
            local_map.setdefault(nf.name, []).append(nf)
        cls_methods_map: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
        for cls_n in direct_classes:
            cls_methods_map.setdefault(cls_n.name, []).extend(
                sub
                for sub in ast.walk(cls_n)
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
            )
        named_lambda_ids: set[int] = set()
        own_exec = (
            list(_iter_fn_own_executed_nodes(fn_obj, include_annotations=True))
            if inc_ann
            else prelim_exec
        )
        for n in own_exec:
            if (
                isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and isinstance(n.value, ast.Lambda)
            ):
                local_map.setdefault(n.targets[0].id, []).append(n.value)
                named_lambda_ids.add(id(n.value))
            elif (
                isinstance(n, ast.AnnAssign)
                and isinstance(n.target, ast.Name)
                and isinstance(n.value, ast.Lambda)
            ):
                local_map.setdefault(n.target.id, []).append(n.value)
                named_lambda_ids.add(id(n.value))
            elif (
                isinstance(n, ast.NamedExpr)
                and isinstance(n.target, ast.Name)
                and isinstance(n.value, ast.Lambda)
            ):
                local_map.setdefault(n.target.id, []).append(n.value)
                named_lambda_ids.add(id(n.value))
        inner_visible = {**visible_fns, **{k: tuple(v) for k, v in local_map.items()}}
        if _TREE_LEXICAL_TRIGGERS is not None and _TREE_LEXICAL_TRIGGERS.nodes_reflect_frame(
            id(fn_obj), own_exec
        ):
            for fn_group in inner_visible.values():
                for target_fn in fn_group:
                    if not _check_reachable_fn(target_fn, inner_visible, recv_name):
                        return False
        for nf in direct_nested:
            if nf.decorator_list and not _check_reachable_fn(nf, inner_visible, recv_name):
                return False
        for cls_n in direct_classes:
            if cls_n.decorator_list or cls_n.bases or cls_n.keywords:
                for cm_fn in cls_methods_map.get(cls_n.name, ()):
                    if not _check_reachable_fn(cm_fn, inner_visible, recv_name):
                        return False
        recv_or_cls = {recv_name, stmt.name} - {None}
        for sub in own_exec:
            if _single_node_is_cm_mutation(sub):
                return False
            if isinstance(sub, ast.Lambda) and id(sub) not in named_lambda_ids:
                if not _check_reachable_fn(sub, inner_visible, recv_name):
                    return False
            if (
                isinstance(sub, ast.Attribute)
                and isinstance(sub.ctx, ast.Load)
                and isinstance(sub.value, ast.Name)
                and sub.value.id in recv_or_cls
                and sub.attr in own_methods
            ):
                if sub.attr not in reachable_names:
                    reachable_names.add(sub.attr)
                    queue.append(sub.attr)
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if sub.id in inner_visible:
                    for target_fn in inner_visible[sub.id]:
                        if not _check_reachable_fn(target_fn, inner_visible, recv_name):
                            return False
                if sub.id in cls_methods_map:
                    for cm_fn in cls_methods_map[sub.id]:
                        if not _check_reachable_fn(cm_fn, inner_visible, recv_name):
                            return False
            if isinstance(sub, ast.Call):
                if isinstance(sub.func, ast.Name) and sub.func.id in {"locals", "vars"} and not sub.args:
                    for fn_group in inner_visible.values():
                        for target_fn in fn_group:
                            if not _check_reachable_fn(target_fn, inner_visible, recv_name):
                                return False
                elif (
                    isinstance(sub.func, ast.Name)
                    and sub.func.id == "getattr"
                    and len(sub.args) >= 2
                    and isinstance(sub.args[0], ast.Name)
                    and sub.args[0].id in recv_or_cls
                ):
                    if isinstance(sub.args[1], ast.Constant) and isinstance(sub.args[1].value, str):
                        if sub.args[1].value in own_methods and sub.args[1].value not in reachable_names:
                            reachable_names.add(sub.args[1].value)
                            queue.append(sub.args[1].value)
                    else:
                        for om in own_methods:
                            if om not in reachable_names:
                                reachable_names.add(om)
                                queue.append(om)
                elif (
                    isinstance(sub.func, ast.Name)
                    and sub.func.id in _TREE_CM_DUNDER_MUTATOR_NAMES
                    and any(
                        isinstance(n, ast.Name) and n.id in recv_or_cls
                        for a in list(sub.args) + [kw.value for kw in sub.keywords]
                        for n in ast.walk(a)
                    )
                ):
                    return False
        return True

    while queue:
        cur_m = queue.pop()
        for fn_node in own_methods.get(cur_m, ()):
            fn_args = list(fn_node.args.posonlyargs) + list(fn_node.args.args)
            recv_name = fn_args[0].arg if fn_args else None
            if not _check_reachable_fn(fn_node, {}, recv_name):
                return False
    return not _node_has_truthy_return_or_yield(exit_fns[0])


def _fn_is_nonsuppressing_generator_body(fn: ast.FunctionDef) -> bool:
    has_direct_yield = False

    def _walk_own_scope(node: ast.AST) -> bool:
        nonlocal has_direct_yield
        for child in ast.iter_child_nodes(node):
            if isinstance(
                child,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.GeneratorExp),
            ):
                continue
            if isinstance(child, ast.Yield):
                has_direct_yield = True
            elif isinstance(
                child,
                (ast.YieldFrom, ast.Try, ast.With, ast.AsyncWith),
            ) or (hasattr(ast, "TryStar") and isinstance(child, ast.TryStar)):
                return False
            if not _walk_own_scope(child):
                return False
        return True

    for stmt_item in fn.body:
        if isinstance(stmt_item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(
            stmt_item,
            (ast.Try, ast.With, ast.AsyncWith),
        ) or (hasattr(ast, "TryStar") and isinstance(stmt_item, ast.TryStar)):
            return False
        if not _walk_own_scope(stmt_item):
            return False
    return has_direct_yield


def _is_valid_nonsuppressing_cm_allocs(
    cm_allocs: frozenset[int],
    state: State,
    def_node_ids: frozenset[int],
) -> bool:
    if _NONSUPPRESSING_CM_OBJ_ID not in cm_allocs:
        return False
    for aid in cm_allocs:
        if aid == _NONSUPPRESSING_CM_OBJ_ID:
            continue
        if aid < -100 and (-aid) in _TREE_CLS_IDS:
            cid = -aid
            if (
                cid not in state.nonsuppressing_cls_ids
                or cid in state.wiped_member_allocs
                or cid in state.mutated_cm_allocs
                or (cid, "__exit__") in state.tainted_member_allocs
                or (cid, "__enter__") in state.tainted_member_allocs
            ):
                return False
        elif aid > 0 and aid in (def_node_ids | _ALL_STDLIB_CM_IDS):
            if aid in state.wiped_member_allocs or aid in state.mutated_cm_allocs:
                return False
        else:
            return False
    return True


def _infallible_const_expr(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, (ast.Tuple, ast.List)):
        return all(_infallible_const_expr(e) for e in expr.elts)
    if isinstance(expr, ast.Set):
        return all(
            isinstance(e, ast.Constant) and isinstance(e.value, (int, float, str, bytes, bool, type(None)))
            for e in expr.elts
        )
    if isinstance(expr, ast.Dict):
        return all(
            k is not None
            and isinstance(k, ast.Constant)
            and isinstance(k.value, (int, float, str, bytes, bool, type(None)))
            and _infallible_const_expr(v)
            for k, v in zip(expr.keys, expr.values)
        )
    return False


def _stmt_is_infallible(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        return True
    if (
        _CUR_SCOPE_KIND != "class"
        and isinstance(stmt, ast.Assign)
        and all(isinstance(t, ast.Name) for t in stmt.targets)
        and _infallible_const_expr(stmt.value)
    ):
        return True
    return False


def _exec_stmt(stmt: ast.stmt, state: State, ctx: _ScopeCtx) -> ExecResult:
    global _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID, _TREE_FN_WIPED_MODULE
    obs: list[State] = [state]
    cur = state
    receiver = ctx.receiver
    d_ids = ctx.def_node_ids
    lit_ids = ctx.literal_container_ids

    if isinstance(stmt, ast.Import):
        cur_mod_names = _current_module_names()
        for alias in stmt.names:
            bound = alias.asname or alias.name.split(".")[0]
            self_mod_allocs = (
                frozenset({_GLOBALS_DICT_ALLOC_ID})
                if (
                    alias.name in cur_mod_names
                    or (alias.asname is None and alias.name.split(".")[0] in cur_mod_names)
                )
                else frozenset()
            )
            ctxlib_allocs = (
                frozenset({_CONTEXTLIB_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["contextlib"]})
                if (alias.name == "contextlib")
                else (
                    frozenset({_TEMPFILE_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["tempfile"]})
                    if (alias.name == "tempfile")
                    else (
                        frozenset({_ABC_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["abc"]})
                        if (alias.name == "abc")
                        else (
                            frozenset({_IO_MOD_ID, _STDLIB_MOD_CANONICAL_IDS["io"]})
                            if (alias.name in {"io", "_io"})
                            else frozenset()
                        )
                    )
                )
            )
            ext_mod_allocs = (
                frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
                if (not self_mod_allocs and not ctxlib_allocs)
                else frozenset()
            )
            cur = _bind_var(cur, bound, tainted=True, allocs=self_mod_allocs | ctxlib_allocs | ext_mod_allocs)
            obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.ImportFrom):
        resolved_rel = _resolve_import_from_path(_TREE_FILE_PATH, stmt.module, stmt.level)
        cur_mod_names = _current_module_names()
        for alias in stmt.names:
            if alias.name == "*":
                cur = _wipe_module_scope(cur)
            else:
                bound = alias.asname or alias.name
                is_trusted_dec = (
                    stmt.level == 0
                    and stmt.module is not None
                    and (stmt.module, alias.name) in _TRUSTED_STDLIB_DECORATORS
                )
                builtin_sent = (
                    _builtin_name_sentinel(alias.name)
                    if (stmt.level == 0 and stmt.module == "builtins")
                    else frozenset()
                )
                submod_rel = _resolve_import_from_path(
                    _TREE_FILE_PATH,
                    f"{stmt.module}.{alias.name}" if stmt.module else alias.name,
                    stmt.level,
                )
                is_self_submod = (
                    _TREE_FILE_PATH is not None
                    and submod_rel is not None
                    and (root / submod_rel).resolve() == _TREE_FILE_PATH.resolve()
                ) or (
                    f"{stmt.module}.{alias.name}" in cur_mod_names if stmt.module else (alias.name in cur_mod_names)
                )
                self_sent = frozenset({_GLOBALS_DICT_ALLOC_ID}) if is_self_submod else frozenset()
                cm_sent = (
                    frozenset(
                        {
                            _NONSUPPRESSING_CM_FN_ID,
                            _STDLIB_CM_CANONICAL_IDS[(stmt.module, alias.name)],
                        }
                    )
                    if (
                        stmt.level == 0
                        and stmt.module is not None
                        and (stmt.module, alias.name) in _STDLIB_CM_CANONICAL_IDS
                    )
                    else (
                        frozenset({_CONTEXTMANAGER_DEC_ID, _STDLIB_CONTEXTMANAGER_CANONICAL_ID})
                        if (stmt.level == 0 and stmt.module == "contextlib" and alias.name == "contextmanager")
                        else (
                            (
                                _stdlib_mod_attr_cm_ids(stmt.module, alias.name)
                                - frozenset(
                                    {_STDLIB_MOD_CANONICAL_IDS["contextlib"], _STDLIB_MOD_CANONICAL_IDS["tempfile"]}
                                )
                            )
                            if (stmt.level == 0 and stmt.module in _STDLIB_MOD_CANONICAL_IDS)
                            else frozenset()
                        )
                    )
                )
                ext_sym_allocs = (
                    frozenset({_UNKNOWN_IMPORT_ALLOC_ID})
                    if (not builtin_sent and not self_sent and not cm_sent)
                    else frozenset()
                )
                cur = _bind_var(
                    cur,
                    bound,
                    tainted=True,
                    allocs=builtin_sent | self_sent | cm_sent | ext_sym_allocs,
                    raw_import=True,
                    import_origin=((resolved_rel, alias.name) if resolved_rel is not None else None),
                    trusted_decorator=is_trusted_dec,
                )
            obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        a_memo: dict[int, bool] = {}
        s_memo: dict[int, bool] = {}
        for dec in stmt.decorator_list:
            cur, d_obs = _eval_expr(dec, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
            obs.extend(d_obs)
        default_exprs = list(stmt.args.defaults) + [x for x in stmt.args.kw_defaults if x is not None]
        for d in default_exprs:
            cur, def_obs = _eval_expr(d, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
            obs.extend(def_obs)
        default_allocs = frozenset().union(*(_expr_allocs(d, cur, receiver) for d in default_exprs))
        if id(stmt) not in _TREE_DEAD_NESTED_FN_IDS and any(isinstance(sub, ast.Global) for sub in ast.walk(stmt)):
            g_vars, _, _, _, _, _, _, _, g_mod_wiped = _scan_function_global_taints(
                stmt,
                cur,
                late_module_imports=ctx.late_module_imports,
                late_module_containers=ctx.late_module_containers,
                pinned_allocs=ctx.pinned_allocs,
                def_node_ids=d_ids,
                literal_container_ids=lit_ids,
                late_module_wildcard=ctx.late_module_wildcard,
            )
            ctx.global_taints.update(g_vars)
            if g_mod_wiped:
                _TREE_FN_WIPED_MODULE = True
        touches = _body_touches_taint(stmt, cur, ctx)
        if touches and any(isinstance(sub, ast.Nonlocal) for sub in ast.walk(stmt)):
            for nl in {n for sub in ast.walk(stmt) if isinstance(sub, ast.Nonlocal) for n in sub.names}:
                cur = _bind_var(cur, nl, tainted=True, carrier=True)
        is_prop_dec = any(
            (isinstance(d, ast.Name) and d.id in {"property", "cached_property"})
            or (isinstance(d, ast.Attribute) and d.attr in {"property", "cached_property"})
            for d in stmt.decorator_list
        )
        dec_tainted = any(_is_tainted_decorator(dec, cur, receiver, a_memo, s_memo) for dec in stmt.decorator_list)
        fn_tainted = dec_tainted or _is_hollow_delegation_stub(stmt, cur, ctx) or (is_prop_dec and touches)
        method_attrs, m_tm, m_wm, m_mt, m_ti, m_mcm = (
            _scan_method_self_attrs(stmt, cur, ctx)
            if (ctx.in_class and receiver is None and id(stmt) not in _TREE_DEAD_NESTED_FN_IDS)
            else (set(), frozenset(), frozenset(), frozenset(), frozenset(), frozenset())
        )
        if fn_tainted:
            method_attrs = set()
        is_ctxmgr_dec = (
            len(stmt.decorator_list) == 1
            and _is_valid_contextmanager_dec_expr(stmt.decorator_list[0], cur, receiver)
        )
        is_clean_gen_body = (
            isinstance(stmt, ast.FunctionDef)
            and not fn_tainted
            and not default_allocs
            and _fn_is_nonsuppressing_generator_body(stmt)
        )
        is_nonsuppressing_gen_cm = is_clean_gen_body and is_ctxmgr_dec
        is_raw_nonsuppressing_gen = is_clean_gen_body and not stmt.decorator_list
        cm_fn_sent = (
            frozenset({_NONSUPPRESSING_CM_FN_ID, _STDLIB_GEN_CM_CLS_CANONICAL_ID})
            if is_nonsuppressing_gen_cm
            else frozenset()
        )
        fn_carrier = fn_tainted or touches
        cur = _bind_var(
            cur,
            stmt.name,
            tainted=fn_tainted,
            carrier=fn_carrier,
            allocs=frozenset({id(stmt)}) | default_allocs | cm_fn_sent,
        )
        if is_nonsuppressing_gen_cm:
            cur = replace(cur, nonsuppressing_cm_fn_ids=cur.nonsuppressing_cm_fn_ids | frozenset({id(stmt)}))
        elif is_raw_nonsuppressing_gen:
            cur = replace(
                cur,
                nonsuppressing_raw_gen_fn_ids=cur.nonsuppressing_raw_gen_fn_ids | frozenset({id(stmt)}),
            )
        cur = _reapply_pins(cur, ctx)
        eff_m_mcm = (
            (m_mcm - frozenset({ctx.enclosing_cls_id}))
            if (ctx.enclosing_cls_id is not None and stmt.name not in _CM_PROTOCOL_MEMBER_NAMES)
            else m_mcm
        )
        if method_attrs or m_tm or m_wm or m_mt or m_ti or eff_m_mcm:
            cur = _prune_class_members(
                replace(
                    cur,
                    mutated_tainted_allocs=cur.mutated_tainted_allocs | m_mt,
                    tainted_member_allocs=cur.tainted_member_allocs | m_tm,
                    wiped_member_allocs=cur.wiped_member_allocs | m_wm,
                    mutated_cm_allocs=cur.mutated_cm_allocs | eff_m_mcm,
                    tainted_init_cls_ids=cur.tainted_init_cls_ids | m_ti,
                    class_members=cur.class_members | frozenset((stmt.name, attr) for attr in method_attrs),
                )
            )
        obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.ClassDef):
        a_memo = {}
        s_memo = {}
        for dec in stmt.decorator_list:
            cur, d_obs = _eval_expr(dec, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
            obs.extend(d_obs)
        for base in stmt.bases:
            cur, b_obs = _eval_expr(base, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
            obs.extend(b_obs)
        for kw in stmt.keywords:
            cur, k_obs = _eval_expr(kw.value, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
            obs.extend(k_obs)
        class_entry = State(
            imported=cur.imported,
            raw_imports=cur.raw_imports,
            import_origins=cur.import_origins,
            trusted_decorators=cur.trusted_decorators,
            tainted_containers=cur.tainted_containers,
            defined=cur.defined,
            var_allocs=cur.var_allocs,
            linked_allocs=cur.linked_allocs,
            tainted_allocs=cur.tainted_allocs,
            tainted_member_allocs=cur.tainted_member_allocs,
            wiped_member_allocs=cur.wiped_member_allocs,
            mutated_cm_allocs=cur.mutated_cm_allocs,
            nonsuppressing_cls_ids=cur.nonsuppressing_cls_ids,
            nonsuppressing_cls_allocs=cur.nonsuppressing_cls_allocs,
            cls_member_def_allocs=cur.cls_member_def_allocs,
            nonsuppressing_cm_fn_ids=cur.nonsuppressing_cm_fn_ids,
            nonsuppressing_raw_gen_fn_ids=cur.nonsuppressing_raw_gen_fn_ids,
            tainted_init_cls_ids=cur.tainted_init_cls_ids,
            wildcard_imported=cur.wildcard_imported,
        )
        class_ctx = replace(
            ctx,
            in_class=True,
            receiver=None,
            enclosing_cls_id=id(stmt),
            pinned_containers=frozenset(),
        )
        prev_cls_scope = (_CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID)
        _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = "class", id(stmt)
        try:
            class_res = _exec_stmts(stmt.body, class_entry, class_ctx)
        finally:
            _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID = prev_cls_scope
        cls_mod_wiped = any(s.module_wiped for s in class_res.observed)
        cls_mod_invalid = (
            frozenset().union(*(s.module_invalid_vars for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        if cls_mod_wiped:
            cur = _wipe_module_scope(cur)
        for mv in cls_mod_invalid:
            cur = _taint_module_var(cur, mv)
        cls_globals: set[str] = set()
        _collect_direct_class_globals(stmt.body, cls_globals)
        for g in cls_globals:
            if class_res.normal is not None:
                if (
                    g in class_res.normal.imported
                    or g in class_res.normal.tainted_containers
                    or class_res.normal.wildcard_imported
                ):
                    ctx.global_taints.add(g)
                    if not ctx.in_class and not ctx.in_function:
                        cur = _bind_var(
                            cur,
                            g,
                            tainted=True,
                            carrier=True,
                            allocs=_var_alloc_ids(class_res.normal, g),
                        )
                elif g in class_res.normal.deleted_vars:
                    ctx.global_taints.add(g)
                    if not ctx.in_class and not ctx.in_function:
                        cur = _delete_var(cur, g)
                elif g in class_res.normal.defined and not ctx.in_class and not ctx.in_function:
                    cur = _bind_var(
                        cur,
                        g,
                        tainted=False,
                        carrier=False,
                        allocs=_var_alloc_ids(class_res.normal, g),
                    )
            else:
                if any(
                    g in s.imported
                    or g in s.tainted_containers
                    or g in s.deleted_vars
                    or s.wildcard_imported
                    for s in class_res.observed
                ):
                    ctx.global_taints.add(g)
                    if not ctx.in_class and not ctx.in_function:
                        cur = _bind_var(cur, g, tainted=True, carrier=True)
        dec_tainted = any(_is_tainted_decorator(dec, cur, receiver, a_memo, s_memo) for dec in stmt.decorator_list)
        base_tainted = any(
            not (
                isinstance(b, ast.Name)
                and b.id not in cur.imported
                and b.id not in cur.tainted_containers
                and not _is_tainted_carrier_expr(b, cur, receiver, a_memo, s_memo)
                and ((b.id in cur.defined) or (not cur.wildcard_imported and b.id in _SAFE_BUILTIN_BASES))
            )
            for b in stmt.bases
        )
        kw_tainted = any(
            kw.arg is None
            or kw.arg == "metaclass"
            or _is_imported_alias_expr(kw.value, cur, receiver, a_memo, s_memo)
            or _is_tainted_carrier_expr(kw.value, cur, receiver, a_memo, s_memo)
            for kw in stmt.keywords
        )
        cls_tainted = dec_tainted or base_tainted or kw_tainted
        cls_carrier = cls_tainted or _body_touches_taint(stmt, cur, ctx)
        body_bound: set[str] = set()
        _collect_direct_class_bound_names(stmt.body, body_bound)
        body_bound -= cls_globals
        cls_body_allocs = (
            frozenset(
                aid
                for (v, aid) in class_res.normal.var_allocs
                if aid != _UNKNOWN_IMPORT_ALLOC_ID
                and v not in cls_globals
                and (v in body_bound or (v, aid) not in class_entry.var_allocs)
            )
            if class_res.normal is not None
            else frozenset()
        )
        base_allocs = frozenset().union(*(_expr_allocs(b, cur, receiver) for b in stmt.bases))
        cls_bound_aids = frozenset({id(stmt)}) | cls_body_allocs | base_allocs
        cur = _bind_var(
            cur,
            stmt.name,
            tainted=cls_tainted,
            carrier=cls_carrier,
            allocs=cls_bound_aids,
        )
        cur = _reapply_pins(cur, ctx)
        had_cls_wildcard = cls_mod_wiped or any(
            s.wildcard_imported and not class_entry.wildcard_imported for s in class_res.observed
        )
        obs_links = (
            frozenset().union(*(s.linked_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_t_allocs = (
            frozenset().union(*(s.tainted_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_mt = (
            frozenset().union(*(s.mutated_tainted_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_tm = (
            frozenset().union(*(s.tainted_member_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_wm = (
            frozenset().union(*(s.wiped_member_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_ti = (
            frozenset().union(*(s.tainted_init_cls_ids for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_mcm = (
            frozenset().union(*(s.mutated_cm_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_ns_cls = (
            frozenset().union(*(s.nonsuppressing_cls_ids for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_ns_cls_alloc = (
            frozenset().union(*(s.nonsuppressing_cls_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_cls_mdef_alloc = (
            frozenset().union(*(s.cls_member_def_allocs for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_ns_cm_fn = (
            frozenset().union(*(s.nonsuppressing_cm_fn_ids for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        obs_ns_raw_gen = (
            frozenset().union(*(s.nonsuppressing_raw_gen_fn_ids for s in class_res.observed))
            if class_res.observed
            else frozenset()
        )
        own_cls_mdefs = (
            frozenset(
                (id(stmt), v, aid)
                for (v, aid) in class_res.normal.var_allocs
                if v in body_bound and aid in d_ids
            )
            if class_res.normal is not None
            else frozenset()
        )
        merged_links = cur.linked_allocs | obs_links
        merged_t_allocs = _propagate_tainted_allocs(cur.tainted_allocs | obs_t_allocs, merged_links)
        merged_mt = cur.mutated_tainted_allocs | obs_mt
        merged_wm = cur.wiped_member_allocs | obs_wm
        merged_ti = cur.tainted_init_cls_ids | obs_ti
        merged_mcm = cur.mutated_cm_allocs | obs_mcm
        merged_ns_cls = cur.nonsuppressing_cls_ids | obs_ns_cls
        merged_ns_cls_alloc = cur.nonsuppressing_cls_allocs | obs_ns_cls_alloc
        merged_cls_mdef_alloc = cur.cls_member_def_allocs | obs_cls_mdef_alloc | own_cls_mdefs
        merged_ns_cm_fn = cur.nonsuppressing_cm_fn_ids | obs_ns_cm_fn
        merged_ns_raw_gen = cur.nonsuppressing_raw_gen_fn_ids | obs_ns_raw_gen
        if class_res.normal is not None and not cls_tainted and not had_cls_wildcard:
            sub_members = {
                m
                for (c, m) in class_res.normal.class_members
                if c in body_bound
                and c in class_res.normal.defined
                and m not in class_res.normal.imported
            }
            cls_own_defined = (class_res.normal.defined & body_bound) - class_res.normal.imported
            cls_own_defined = {
                m
                for m in cls_own_defined
                if not (
                    (_var_alloc_ids(class_res.normal, m) - d_ids)
                    & class_res.normal.mutated_tainted_allocs
                )
            }
            own_members = (cls_own_defined | sub_members) - class_res.normal.imported
            bad_cls_members = body_bound - own_members
            merged_tm = (
                cur.tainted_member_allocs
                | obs_tm
                | frozenset((id(stmt), m) for m in bad_cls_members)
            )
            if (
                "__enter__" in cls_own_defined
                and "__exit__" in cls_own_defined
                and (
                    not stmt.bases
                    or (
                        "object" not in cur.defined
                        and "object" not in cur.imported
                        and not cur.wildcard_imported
                    )
                )
                and _class_is_nonsuppressing_cm(stmt)
            ):
                merged_ns_cls = merged_ns_cls | frozenset({id(stmt)})
                merged_ns_cls_alloc = merged_ns_cls_alloc | frozenset(
                    (id(stmt), aid) for aid in cls_bound_aids
                )
            cur = _prune_class_members(
                replace(
                    cur,
                    linked_allocs=merged_links,
                    tainted_allocs=merged_t_allocs,
                    mutated_tainted_allocs=merged_mt,
                    tainted_member_allocs=merged_tm,
                    wiped_member_allocs=merged_wm,
                    mutated_cm_allocs=merged_mcm,
                    nonsuppressing_cls_ids=merged_ns_cls,
                    nonsuppressing_cls_allocs=merged_ns_cls_alloc,
                    cls_member_def_allocs=merged_cls_mdef_alloc,
                    nonsuppressing_cm_fn_ids=merged_ns_cm_fn,
                    nonsuppressing_raw_gen_fn_ids=merged_ns_raw_gen,
                    tainted_init_cls_ids=merged_ti,
                    class_members=cur.class_members | frozenset((stmt.name, m) for m in own_members),
                )
            )
        else:
            cur = _prune_class_members(
                replace(
                    cur,
                    linked_allocs=merged_links,
                    tainted_allocs=merged_t_allocs,
                    mutated_tainted_allocs=merged_mt,
                    tainted_member_allocs=cur.tainted_member_allocs | obs_tm,
                    wiped_member_allocs=merged_wm,
                    mutated_cm_allocs=merged_mcm,
                    nonsuppressing_cls_ids=merged_ns_cls,
                    nonsuppressing_cls_allocs=merged_ns_cls_alloc,
                    cls_member_def_allocs=merged_cls_mdef_alloc,
                    nonsuppressing_cm_fn_ids=merged_ns_cm_fn,
                    nonsuppressing_raw_gen_fn_ids=merged_ns_raw_gen,
                    tainted_init_cls_ids=merged_ti,
                )
            )
            cur = _wipe_member_allocs(cur, frozenset({id(stmt)}))
        obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
        a_memo = {}
        s_memo = {}
        cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
        obs.extend(v_obs)
        if isinstance(stmt.name, ast.Name):
            tainted = _is_imported_alias_expr(stmt.value, cur, receiver, a_memo, s_memo)
            carrier = _is_tainted_carrier_expr(stmt.value, cur, receiver, a_memo, s_memo)
            cur = _bind_var(
                cur,
                stmt.name.id,
                tainted=(tainted or carrier),
                carrier=(tainted or carrier),
                allocs=_expr_allocs(stmt.value, cur, receiver),
            )
            cur = _reapply_pins(cur, ctx)
            obs.append(cur)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Assign):
        a_memo = {}
        s_memo = {}
        cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
        obs.extend(v_obs)
        rhs_state = cur
        for t in stmt.targets:
            cur, t_obs = _bind_target_expr(
                t, stmt.value, rhs_state, cur, receiver, a_memo, s_memo, d_ids, lit_ids
            )
            cur = _reapply_pins(cur, ctx)
            obs.extend(t_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.AnnAssign):
        a_memo = {}
        s_memo = {}
        cur, ann_obs = _eval_expr(stmt.annotation, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
        obs.extend(ann_obs)
        if stmt.value is not None:
            cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
            obs.extend(v_obs)
            rhs_state = cur
            cur, t_obs = _bind_target_expr(
                stmt.target, stmt.value, rhs_state, cur, receiver, a_memo, s_memo, d_ids, lit_ids
            )
            cur = _reapply_pins(cur, ctx)
            obs.extend(t_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.AugAssign):
        aug_root_var, _ = _root_base_target(stmt.target, receiver)
        cur = _strip_raw_import_var(cur, aug_root_var)
        if isinstance(stmt.target, ast.Attribute):
            cur = _record_cm_dunder_mutation(cur, stmt.target.value, stmt.target.attr, receiver, d_ids)
        elif isinstance(stmt.target, ast.Subscript):
            cur = _record_cm_dunder_mutation(
                cur, stmt.target.value, stmt.target.slice, receiver, d_ids, is_dict_target=True
            )
        a_memo = {}
        s_memo = {}
        cur, v_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
        obs.extend(v_obs)
        target_allocs = _expr_allocs(stmt.target, cur, receiver)
        val_allocs = _expr_allocs(stmt.value, cur, receiver)
        if val_allocs:
            cur = _link_allocs(cur, target_allocs, val_allocs)
            obs.append(cur)
        val_tainted = _is_imported_alias_expr(stmt.value, cur, receiver, a_memo, s_memo)
        val_carrier = _is_tainted_carrier_expr(stmt.value, cur, receiver, a_memo, s_memo)
        if val_tainted or val_carrier:
            cur = _taint_allocs(cur, target_allocs)
            cur, t_obs = _bind_arbitrary_target(
                stmt.target,
                tainted=True,
                carrier=True,
                allocs=target_allocs | val_allocs,
                state=cur,
                receiver=receiver,
                def_node_ids=d_ids,
                literal_container_ids=lit_ids,
            )
            cur = _reapply_pins(cur, ctx)
            obs.extend(t_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Delete):
        for t in stmt.targets:
            cur, d_obs = _delete_target(t, cur, receiver, d_ids, lit_ids)
            cur = _reapply_pins(cur, ctx)
            obs.extend(d_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Expr):
        a_memo = {}
        s_memo = {}
        cur, e_obs = _eval_expr(stmt.value, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
        obs.extend(e_obs)
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.Return):
        if stmt.value is not None:
            cur, r_obs = _eval_expr(stmt.value, cur, receiver, {}, {}, d_ids, lit_ids)
            obs.extend(r_obs)
        return ExecResult(normal=None, returns=(cur,), observed=tuple(obs))

    if isinstance(stmt, ast.Break):
        return ExecResult(normal=None, breaks=(cur,), observed=tuple(obs))

    if isinstance(stmt, ast.Continue):
        return ExecResult(normal=None, continues=(cur,), observed=tuple(obs))

    if isinstance(stmt, ast.Raise):
        if stmt.exc is not None:
            cur, e_obs = _eval_expr(stmt.exc, cur, receiver, {}, {}, d_ids, lit_ids)
            obs.extend(e_obs)
        if stmt.cause is not None:
            cur, c_obs = _eval_expr(stmt.cause, cur, receiver, {}, {}, d_ids, lit_ids)
            obs.extend(c_obs)
        return ExecResult(normal=None, observed=tuple(obs))

    if isinstance(stmt, ast.Assert):
        cur, t_obs = _eval_expr(stmt.test, cur, receiver, {}, {}, d_ids, lit_ids)
        obs.extend(t_obs)
        if stmt.msg is not None:
            s_msg, m_obs = _eval_expr(stmt.msg, cur, receiver, {}, {}, d_ids, lit_ids)
            obs.extend(m_obs)
            cur = _join([cur, s_msg])
        if isinstance(stmt.test, ast.Constant) and not bool(stmt.test.value):
            return ExecResult(normal=None, observed=tuple(obs))
        return ExecResult(normal=cur, observed=tuple(obs))

    if isinstance(stmt, ast.If):
        cur, t_obs = _eval_expr(stmt.test, cur, receiver, {}, {}, d_ids, lit_ids)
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
        a_memo = {}
        s_memo = {}
        cur, i_obs = _eval_expr(stmt.iter, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
        obs.extend(i_obs)
        iter_tainted = (
            _expr_touches_imported(stmt.iter, cur, receiver)
            or _is_imported_alias_expr(stmt.iter, cur, receiver, a_memo, s_memo)
            or _is_tainted_carrier_expr(stmt.iter, cur, receiver, a_memo, s_memo)
        )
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
                def_node_ids=d_ids,
                literal_container_ids=lit_ids,
            )
            body_entry = _reapply_pins(body_entry, ctx)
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
            test_state, t_obs = _eval_expr(stmt.test, head, receiver, {}, {}, d_ids, lit_ids)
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
        if len(stmt.items) > 1:
            inner_with = (
                ast.With(items=stmt.items[1:], body=stmt.body)
                if isinstance(stmt, ast.With)
                else ast.AsyncWith(items=stmt.items[1:], body=stmt.body)
            )
            outer_with = (
                ast.With(items=[stmt.items[0]], body=[inner_with])
                if isinstance(stmt, ast.With)
                else ast.AsyncWith(items=[stmt.items[0]], body=[inner_with])
            )
            return _exec_stmt(outer_with, state, ctx)
        pre_bind_states: list[State] = []
        item_cm_allocs: list[frozenset[int]] = []
        all_nonsuppressing = isinstance(stmt, ast.With)
        opt_vars_can_raise = False
        for item in stmt.items:
            cur, c_obs = _eval_expr(item.context_expr, cur, receiver, {}, {}, d_ids, lit_ids)
            obs.extend(c_obs)
            cm_allocs = _expr_allocs(item.context_expr, cur, receiver)
            item_cm_allocs.append(cm_allocs)
            if not _is_valid_nonsuppressing_cm_allocs(cm_allocs, cur, d_ids):
                all_nonsuppressing = False
            pre_bind_states.append(cur)
            if item.optional_vars is not None:
                if not isinstance(item.optional_vars, ast.Name):
                    opt_vars_can_raise = True
                cur, b_obs = _bind_arbitrary_target(
                    item.optional_vars,
                    tainted=True,
                    carrier=True,
                    allocs=cm_allocs - frozenset({_NONSUPPRESSING_CM_OBJ_ID}),
                    state=cur,
                    receiver=receiver,
                    def_node_ids=d_ids,
                    literal_container_ids=lit_ids,
                )
                cur = _reapply_pins(cur, ctx)
                obs.extend(b_obs)
        if all_nonsuppressing:
            body_res = _exec_stmts(stmt.body, cur, ctx)
            post_states = body_res.observed + ((body_res.normal,) if body_res.normal is not None else ())
            if all(
                _is_valid_nonsuppressing_cm_allocs(cma, s, d_ids)
                for cma in item_cm_allocs
                for s in post_states
            ):
                return ExecResult(
                    normal=body_res.normal,
                    breaks=body_res.breaks,
                    continues=body_res.continues,
                    returns=body_res.returns,
                    observed=tuple(obs) + body_res.observed,
                )
        # Context managers that may suppress exceptions (e.g. contextlib.suppress) can
        # exit early at the first potentially-raising operation while keeping infallible prefix binds.
        run_cur: State | None = cur
        prefix_breaks: list[State] = []
        prefix_continues: list[State] = []
        prefix_returns: list[State] = []
        prefix_obs: list[State] = [cur]
        split_idx = 0
        if not opt_vars_can_raise:
            while split_idx < len(stmt.body) and run_cur is not None and _stmt_is_infallible(stmt.body[split_idx]):
                s_res = _exec_stmt(stmt.body[split_idx], run_cur, ctx)
                prefix_breaks.extend(s_res.breaks)
                prefix_continues.extend(s_res.continues)
                prefix_returns.extend(s_res.returns)
                prefix_obs.extend(s_res.observed)
                run_cur = s_res.normal
                if run_cur is not None:
                    prefix_obs.append(run_cur)
                split_idx += 1
        if split_idx >= len(stmt.body) and not opt_vars_can_raise:
            return ExecResult(
                normal=run_cur,
                breaks=tuple(prefix_breaks),
                continues=tuple(prefix_continues),
                returns=tuple(prefix_returns),
                observed=tuple(obs) + tuple(prefix_obs),
            )
        rest_res = (
            _exec_stmts(stmt.body[split_idx:], run_cur, ctx)
            if run_cur is not None
            else ExecResult(normal=None)
        )
        suppressed_candidates: list[State] = []
        if opt_vars_can_raise:
            suppressed_candidates.extend(pre_bind_states)
        if run_cur is not None:
            suppressed_candidates.append(run_cur)
        if rest_res.normal is not None:
            suppressed_candidates.append(rest_res.normal)
        suppressed_candidates.extend(rest_res.observed)
        merged_with = _join(suppressed_candidates)
        return ExecResult(
            normal=merged_with,
            breaks=tuple(prefix_breaks) + rest_res.breaks,
            continues=tuple(prefix_continues) + rest_res.continues,
            returns=tuple(prefix_returns) + rest_res.returns,
            observed=tuple(obs) + tuple(prefix_obs) + rest_res.observed,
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
                        after_type, ht_obs = _eval_expr(
                            h.type, after_type, receiver, {}, {}, d_ids, lit_ids
                        )
                        pre_observed.extend(ht_obs)
                    h_entry = (
                        _reapply_pins(_bind_var(after_type, h.name, tainted=True, carrier=True), ctx)
                        if h.name
                        else after_type
                    )
                    h_res = _exec_stmts(h.body, h_entry, ctx)
                    if h.name:
                        h_norm = _reapply_pins(_delete_var(h_res.normal, h.name), ctx) if h_res.normal is not None else None
                        h_obs = [_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.observed]
                        pre_breaks.extend(_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.breaks)
                        pre_continues.extend(_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.continues)
                        pre_returns.extend(_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.returns)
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
                        handler_type_cur, ht_obs = _eval_expr(
                            h.type, handler_type_cur, receiver, {}, {}, d_ids, lit_ids
                        )
                        pre_observed.extend(ht_obs)
                    h_entry = (
                        _reapply_pins(_bind_var(handler_type_cur, h.name, tainted=True, carrier=True), ctx)
                        if h.name
                        else handler_type_cur
                    )
                    h_res = _exec_stmts(h.body, h_entry, ctx)
                    if h.name:
                        if h_res.normal is not None:
                            pre_normals.append(_reapply_pins(_delete_var(h_res.normal, h.name), ctx))
                        pre_breaks.extend(_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.breaks)
                        pre_continues.extend(_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.continues)
                        pre_returns.extend(_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.returns)
                        pre_observed.extend(_reapply_pins(_delete_var(s, h.name), ctx) for s in h_res.observed)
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
        cur, sub_obs = _eval_expr(stmt.subject, cur, receiver, a_memo, s_memo, d_ids, lit_ids)
        obs.extend(sub_obs)
        subj_tainted = (
            _expr_touches_imported(stmt.subject, cur, receiver)
            or _is_imported_alias_expr(stmt.subject, cur, receiver, a_memo, s_memo)
            or _is_tainted_carrier_expr(stmt.subject, cur, receiver, a_memo, s_memo)
        )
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
            matched = _reapply_pins(
                _bind_match_pattern(
                    case.pattern,
                    stmt.subject,
                    fallback_tainted=subj_tainted,
                    fallback_allocs=subj_allocs,
                    state=fallthrough,
                    receiver=receiver,
                    alias_memo=a_memo,
                    seq_memo=s_memo,
                ),
                ctx,
            )
            case_obs.append(matched)
            is_wildcard = isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None
            if case.guard is not None:
                guarded, g_obs = _eval_expr(case.guard, matched, receiver, {}, {}, d_ids, lit_ids)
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
    global _TREE_FILE_PATH, _TREE_CLS_IDS, _TREE_DEF_IDS, _TREE_TOUCHES_BUILTINS, _TREE_LEXICAL_TRIGGERS, _TREE_DEAD_NESTED_FN_IDS
    global _TREE_PARAM_MUTATOR_IDS, _TREE_CM_DUNDER_MUTATOR_IDS, _TREE_CM_DUNDER_MUTATOR_NAMES, _TREE_PARAM_ATTR_DELETER_IDS, _TREE_INST_CLS_MUTATOR_IDS
    global _CUR_SCOPE_KIND, _CUR_ENCLOSING_CLS_ID, _TREE_FN_WIPED_MODULE, _TREE_READONLY_VARS
    resolved_file = file_path.resolve()
    prev_globals = (
        _TREE_FILE_PATH,
        _TREE_CLS_IDS,
        _TREE_DEF_IDS,
        _TREE_TOUCHES_BUILTINS,
        _TREE_LEXICAL_TRIGGERS,
        _TREE_DEAD_NESTED_FN_IDS,
        _TREE_PARAM_MUTATOR_IDS,
        _TREE_CM_DUNDER_MUTATOR_IDS,
        _TREE_CM_DUNDER_MUTATOR_NAMES,
        _TREE_PARAM_ATTR_DELETER_IDS,
        _TREE_INST_CLS_MUTATOR_IDS,
        _CUR_SCOPE_KIND,
        _CUR_ENCLOSING_CLS_ID,
        _TREE_FN_WIPED_MODULE,
        _TREE_READONLY_VARS,
    )
    _CUR_SCOPE_KIND = "module"
    _CUR_ENCLOSING_CLS_ID = None
    _TREE_FN_WIPED_MODULE = False
    _TREE_READONLY_VARS = frozenset()
    _ACTIVE_SYMBOL_FILES.add(resolved_file)
    try:
        return _defined_python_symbols_impl(file_path, resolved_file)
    finally:
        _ACTIVE_SYMBOL_FILES.discard(resolved_file)
        (
            _TREE_FILE_PATH,
            _TREE_CLS_IDS,
            _TREE_DEF_IDS,
            _TREE_TOUCHES_BUILTINS,
            _TREE_LEXICAL_TRIGGERS,
            _TREE_DEAD_NESTED_FN_IDS,
            _TREE_PARAM_MUTATOR_IDS,
            _TREE_CM_DUNDER_MUTATOR_IDS,
            _TREE_CM_DUNDER_MUTATOR_NAMES,
            _TREE_PARAM_ATTR_DELETER_IDS,
            _TREE_INST_CLS_MUTATOR_IDS,
            _CUR_SCOPE_KIND,
            _CUR_ENCLOSING_CLS_ID,
            _TREE_FN_WIPED_MODULE,
            _TREE_READONLY_VARS,
        ) = prev_globals


def _defined_python_symbols_impl(file_path: Path, resolved_file: Path) -> set[str]:
    global _TREE_FILE_PATH, _TREE_CLS_IDS, _TREE_DEF_IDS, _TREE_TOUCHES_BUILTINS, _TREE_LEXICAL_TRIGGERS, _TREE_DEAD_NESTED_FN_IDS
    global _TREE_PARAM_MUTATOR_IDS, _TREE_CM_DUNDER_MUTATOR_IDS, _TREE_CM_DUNDER_MUTATOR_NAMES, _TREE_PARAM_ATTR_DELETER_IDS, _TREE_INST_CLS_MUTATOR_IDS
    global _TREE_FN_WIPED_MODULE, _TREE_READONLY_VARS
    _TREE_FILE_PATH = resolved_file
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    _TREE_READONLY_VARS = _compute_readonly_vars(tree)
    def_node_ids = frozenset(
        id(n)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    )
    _TREE_DEF_IDS = def_node_ids
    touches_builtins = False
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id in {"builtins", "__builtins__"}:
            touches_builtins = True
        elif isinstance(n, ast.Import) and any(a.name == "builtins" for a in n.names):
            touches_builtins = True
        elif isinstance(n, ast.ImportFrom) and n.module == "builtins":
            touches_builtins = True
    _TREE_TOUCHES_BUILTINS = touches_builtins
    trig_info = _build_lexical_trigger_info(tree)
    _TREE_LEXICAL_TRIGGERS = trig_info
    cls_node_ids = frozenset(id(n) for n in ast.walk(tree) if isinstance(n, ast.ClassDef))
    _TREE_CLS_IDS = cls_node_ids
    dead_nested_fn_ids = _compute_dead_nested_fn_ids(tree, trig_info)
    _TREE_DEAD_NESTED_FN_IDS = dead_nested_fn_ids
    _TREE_PARAM_MUTATOR_IDS = frozenset(
        id(n)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        and id(n) not in dead_nested_fn_ids
        and _callable_mutates_params(n)
    )
    _TREE_CM_DUNDER_MUTATOR_IDS = frozenset(
        id(n)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        and id(n) not in dead_nested_fn_ids
        and _callable_mutates_cm_dunders(n, dead_nested_fn_ids)
    )
    _TREE_CM_DUNDER_MUTATOR_NAMES = frozenset(
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and id(n) in _TREE_CM_DUNDER_MUTATOR_IDS
    )
    _TREE_PARAM_ATTR_DELETER_IDS = frozenset(
        id(n)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        and _callable_deletes_param_attrs(n)
    )
    _TREE_INST_CLS_MUTATOR_IDS = frozenset(
        id(n)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        and _callable_mutates_instance_cls(n)
    )
    literal_container_ids = frozenset(
        id(n)
        for n in ast.walk(tree)
        if isinstance(n, (ast.List, ast.Set, ast.Dict))
    )
    global_taints: set[str] = set()
    init_ctx = _ScopeCtx(
        in_class=False,
        receiver=None,
        global_taints=global_taints,
        def_node_ids=def_node_ids,
        literal_container_ids=literal_container_ids,
    )
    res = _exec_stmts(tree.body, State(), init_ctx)
    if res.normal is None:
        return set()

    all_mod_imp = frozenset().union(*(s.imported for s in res.observed))
    all_mod_cont = frozenset().union(*(s.tainted_containers for s in res.observed))
    all_mod_v_alloc = frozenset().union(*(s.var_allocs for s in res.observed))
    all_mod_l_alloc = frozenset().union(*(s.linked_allocs for s in res.observed))
    all_mod_t_alloc = frozenset().union(*(s.tainted_allocs for s in res.observed))
    all_mod_mt_alloc = frozenset().union(*(s.mutated_tainted_allocs for s in res.observed))
    all_mod_tm_alloc = frozenset().union(*(s.tainted_member_allocs for s in res.observed))
    all_mod_wm_alloc = frozenset().union(*(s.wiped_member_allocs for s in res.observed))
    all_mod_mcm_alloc = frozenset().union(*(s.mutated_cm_allocs for s in res.observed))
    all_mod_cls_mdef_alloc = frozenset().union(*(s.cls_member_def_allocs for s in res.observed))
    all_mod_ns_cls = frozenset().union(*(s.nonsuppressing_cls_ids for s in res.observed))
    all_mod_ns_cls_alloc = frozenset().union(*(s.nonsuppressing_cls_allocs for s in res.observed))
    all_mod_ns_cm_fn = frozenset().union(*(s.nonsuppressing_cm_fn_ids for s in res.observed))
    all_mod_ns_raw_gen = frozenset().union(*(s.nonsuppressing_raw_gen_fn_ids for s in res.observed))
    all_mod_ti_cls = frozenset().union(*(s.tainted_init_cls_ids for s in res.observed))
    all_mod_wild = any(s.wildcard_imported for s in res.observed)
    top_fn_names = {
        stmt.name
        for stmt in tree.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    top_cls_names = {
        stmt.name
        for stmt in tree.body
        if isinstance(stmt, ast.ClassDef)
    }
    mod_mutable_vars = {v for (v, _) in all_mod_v_alloc} - top_fn_names - top_cls_names
    candidate_fns = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and id(node) not in dead_nested_fn_ids
        and (
            any(isinstance(sub, ast.Global) for sub in ast.walk(node))
            or any(
                isinstance(sub, ast.Name)
                and sub.id in (_MUTATING_REFLECTIVE_CALLS | {"__builtins__"})
                for sub in ast.walk(node)
            )
            or any(
                isinstance(sub, ast.Attribute)
                and sub.attr
                in {
                    "__globals__",
                    "f_globals",
                    "f_locals",
                    "__dict__",
                    "__code__",
                    "__setattr__",
                    "__delattr__",
                    "modules",
                    "import_module",
                    "__import__",
                }
                for sub in ast.walk(node)
            )
            or (
                bool(mod_mutable_vars)
                and any(isinstance(sub, ast.Name) and sub.id in mod_mutable_vars for sub in ast.walk(node))
            )
            or (
                bool(top_cls_names | top_fn_names)
                and any(isinstance(sub, ast.Name) and sub.id in (top_cls_names | top_fn_names) for sub in ast.walk(node))
                and any(
                    (
                        isinstance(sub, (ast.Attribute, ast.Subscript))
                        and isinstance(sub.ctx, (ast.Store, ast.Del))
                        and not (isinstance(sub.value, ast.Name) and sub.value.id == "self")
                    )
                    or (
                        isinstance(sub, ast.Call)
                        and (
                            (
                                isinstance(sub.func, ast.Attribute)
                                and sub.func.attr in _CONTAINER_MUTATOR_METHODS
                            )
                            or any(
                                isinstance(arg_node, (ast.Name, ast.List, ast.Tuple, ast.Set, ast.Dict))
                                and any(
                                    isinstance(arg_sub, ast.Name) and arg_sub.id in (top_cls_names | top_fn_names)
                                    for arg_sub in ast.walk(arg_node)
                                    if not isinstance(arg_sub, ast.Attribute)
                                )
                                for arg_node in list(sub.args) + [kw.value for kw in sub.keywords]
                            )
                        )
                    )
                    for sub in ast.walk(node)
                )
            )
        )
    ]
    global_container_taints: set[str] = set()
    global_alloc_taints: set[int] = set(all_mod_t_alloc)
    global_mut_alloc_taints: set[int] = set(all_mod_mt_alloc)
    global_linked: set[tuple[int, int]] = set(all_mod_l_alloc)
    global_member_taints: set[tuple[int, str]] = set(all_mod_tm_alloc)
    global_wiped_members: set[int] = set(all_mod_wm_alloc)
    global_mut_cm: set[int] = set(all_mod_mcm_alloc)
    while candidate_fns:
        cur_linked = frozenset(global_linked)
        base_state = State(
            imported=all_mod_imp | frozenset(global_taints),
            tainted_containers=all_mod_cont | frozenset(global_taints) | frozenset(global_container_taints),
            defined=res.normal.defined - all_mod_imp - frozenset(global_taints),
            var_allocs=all_mod_v_alloc,
            linked_allocs=cur_linked,
            tainted_allocs=_propagate_tainted_allocs(global_alloc_taints, cur_linked),
            mutated_tainted_allocs=frozenset(global_mut_alloc_taints),
            tainted_member_allocs=frozenset(global_member_taints),
            wiped_member_allocs=frozenset(global_wiped_members),
            mutated_cm_allocs=frozenset(global_mut_cm),
            nonsuppressing_cls_ids=all_mod_ns_cls,
            nonsuppressing_cls_allocs=all_mod_ns_cls_alloc,
            cls_member_def_allocs=all_mod_cls_mdef_alloc,
            nonsuppressing_cm_fn_ids=all_mod_ns_cm_fn,
            nonsuppressing_raw_gen_fn_ids=all_mod_ns_raw_gen,
            wildcard_imported=all_mod_wild,
        )
        added_vars: set[str] = set()
        added_conts: set[str] = set()
        added_allocs: set[int] = set()
        added_mut_allocs: set[int] = set()
        added_links: set[tuple[int, int]] = set()
        added_tm: set[tuple[int, str]] = set()
        added_wm: set[int] = set()
        added_mcm: set[int] = set()
        for fn in candidate_fns:
            gv, gc, ga, gl, gtm, gwm, gma, gmcm, g_mod_wiped = _scan_function_global_taints(
                fn,
                base_state,
                def_node_ids=def_node_ids,
                literal_container_ids=literal_container_ids,
            )
            if g_mod_wiped:
                return set()
            added_vars.update(gv)
            added_conts.update(gc)
            added_allocs.update(ga)
            added_mut_allocs.update(gma)
            added_links.update(gl)
            added_tm.update(gtm)
            added_wm.update(gwm)
            added_mcm.update(gmcm)
        if (
            added_vars.issubset(global_taints)
            and added_conts.issubset(global_container_taints)
            and added_allocs.issubset(global_alloc_taints)
            and added_mut_allocs.issubset(global_mut_alloc_taints)
            and added_links.issubset(global_linked)
            and added_tm.issubset(global_member_taints)
            and added_wm.issubset(global_wiped_members)
            and added_mcm.issubset(global_mut_cm)
        ):
            break
        global_taints.update(added_vars)
        global_container_taints.update(added_conts)
        global_alloc_taints.update(added_allocs)
        global_mut_alloc_taints.update(added_mut_allocs)
        global_linked.update(added_links)
        global_member_taints.update(added_tm)
        global_wiped_members.update(added_wm)
        global_mut_cm.update(added_mcm)

    all_mod_l_alloc = frozenset(global_linked)
    pinned = frozenset(global_container_taints)
    pinned_allocs = _propagate_tainted_allocs(global_alloc_taints, all_mod_l_alloc)
    pinned_mt = frozenset(global_mut_alloc_taints)
    pinned_tm = frozenset(global_member_taints)
    pinned_wm = frozenset(global_wiped_members)
    pinned_mcm = frozenset(global_mut_cm) | res.normal.mutated_cm_allocs
    pinned_ti = all_mod_ti_cls | res.normal.tainted_init_cls_ids
    late_imp = all_mod_imp | res.normal.imported | frozenset(global_taints)
    late_cont = all_mod_cont | res.normal.tainted_containers | frozenset(global_taints) | pinned
    late_wild = all_mod_wild or res.normal.wildcard_imported
    while (
        late_imp
        or late_cont
        or late_wild
        or pinned
        or pinned_allocs
        or pinned_mt
        or pinned_tm
        or pinned_wm
        or pinned_mcm
        or pinned_ti
    ):
        pass_ctx = _ScopeCtx(
            in_class=False,
            receiver=None,
            global_taints=global_taints,
            late_module_imports=late_imp,
            late_module_containers=late_cont,
            pinned_containers=pinned,
            pinned_allocs=pinned_allocs,
            def_node_ids=def_node_ids,
            literal_container_ids=literal_container_ids,
            late_module_wildcard=late_wild,
        )
        res = _exec_stmts(
            tree.body,
            State(
                tainted_containers=pinned,
                linked_allocs=all_mod_l_alloc,
                tainted_allocs=pinned_allocs,
                mutated_tainted_allocs=pinned_mt,
                tainted_member_allocs=pinned_tm,
                wiped_member_allocs=pinned_wm,
                mutated_cm_allocs=pinned_mcm,
                tainted_init_cls_ids=pinned_ti,
            ),
            pass_ctx,
        )
        if res.normal is None:
            return set()
        next_imp = (
            late_imp
            | frozenset().union(*(s.imported for s in res.observed))
            | res.normal.imported
            | frozenset(global_taints)
        )
        next_cont = (
            late_cont
            | frozenset().union(*(s.tainted_containers for s in res.observed))
            | res.normal.tainted_containers
            | frozenset(global_taints)
            | pinned
        )
        next_links = (
            all_mod_l_alloc
            | frozenset().union(*(s.linked_allocs for s in res.observed))
            | res.normal.linked_allocs
        )
        next_allocs = _propagate_tainted_allocs(
            pinned_allocs
            | frozenset().union(*(s.tainted_allocs for s in res.observed))
            | res.normal.tainted_allocs,
            next_links,
        )
        next_mt = (
            pinned_mt
            | frozenset().union(*(s.mutated_tainted_allocs for s in res.observed))
            | res.normal.mutated_tainted_allocs
        )
        next_tm = (
            pinned_tm
            | frozenset().union(*(s.tainted_member_allocs for s in res.observed))
            | res.normal.tainted_member_allocs
        )
        next_wm = (
            pinned_wm
            | frozenset().union(*(s.wiped_member_allocs for s in res.observed))
            | res.normal.wiped_member_allocs
        )
        next_mcm = (
            pinned_mcm
            | frozenset().union(*(s.mutated_cm_allocs for s in res.observed))
            | res.normal.mutated_cm_allocs
        )
        next_ti = (
            pinned_ti
            | frozenset().union(*(s.tainted_init_cls_ids for s in res.observed))
            | res.normal.tainted_init_cls_ids
        )
        next_wild = late_wild or any(s.wildcard_imported for s in res.observed) or res.normal.wildcard_imported
        if (next_imp, next_cont, next_allocs, next_mt, next_tm, next_wm, next_mcm, next_ti, next_wild) == (
            late_imp,
            late_cont,
            pinned_allocs,
            pinned_mt,
            pinned_tm,
            pinned_wm,
            pinned_mcm,
            pinned_ti,
            late_wild,
        ):
            break
        late_imp, late_cont, pinned_allocs, all_mod_l_alloc, pinned_mt, pinned_tm, pinned_wm, pinned_mcm, pinned_ti, late_wild = (
            next_imp,
            next_cont,
            next_allocs,
            next_links,
            next_mt,
            next_tm,
            next_wm,
            next_mcm,
            next_ti,
            next_wild,
        )

    if _TREE_FN_WIPED_MODULE:
        return set()
    final_state = _prune_class_members(res.normal)
    clean_defined = {
        v
        for v in final_state.defined
        if v not in final_state.module_invalid_vars
        and not ((_var_alloc_ids(final_state, v) - def_node_ids) & final_state.mutated_tainted_allocs)
    }
    live_class_syms = {
        m
        for (c, m) in final_state.class_members
        if c in final_state.defined
        and m not in final_state.imported
        and m not in global_taints
        and m not in final_state.module_invalid_vars
    }
    return set((clean_defined | live_class_syms) - final_state.imported - global_taints)


missing = 0
manifest_lines = manifest.read_text(encoding="utf-8").splitlines()
for raw in manifest_lines:
    if not raw.strip() or raw.lstrip().startswith("#"):
        continue
    cols = raw.split("\t")
    if len(cols) < 3:
        continue
    rel_p, sym_rx = cols[0].strip(), cols[1].strip()
    if not rel_p or not sym_rx or sym_rx == "-" or not rel_p.endswith(".py"):
        continue
    tgt = (root / rel_p).resolve()
    if tgt.exists():
        for part in sym_rx.split("|"):
            p_clean = part.strip()
            if ident_re.match(p_clean):
                _MANIFEST_DECLARED_PY_SYMBOLS.setdefault(tgt, set()).add(p_clean)

for lineno, raw in enumerate(manifest_lines, 1):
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
