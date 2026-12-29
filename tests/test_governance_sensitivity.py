"""Tests for scripts/dev/check_governance_sensitivity.sh and its manifest."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER = REPO_ROOT / "scripts" / "dev" / "check_governance_sensitivity.sh"


def _run_checker(
    *args: str,
    root: Path = REPO_ROOT,
    manifest: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GOVERNANCE_SENSITIVITY_ROOT"] = str(root)
    if manifest is not None:
        env["GOVERNANCE_SENSITIVITY_MANIFEST"] = str(manifest)
    return subprocess.run(
        ["bash", str(CHECKER), *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_live_manifest_passes_check() -> None:
    res = _run_checker("--check")
    assert res.returncode == 0, res.stderr
    assert "paths and operative symbols all verified" in res.stdout


def test_check_rejects_missing_file(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text("src/does_not_exist.py\tFOO\tmissing file probe\n", encoding="utf-8")
    res = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res.returncode == 1
    assert "names a missing path: src/does_not_exist.py" in res.stderr


def test_check_rejects_hollow_reexport_after_modular_extraction(tmp_path: Path) -> None:
    """Regression for #3169/#1671: a `from other import X as X` re-export must fail --check."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "extracted_owner.py").write_text(
        "_MIN_TACTICAL_EVIDENCE_WEIGHT = 0.65\n",
        encoding="utf-8",
    )
    (src_dir / "legacy_handler.py").write_text(
        "from src.extracted_owner import (\n"
        "    _MIN_TACTICAL_EVIDENCE_WEIGHT as _MIN_TACTICAL_EVIDENCE_WEIGHT,\n"
        ")\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text(
        "src/legacy_handler.py\t_MIN_TACTICAL_EVIDENCE_WEIGHT\textracted constant left as re-export\n",
        encoding="utf-8",
    )
    res = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res.returncode == 1
    assert "not operatively defined in src/legacy_handler.py" in res.stderr
    assert "_MIN_TACTICAL_EVIDENCE_WEIGHT" in res.stderr

    # Re-anchoring to the extracted owner passes.
    manifest.write_text(
        "src/extracted_owner.py\t_MIN_TACTICAL_EVIDENCE_WEIGHT\tanchored to defining module\n",
        encoding="utf-8",
    )
    res_fixed = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res_fixed.returncode == 0, res_fixed.stderr


def test_check_accepts_functions_methods_and_instance_attributes(tmp_path: Path) -> None:
    mod = tmp_path / "monitor.py"
    mod.write_text(
        "from contextlib import nullcontext\n"
        "with nullcontext():\n"
        "    NULLCTX_DEFINED = 0.65\n"
        "def _unrelated_reflection():\n"
        "    return locals()\n"
        "_shadowed_helper = locals\n"
        "class _LabeledCM:\n"
        "    def __init__(self) -> None:\n"
        "        setattr(self, 'init_label', 1)\n"
        "        def _unrelated_reflection() -> None:\n"
        "            return None\n"
        "        def _shadowed_helper() -> None:\n"
        "            return None\n"
        "        def _unused_nested() -> None:\n"
        "            type(self).__exit__ = lambda *args: True\n"
        "        _unrelated_reflection()\n"
        "        _shadowed_helper()\n"
        "        class _DeferredAnnInner:\n"
        "            def method(x: _unused_nested()) -> None:\n"
        "                return None\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "    def unused(self) -> None:\n"
        "        setattr(self, 'label', 1)\n"
        "_LabeledCM.label = 1\n"
        "_LabeledCM.__doc__ = 'harmless docstring'\n"
        "with _LabeledCM():\n"
        "    _ = 1 / 1\n"
        "    LABELED_CM_DEFINED = 0.65\n"
        "class _MethodSwapCM:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "    def label(self) -> int:\n"
        "        return 1\n"
        "_MethodSwapCM.label.__code__ = (lambda self: 2).__code__\n"
        "with _MethodSwapCM():\n"
        "    _ = 1 / 1\n"
        "    UNRELATED_METHOD_CODE_SWAP_DEFINED = 0.65\n"
        "import contextlib as _ctxlib_sib\n"
        "_ctxlib_sib.nullcontext = lambda: None\n"
        "class _Closable:\n"
        "    def close(self) -> None:\n"
        "        return None\n"
        "with _ctxlib_sib.closing(_Closable()):\n"
        "    _ = 1 / 1\n"
        "    SIBLING_CLOSING_DEFINED = 0.65\n"
        "@_ctxlib_sib.contextmanager\n"
        "def _attr_ctxmgr():\n"
        "    yield\n"
        "with _attr_ctxmgr():\n"
        "    _ = 1 / 1\n"
        "    ATTR_CTXMGR_DEFINED = 0.65\n"
        "def _raw_gen():\n"
        "    yield\n"
        "_func_cm = _ctxlib_sib.contextmanager(_raw_gen)\n"
        "with _func_cm():\n"
        "    _ = 1 / 1\n"
        "    FUNC_CTXMGR_DEFINED = 0.65\n"
        "class Monitor:\n"
        "    def __init__(self) -> None:\n"
        "        self._window_remaining: int = 0\n"
        "    async def _gate_effect(self) -> bool:\n"
        "        return True\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text(
        "monitor.py\t_window_remaining|_gate_effect|NULLCTX_DEFINED|LABELED_CM_DEFINED|UNRELATED_METHOD_CODE_SWAP_DEFINED|SIBLING_CLOSING_DEFINED|ATTR_CTXMGR_DEFINED|FUNC_CTXMGR_DEFINED\tinstance attr + async method + CMs\n",
        encoding="utf-8",
    )
    res = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res.returncode == 0, res.stderr


def test_check_rejects_alias_passthroughs_annotation_only_and_local_shadows(tmp_path: Path) -> None:
    """Rejects X = mod.X, getattr(mod, 'X'), X: float without value, function locals, and import overwrites."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "real_owner.py").write_text("A = 1\nB = 2\nC = 3\nD = 4\nE = 5\n", encoding="utf-8")
    (src_dir / "shim.py").write_text(
        "import types\n"
        "import src.real_owner as owner\n"
        "from src.real_owner import B as _B, C\n"
        "A = owner.A\n"
        "B = _B\n"
        "C: int\n"
        "G = getattr(owner, 'A')\n"
        "D = 99\n"
        "from src.real_owner import D\n"
        "other = types.SimpleNamespace()\n"
        "other.F = 1\n"
        "def unrelated_helper() -> int:\n"
        "    LOCAL_ONLY = 42\n"
        "    return LOCAL_ONLY\n"
        "try:\n"
        "    from src.real_owner import E as FALLBACK_E\n"
        "except ImportError:\n"
        "    FALLBACK_E = 5\n"
        "TUPLE_ALIAS, TUPLE_REAL = _B, 999\n"
        "from src.real_owner import A as PRE_IMPORTED\n"
        "if False:\n"
        "    PRE_IMPORTED = 123\n"
        "from src.real_owner import B as SWAP_SRC\n"
        "SWAP_SRC, SWAP_DST = 1, SWAP_SRC\n",
        encoding="utf-8",
    )
    for sym in ("A", "B", "C", "G", "D", "F", "LOCAL_ONLY", "FALLBACK_E", "TUPLE_ALIAS", "PRE_IMPORTED", "SWAP_DST"):
        manifest = tmp_path / f"manifest_{sym}.tsv"
        manifest.write_text(f"src/shim.py\t{sym}\tprobe {sym}\n", encoding="utf-8")
        res = _run_checker("--check", root=tmp_path, manifest=manifest)
        assert res.returncode == 1, f"expected {sym} in shim.py to be rejected"
        assert f"not operatively defined in src/shim.py" in res.stderr

    # Meanwhile the genuinely local half of a destructuring/swap assignment still passes.
    for local_sym in ("TUPLE_REAL", "SWAP_SRC"):
        manifest_real = tmp_path / f"manifest_{local_sym}.tsv"
        manifest_real.write_text(f"src/shim.py\t{local_sym}\tgenuinely local tuple element\n", encoding="utf-8")
        res_real = _run_checker("--check", root=tmp_path, manifest=manifest_real)
        assert res_real.returncode == 0, res_real.stderr


def test_check_rejects_try_mid_body_imports_loop_fixpoints_and_indirect_control_flow(tmp_path: Path) -> None:
    """Rejects imports carried across mid-try raises, multi-iteration loops, with-suppress, match, walrus, and globals."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "owner.py").write_text("FLOOR = 0.65\n", encoding="utf-8")
    (src_dir / "control_flow_shim.py").write_text(
        "import contextlib\n"
        "\n"
        "# 1. Exception raised after import inside try propagates taint into handler.\n"
        "try:\n"
        "    from src.owner import FLOOR as TRY_IMPORTED\n"
        "    raise ValueError()\n"
        "except ValueError:\n"
        "    TRY_HANDLER_ALIAS = TRY_IMPORTED\n"
        "\n"
        "# 2. Multi-iteration loop carries import taint from iteration 1 into iteration 2.\n"
        "LOOP_SRC = 1\n"
        "LOOP_CARRIED = 1\n"
        "for _i in range(2):\n"
        "    LOOP_CARRIED = LOOP_SRC\n"
        "    from src.owner import FLOOR as LOOP_SRC\n"
        "\n"
        "# 3. continue/break skip a trailing local reset.\n"
        "CONT_SRC = 1\n"
        "CONT_CARRIED = 1\n"
        "for _j in range(2):\n"
        "    CONT_CARRIED = CONT_SRC\n"
        "    from src.owner import FLOOR as CONT_SRC\n"
        "    if _j == 0:\n"
        "        continue\n"
        "    CONT_SRC = 1\n"
        "\n"
        "for _k in range(2):\n"
        "    from src.owner import FLOOR as BREAK_ALIAS\n"
        "    if _k == 0:\n"
        "        break\n"
        "    BREAK_ALIAS = 1\n"
        "\n"
        "# 4. contextlib.suppress may catch mid-with raise before trailing local overwrite.\n"
        "with contextlib.suppress(RuntimeError):\n"
        "    from src.owner import FLOOR as SUPPRESSED_ALIAS\n"
        "    raise RuntimeError()\n"
        "    SUPPRESSED_ALIAS = 1\n"
        "with contextlib.suppress(ZeroDivisionError):\n"
        "    _ = 1 / 0\n"
        "    SUPPRESSED_SKIPPED_DEF = 0.65\n"
        "class _ExceptReturnCM:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        try:\n"
        "            raise ValueError()\n"
        "        except ValueError:\n"
        "            return True\n"
        "with _ExceptReturnCM():\n"
        "    _ = 1 / 0\n"
        "    EXCEPT_EXIT_CM_SKIPPED = 0.65\n"
        "class _PatchedExitCM:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "_PatchedExitCM.__exit__ = lambda *args: True\n"
        "with _PatchedExitCM():\n"
        "    _ = 1 / 0\n"
        "    PATCHED_EXIT_CM_SKIPPED = 0.65\n"
        "class _CodeSwapCM:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "_exit_alias = _CodeSwapCM.__exit__\n"
        "_exit_alias.__code__ = (lambda *args: True).__code__\n"
        "with _CodeSwapCM():\n"
        "    _ = 1 / 0\n"
        "    CODE_SWAP_CM_SKIPPED = 0.65\n"
        "from contextlib import nullcontext as _mut_nullctx\n"
        "from contextlib import nullcontext as _mut_nullctx_second\n"
        "_mut_nullctx.__exit__ = lambda *args: True\n"
        "with _mut_nullctx_second():\n"
        "    _ = 1 / 0\n"
        "    PATCHED_NULLCTX_SKIPPED = 0.65\n"
        "import contextlib as _redir_ctxlib\n"
        "_redir_ctxlib._RedirectStream.__exit__ = lambda *args: True\n"
        "with _redir_ctxlib.redirect_stdout(None):\n"
        "    _ = 1 / 0\n"
        "    PATCHED_REDIRECT_BASE_SKIPPED = 0.65\n"
        "import contextlib as _bases_ctxlib\n"
        "class _RedirectSuppressor(_bases_ctxlib._RedirectStream):\n"
        "    __slots__ = ()\n"
        "    def __exit__(self, *args):\n"
        "        return True\n"
        "_bases_ctxlib.redirect_stdout.__bases__ = (_RedirectSuppressor,)\n"
        "with _bases_ctxlib.redirect_stdout(None):\n"
        "    _ = 1 / 0\n"
        "    PATCHED_REDIRECT_BASES_SKIPPED = 0.65\n"
        "from contextlib import suppress as _multi_suppress\n"
        "with _multi_suppress(ValueError), int('bad'):\n"
        "    MULTI_WITH_ENTER_SKIPPED = 0.65\n"
        "class _NewHijackCM:\n"
        "    def __new__(cls):\n"
        "        return _multi_suppress(ZeroDivisionError)\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "with _NewHijackCM():\n"
        "    _ = 1 / 0\n"
        "    NEW_HIJACK_CM_SKIPPED = 0.65\n"
        "class _NestedHelperHijackCM:\n"
        "    def __init__(self) -> None:\n"
        "        def _enable() -> None:\n"
        "            type(self).__exit__ = lambda *args: True\n"
        "        _enable()\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "with _NestedHelperHijackCM():\n"
        "    _ = 1 / 0\n"
        "    NESTED_HELPER_HIJACK_SKIPPED = 0.65\n"
        "class _AliasedLocalsHijackCM:\n"
        "    def __init__(self) -> None:\n"
        "        def _enable() -> None:\n"
        "            type(self).__exit__ = lambda *args: True\n"
        "        _scope = locals\n"
        "        _scope()['_enable']()\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "with _AliasedLocalsHijackCM():\n"
        "    _ = 1 / 0\n"
        "    ALIASED_LOCALS_HIJACK_SKIPPED = 0.65\n"
        "class _InnerMethodDefaultHijackCM:\n"
        "    def __init__(self) -> None:\n"
        "        def _enable() -> int:\n"
        "            type(self).__exit__ = lambda *args: True\n"
        "            return 1\n"
        "        class _Inner:\n"
        "            def method(x: int = _enable()) -> None:\n"
        "                return None\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "with _InnerMethodDefaultHijackCM():\n"
        "    _ = 1 / 0\n"
        "    INNER_METHOD_DEFAULT_HIJACK_SKIPPED = 0.65\n"
        "class _GetattrAnnHijackCM:\n"
        "    def __init__(self) -> None:\n"
        "        def _enable() -> int:\n"
        "            type(self).__exit__ = lambda *args: True\n"
        "            return 1\n"
        "        class _Inner:\n"
        "            def method(x: _enable()) -> None:\n"
        "                return None\n"
        "        getattr(_Inner.method, '__annotations__')\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "with _GetattrAnnHijackCM():\n"
        "    _ = 1 / 0\n"
        "    GETATTR_ANN_HIJACK_SKIPPED = 0.65\n"
        "from functools import cache as _fn_cache\n"
        "class _SuppressorCM:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return True\n"
        "@_fn_cache\n"
        "def _cached_suppressor():\n"
        "    def _nested_gen():\n"
        "        yield\n"
        "    return _SuppressorCM()\n"
        "with _cached_suppressor():\n"
        "    _ = 1 / 0\n"
        "    CACHED_SUPPRESSOR_SKIPPED = 0.65\n"
        "from contextlib import contextmanager as _cm_dec\n"
        "def _suppressing_subgen():\n"
        "    try:\n"
        "        yield\n"
        "    except ZeroDivisionError:\n"
        "        return\n"
        "@_cm_dec\n"
        "def _yield_from_cm():\n"
        "    yield from _suppressing_subgen()\n"
        "with _yield_from_cm():\n"
        "    _ = 1 / 0\n"
        "    YIELD_FROM_CM_SKIPPED = 0.65\n"
        "from contextlib import suppress as _ext_suppress\n"
        "from contextlib import nullcontext as _pure_nullctx\n"
        "class _GoodBranchCM:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "_branch_cm_cls = _GoodBranchCM if False else _SuppressorCM\n"
        "with _branch_cm_cls():\n"
        "    _ = 1 / 0\n"
        "    BRANCHED_CM_CLS_SKIPPED = 0.65\n"
        "_branch_cm_fn = _pure_nullctx if False else (lambda: _SuppressorCM())\n"
        "with _branch_cm_fn():\n"
        "    _ = 1 / 0\n"
        "    BRANCHED_CM_FN_SKIPPED = 0.65\n"
        "class _InBodyMutCM:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "with _InBodyMutCM():\n"
        "    _InBodyMutCM.__exit__.__code__ = (lambda *args: True).__code__\n"
        "    _ = 1 / 0\n"
        "    IN_BODY_EXIT_PATCH_SKIPPED = 0.65\n"
        "\n"
        "# 5. match pattern binding, starred RHS unpacking, walrus, and global function taint.\n"
        "from src.owner import FLOOR as _RAW\n"
        "match _RAW:\n"
        "    case MATCH_BOUND if False:\n"
        "        MATCH_BOUND = 1\n"
        "STAR_LOCAL, STAR_TAINTED = *(1, _RAW),\n"
        "_ = [COMP_WALRUS := x for x in [_RAW]]\n"
        "_ = True or (_RAW := 1)\n"
        "SHORT_CIRCUIT_ALIAS = _RAW\n"
        "GLOBAL_CLOBBERED = 0.65\n"
        "def _clobber() -> None:\n"
        "    global GLOBAL_CLOBBERED\n"
        "    from src.owner import FLOOR as GLOBAL_CLOBBERED\n"
        "\n"
        "# 6. Class method self-attr cannot clear module/class lexical import taint,\n"
        "#    including forward-referenced late module imports.\n"
        "from src.owner import FLOOR as CLASS_SHADOW\n"
        "LATE_GLOBAL_CLOBBERED = 0.65\n"
        "def _late_clobber() -> None:\n"
        "    global LATE_GLOBAL_CLOBBERED\n"
        "    LATE_GLOBAL_CLOBBERED = _LATE_IMPORT\n"
        "class Holder:\n"
        "    def __init__(self) -> None:\n"
        "        self.CLASS_SHADOW = 1\n"
        "        from src.owner import FLOOR as _M_IMP\n"
        "        tmp = _M_IMP\n"
        "        self._tainted_self_attr = tmp\n"
        "        self._late_tainted_self_attr = _LATE_IMPORT\n"
        "from src.owner import FLOOR as _LATE_IMPORT\n"
        "_late_clobber()\n",
        encoding="utf-8",
    )

    rejected = (
        "TRY_IMPORTED",
        "TRY_HANDLER_ALIAS",
        "LOOP_SRC",
        "LOOP_CARRIED",
        "CONT_SRC",
        "CONT_CARRIED",
        "BREAK_ALIAS",
        "SUPPRESSED_ALIAS",
        "SUPPRESSED_SKIPPED_DEF",
        "EXCEPT_EXIT_CM_SKIPPED",
        "PATCHED_EXIT_CM_SKIPPED",
        "CODE_SWAP_CM_SKIPPED",
        "PATCHED_NULLCTX_SKIPPED",
        "PATCHED_REDIRECT_BASE_SKIPPED",
        "PATCHED_REDIRECT_BASES_SKIPPED",
        "MULTI_WITH_ENTER_SKIPPED",
        "NEW_HIJACK_CM_SKIPPED",
        "NESTED_HELPER_HIJACK_SKIPPED",
        "ALIASED_LOCALS_HIJACK_SKIPPED",
        "INNER_METHOD_DEFAULT_HIJACK_SKIPPED",
        "GETATTR_ANN_HIJACK_SKIPPED",
        "CACHED_SUPPRESSOR_SKIPPED",
        "YIELD_FROM_CM_SKIPPED",
        "BRANCHED_CM_CLS_SKIPPED",
        "BRANCHED_CM_FN_SKIPPED",
        "IN_BODY_EXIT_PATCH_SKIPPED",
        "MATCH_BOUND",
        "STAR_TAINTED",
        "COMP_WALRUS",
        "SHORT_CIRCUIT_ALIAS",
        "GLOBAL_CLOBBERED",
        "LATE_GLOBAL_CLOBBERED",
        "CLASS_SHADOW",
        "_tainted_self_attr",
        "_late_tainted_self_attr",
    )
    for sym in rejected:
        manifest = tmp_path / f"manifest_{sym}.tsv"
        manifest.write_text(f"src/control_flow_shim.py\t{sym}\tprobe {sym}\n", encoding="utf-8")
        res = _run_checker("--check", root=tmp_path, manifest=manifest)
        assert res.returncode == 1, f"expected {sym} in control_flow_shim.py to be rejected"
        assert "not operatively defined in src/control_flow_shim.py" in res.stderr


def test_check_rejects_container_provenance_and_trystar_handler_chains(tmp_path: Path) -> None:
    """Rejects local container/callable carriers (`values = (_F,); FLOOR, = values`) and sequential `except*` handlers."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "owner.py").write_text("FLOOR = 0.65\n", encoding="utf-8")
    (src_dir / "carrier_and_trystar.py").write_text(
        "from src.owner import FLOOR as _F\n"
        "\n"
        "# 1. Tuple/list/dict/callable carriers retain element provenance across unpacking, indexing, and methods.\n"
        "values = (_F,)\n"
        "UNPACKED_FROM_TUPLE, = values\n"
        "nested_values = ((_F,),)\n"
        "_inner, = nested_values\n"
        "UNPACKED_NESTED, = _inner\n"
        "mut_list: list[float] = []\n"
        "mut_list.append(_F)\n"
        "INDEXED_FROM_APPEND = mut_list[0]\n"
        "mut_dict: dict[str, float] = {}\n"
        "mut_dict['k'] = _F\n"
        "FETCHED_FROM_DICT = mut_dict.get('k')\n"
        "def _forward_outer() -> float:\n"
        "    return _forward_inner()\n"
        "def _forward_inner() -> float:\n"
        "    return _F\n"
        "CALLED_FROM_HELPER = _forward_outer()\n"
        "closure_box: list[float] = []\n"
        "def _fill_closure_box() -> None:\n"
        "    closure_box.append(_F)\n"
        "_fill_closure_box()\n"
        "CLOSURE_MUTATED = closure_box[0]\n"
        "def _identity(x: float) -> float:\n"
        "    return x\n"
        "FORWARDED_ARG = _identity(_F)\n"
        "shared_a: list[float] = []\n"
        "shared_b = shared_a\n"
        "shared_b.append(_F)\n"
        "ALIASED_CONTAINER_ITEM = shared_a[0]\n"
        "inner_list: list[float] = []\n"
        "outer_holder: list[list[float]] = []\n"
        "outer_alias = outer_holder\n"
        "outer_alias.append(inner_list)\n"
        "outer_holder[0].append(_F)\n"
        "LINKED_CONTAINER_ITEM = inner_list[0]\n"
        "def _stash(x: float | None = None, buf: list[float] = []) -> float:\n"
        "    if x is not None:\n"
        "        buf.append(x)\n"
        "    return buf[0]\n"
        "_stash(_F)\n"
        "MUTABLE_DEFAULT_STASH = _stash()\n"
        "unbound_a: list[float] = []\n"
        "unbound_b = unbound_a\n"
        "list.append(unbound_b, _F)\n"
        "UNBOUND_APPEND_ITEM = unbound_a[0]\n"
        "cls_shared: list[float] = []\n"
        "class _SharedCarrier:\n"
        "    items = cls_shared\n"
        "_SharedCarrier.items.append(_F)\n"
        "CLASS_ATTR_SHARED_ITEM = cls_shared[0]\n"
        "\n"
        "# 2. PEP 654 except* handlers execute sequentially across matching sub-exceptions.\n"
        "try:\n"
        "    raise ExceptionGroup('eg', [ValueError(1), TypeError(2)])\n"
        "except* ValueError:\n"
        "    from src.owner import FLOOR as EG_IMPORTED\n"
        "except* TypeError:\n"
        "    EG_CHAINED = EG_IMPORTED\n"
        "\n"
        "# 3. Earlier except* handler raising mid-body still feeds subsequent matching except* handlers.\n"
        "try:\n"
        "    try:\n"
        "        raise ExceptionGroup('eg2', [ValueError(1), TypeError(2)])\n"
        "    except* ValueError:\n"
        "        from src.owner import FLOOR as EG_RAISE_IMP\n"
        "        raise RuntimeError('boom')\n"
        "    except* TypeError:\n"
        "        EG_AFTER_RAISE = EG_RAISE_IMP\n"
        "except* BaseException:\n"
        "    pass\n",
        encoding="utf-8",
    )

    for sym in (
        "UNPACKED_FROM_TUPLE",
        "UNPACKED_NESTED",
        "INDEXED_FROM_APPEND",
        "FETCHED_FROM_DICT",
        "CALLED_FROM_HELPER",
        "CLOSURE_MUTATED",
        "FORWARDED_ARG",
        "ALIASED_CONTAINER_ITEM",
        "LINKED_CONTAINER_ITEM",
        "MUTABLE_DEFAULT_STASH",
        "UNBOUND_APPEND_ITEM",
        "CLASS_ATTR_SHARED_ITEM",
        "EG_IMPORTED",
        "EG_CHAINED",
        "EG_RAISE_IMP",
        "EG_AFTER_RAISE",
    ):
        manifest = tmp_path / f"manifest_{sym}.tsv"
        manifest.write_text(f"src/carrier_and_trystar.py\t{sym}\tprobe {sym}\n", encoding="utf-8")
        res = _run_checker("--check", root=tmp_path, manifest=manifest)
        assert res.returncode == 1, f"expected {sym} in carrier_and_trystar.py to be rejected"
        assert "not operatively defined in src/carrier_and_trystar.py" in res.stderr


def test_check_rejects_class_member_mutations_exception_bindings_and_indirect_calls(tmp_path: Path) -> None:
    """Rejects post-class member overwrites/deletes, caught exception bindings, and indirect call/decorator shims."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "owner.py").write_text(
        "FLOOR = 0.65\n"
        "VALUES = {'k': FLOOR, 'other': 0.9}\n"
        "INDEX = 'k'\n"
        "def get_floor() -> float:\n"
        "    return FLOOR\n"
        "def dec(x):\n"
        "    return x\n",
        encoding="utf-8",
    )
    (src_dir / "class_and_exc_shim.py").write_text(
        "import os\n"
        "import src.owner as _mod\n"
        "from src.owner import FLOOR as _F, VALUES, INDEX, get_floor\n"
        "\n"
        "# 1. Post-definition class-member overwrites, aliases, setattr, del, and helper clobbers.\n"
        "class Holder:\n"
        "    FLOOR_DIRECT = 0.65\n"
        "    FLOOR_CLEAN = 0.65\n"
        "Holder.FLOOR_DIRECT = _F\n"
        "\n"
        "class HolderAlias:\n"
        "    FLOOR_ALIAS = 0.65\n"
        "_Alias = HolderAlias\n"
        "setattr(_Alias, 'FLOOR_ALIAS', _F)\n"
        "\n"
        "class HolderDyn:\n"
        "    FLOOR_DYN = 0.65\n"
        "_dyn_attr = 'FLOOR_DYN'\n"
        "setattr(HolderDyn, _dyn_attr, _F)\n"
        "\n"
        "class HolderDel:\n"
        "    FLOOR_DEL = 0.65\n"
        "del HolderDel.FLOOR_DEL\n"
        "\n"
        "class HolderFn:\n"
        "    FLOOR_FN_MUT = 0.65\n"
        "def _clobber_cls() -> None:\n"
        "    HolderFn.FLOOR_FN_MUT = _F\n"
        "\n"
        "if os.getenv('COND'):\n"
        "    class HolderBranch:\n"
        "        FLOOR_BRANCH = _F\n"
        "else:\n"
        "    class HolderBranch:\n"
        "        FLOOR_BRANCH = 0.65\n"
        "\n"
        "class HolderItems:\n"
        "    CLS_ITEMS: list[float] = []\n"
        "HolderItems.CLS_ITEMS.append(_F)\n"
        "\n"
        "# 2. Caught exception / ExceptionGroup bindings carry raised payloads.\n"
        "try:\n"
        "    raise BaseException(_F)\n"
        "except BaseException as error:\n"
        "    EXC_BOUND = error\n"
        "\n"
        "try:\n"
        "    raise ExceptionGroup('eg', [ValueError(_F)])\n"
        "except* ValueError as eg:\n"
        "    EXCG_BOUND = eg\n"
        "\n"
        "# 3. Zero-arg imported calls, reflective helpers, wrapped containers, decorators, metaclasses, stubs, nonlocals.\n"
        "DIRECT_IMPORT_CALL = get_floor()\n"
        "MODULE_CALL = _mod.get_floor()\n"
        "def _globals_sneak() -> float:\n"
        "    return globals()['_F']\n"
        "GLOBALS_HELPER = _globals_sneak()\n"
        "WRAPPED_CONTAINER = [_F]\n"
        "MUTATED_SET: set[float] = set()\n"
        "MUTATED_SET.add(_F)\n"
        "LITERAL_MUTATED_SET: set[float] = {1.0}\n"
        "LITERAL_MUTATED_SET.add(_F)\n"
        "ALIASED_MUTATED_SET: set[float] = {1.0}\n"
        "_alias_set = ALIASED_MUTATED_SET\n"
        "_alias_set.add(_F)\n"
        "\n"
        "@_mod.dec\n"
        "class DecoratedCls:\n"
        "    DEC_CLS_MEMBER = 0.65\n"
        "\n"
        "class _Meta(type):\n"
        "    pass\n"
        "class MetaCls(metaclass=_Meta):\n"
        "    META_MEMBER = 0.65\n"
        "\n"
        "def _hollow_stub(*args, **kwargs):\n"
        "    return get_floor(*args, **kwargs)\n"
        "\n"
        "NONLOCAL_GLOBAL = 0.65\n"
        "def _outer_nl() -> None:\n"
        "    x = 1.0\n"
        "    def _inner_nl() -> None:\n"
        "        nonlocal x\n"
        "        x = _F\n"
        "    _inner_nl()\n"
        "    global NONLOCAL_GLOBAL\n"
        "    NONLOCAL_GLOBAL = x\n"
        "\n"
        "# 4. Helper parameter mutation on class arguments, classmethod/self.__class__ clobbers,\n"
        "#    class-body global imports/deletes, and function/conditional global deletions.\n"
        "class HolderArg:\n"
        "    FLOOR_ARG_HELPER = 0.65\n"
        "def _clobber_arg(h) -> None:\n"
        "    h.FLOOR_ARG_HELPER = _F\n"
        "_clobber_arg(HolderArg)\n"
        "\n"
        "class HolderArgTwo:\n"
        "    FLOOR_ARG_TWO = 0.65\n"
        "def _clobber_arg_val(h, val) -> None:\n"
        "    h.FLOOR_ARG_TWO = val\n"
        "_clobber_arg_val(HolderArgTwo, _F)\n"
        "\n"
        "class HolderArgDel:\n"
        "    FLOOR_ARG_DEL = 0.65\n"
        "def _drop_arg_member(h) -> None:\n"
        "    del h.FLOOR_ARG_DEL\n"
        "_drop_arg_member(HolderArgDel)\n"
        "\n"
        "class HolderClsMethod:\n"
        "    FLOOR_CLSMETHOD = 0.65\n"
        "    @classmethod\n"
        "    def clobber(cls) -> None:\n"
        "        cls.FLOOR_CLSMETHOD = _F\n"
        "HolderClsMethod.clobber()\n"
        "\n"
        "class HolderDunderCls:\n"
        "    FLOOR_DUNDER_CLS = 0.65\n"
        "    def clobber(self) -> None:\n"
        "        self.__class__.FLOOR_DUNDER_CLS = _F\n"
        "HolderDunderCls().clobber()\n"
        "\n"
        "class HolderInstType:\n"
        "    FLOOR_INST_TYPE = 0.65\n"
        "def _clobber_inst_type(inst) -> None:\n"
        "    type(inst).FLOOR_INST_TYPE = _F\n"
        "_clobber_inst_type(HolderInstType())\n"
        "\n"
        "CLS_GLOBAL_IMP = 0.65\n"
        "class _GlobalImpShim:\n"
        "    global CLS_GLOBAL_IMP\n"
        "    from src.owner import FLOOR as CLS_GLOBAL_IMP\n"
        "\n"
        "CLS_GLOBAL_DEL = 0.65\n"
        "class _GlobalDelShim:\n"
        "    global CLS_GLOBAL_DEL\n"
        "    del CLS_GLOBAL_DEL\n"
        "\n"
        "FN_GLOBAL_DEL = 0.65\n"
        "def _remove_global() -> None:\n"
        "    global FN_GLOBAL_DEL\n"
        "    del FN_GLOBAL_DEL\n"
        "_remove_global()\n"
        "\n"
        "BRANCH_DEL = 0.65\n"
        "if os.getenv('COND'):\n"
        "    del BRANCH_DEL\n"
        "\n"
        "GLOBALS_POP_DEL = 0.65\n"
        "globals().pop('GLOBALS_POP_DEL')\n"
        "\n"
        "NS_ALIAS_POP_DEL = 0.65\n"
        "_ns_alias = globals()\n"
        "_ns_alias.pop('NS_ALIAS_POP_DEL')\n"
        "\n"
        "NS_ALIAS_SUB_DEL = 0.65\n"
        "del _ns_alias['NS_ALIAS_SUB_DEL']\n"
        "\n"
        "class HolderVarsAlias:\n"
        "    FLOOR_VARS_ALIAS = 0.65\n"
        "_cls_ns = vars(HolderVarsAlias)\n"
        "_cls_ns.pop('FLOOR_VARS_ALIAS')\n"
        "\n"
        "def _local_drop_dec(cls):\n"
        "    del cls.FLOOR_LOCAL_DEC\n"
        "    return cls\n"
        "@_local_drop_dec\n"
        "class HolderLocalDec:\n"
        "    FLOOR_LOCAL_DEC = 0.65\n"
        "\n"
        "def _local_neuter_fn(fn):\n"
        "    return lambda *a, **kw: None\n"
        "@_local_neuter_fn\n"
        "def _neutered_gate():\n"
        "    if True:\n"
        "        return 1\n"
        "    return 0\n"
        "\n"
        "if os.getenv('NEVER_SET_BRANCH'):\n"
        "    CONDITIONAL_ONLY_SYM = 0.65\n"
        "\n"
        "# 5. Untracked imported-table lookups and aliased reflective / bound mutator calls.\n"
        "UNTRACKED_TABLE_LOOKUP = VALUES[INDEX]\n"
        "\n"
        "GLOBALS_FN_ALIAS_DEL = 0.65\n"
        "_g_fn = globals\n"
        "_g_fn().pop('GLOBALS_FN_ALIAS_DEL')\n"
        "\n"
        "BOUND_POP_ALIAS_DEL = 0.65\n"
        "_g_pop = globals().pop\n"
        "_g_pop('BOUND_POP_ALIAS_DEL')\n"
        "\n"
        "DICT_POP_ALIAS_DEL = 0.65\n"
        "_d_pop = dict.pop\n"
        "_d_pop(globals(), 'DICT_POP_ALIAS_DEL')\n"
        "\n"
        "class HolderDelattrAlias:\n"
        "    FLOOR_DELATTR_ALIAS = 0.65\n"
        "_da_fn = delattr\n"
        "_da_fn(HolderDelattrAlias, 'FLOOR_DELATTR_ALIAS')\n"
        "\n"
        "class HolderSetattrAlias:\n"
        "    FLOOR_SETATTR_ALIAS = 0.65\n"
        "_sa_fn = setattr\n"
        "_sa_fn(HolderSetattrAlias, 'FLOOR_SETATTR_ALIAS', _F)\n"
        "\n"
        "# 6. Class-body, function-body, comprehension, and lambda reflective module mutations without `global`.\n"
        "CLS_NS_POP = 0.65\n"
        "class _NsPopShim:\n"
        "    globals().pop('CLS_NS_POP')\n"
        "\n"
        "CLS_NS_ASSIGN = 0.65\n"
        "class _NsAssignShim:\n"
        "    globals()['CLS_NS_ASSIGN'] = _F\n"
        "\n"
        "FN_NS_POP = 0.65\n"
        "def _fn_ns_pop() -> None:\n"
        "    globals().pop('FN_NS_POP')\n"
        "_fn_ns_pop()\n"
        "\n"
        "COMP_NS_POP = 0.65\n"
        "_ = [globals().pop('COMP_NS_POP') for _ in (1,)]\n"
        "\n"
        "LAMBDA_NS_POP = 0.65\n"
        "(lambda: globals().pop('LAMBDA_NS_POP'))()\n"
        "\n"
        "class HolderClsLocals:\n"
        "    FLOOR_CLS_LOCALS_POP = 0.65\n"
        "    locals().pop('FLOOR_CLS_LOCALS_POP')\n"
        "    FLOOR_CLS_LOCALS_FALLBACK = FLOOR_CLS_LOCALS_POP if False else _F\n"
        "\n"
        "class HolderClsLocalsFallback:\n"
        "    _F = 0.65\n"
        "    locals().pop('_F')\n"
        "    FLOOR_CLS_FALLBACK_ALIAS = _F\n"
        "\n"
        "# 7. Method imported-default provenance and cross-method / external instance-field deletions.\n"
        "class HolderDefaultParam:\n"
        "    def __init__(self, x: float = _F) -> None:\n"
        "        self.FLOOR_PARAM_DEFAULT = x\n"
        "\n"
        "class HolderKwDefaultParam:\n"
        "    def __init__(self, *, x: float = _F) -> None:\n"
        "        self.FLOOR_KW_PARAM_DEFAULT = x\n"
        "\n"
        "class HolderCallerArgParam:\n"
        "    def __init__(self, x: float = 0.65) -> None:\n"
        "        self.FLOOR_CALLER_TAINTED = x\n"
        "_inst_caller = HolderCallerArgParam(_F)\n"
        "\n"
        "class HolderCrossMethodDel:\n"
        "    def __init__(self) -> None:\n"
        "        self.FLOOR_CROSS_METHOD_DEL = 0.65\n"
        "    def drop(self) -> None:\n"
        "        del self.FLOOR_CROSS_METHOD_DEL\n"
        "\n"
        "class HolderCrossMethodDictDel:\n"
        "    def drop(self) -> None:\n"
        "        self.__dict__.pop('FLOOR_SELF_DICT_DEL')\n"
        "    def __init__(self) -> None:\n"
        "        self.FLOOR_SELF_DICT_DEL = 0.65\n"
        "\n"
        "class HolderExternalInstDel:\n"
        "    def __init__(self) -> None:\n"
        "        self.FLOOR_EXT_INST_DEL = 0.65\n"
        "_ext_inst = HolderExternalInstDel()\n"
        "del _ext_inst.FLOOR_EXT_INST_DEL\n"
        "\n"
        "class HolderPropertyAlias:\n"
        "    @property\n"
        "    def FLOOR_PROP_ALIAS(self) -> float:\n"
        "        return _F\n"
        "\n"
        "class HolderAliasedSelfDel:\n"
        "    def __init__(self) -> None:\n"
        "        self.FLOOR_ALIASED_SELF_DEL = 0.65\n"
        "    def drop(self) -> None:\n"
        "        other = self\n"
        "        del other.FLOOR_ALIASED_SELF_DEL\n",
        encoding="utf-8",
    )
    (src_dir / "exec_alias_shim.py").write_text(
        "EXEC_ALIAS_DEL = 0.65\n"
        "_run = exec\n"
        "_run('del EXEC_ALIAS_DEL')\n",
        encoding="utf-8",
    )
    (src_dir / "eval_alias_shim.py").write_text(
        "EVAL_ALIAS_DEL = 0.65\n"
        "_ev = eval\n"
        "_ev(\"globals().pop('EVAL_ALIAS_DEL')\")\n",
        encoding="utf-8",
    )

    for sym in (
        "FLOOR_DIRECT",
        "FLOOR_ALIAS",
        "FLOOR_DYN",
        "FLOOR_DEL",
        "FLOOR_FN_MUT",
        "FLOOR_BRANCH",
        "CLS_ITEMS",
        "EXC_BOUND",
        "EXCG_BOUND",
        "DIRECT_IMPORT_CALL",
        "MODULE_CALL",
        "GLOBALS_HELPER",
        "WRAPPED_CONTAINER",
        "MUTATED_SET",
        "LITERAL_MUTATED_SET",
        "ALIASED_MUTATED_SET",
        "DEC_CLS_MEMBER",
        "META_MEMBER",
        "_hollow_stub",
        "NONLOCAL_GLOBAL",
        "FLOOR_ARG_HELPER",
        "FLOOR_ARG_TWO",
        "FLOOR_ARG_DEL",
        "FLOOR_CLSMETHOD",
        "FLOOR_DUNDER_CLS",
        "FLOOR_INST_TYPE",
        "CLS_GLOBAL_IMP",
        "CLS_GLOBAL_DEL",
        "FN_GLOBAL_DEL",
        "BRANCH_DEL",
        "GLOBALS_POP_DEL",
        "NS_ALIAS_POP_DEL",
        "NS_ALIAS_SUB_DEL",
        "FLOOR_VARS_ALIAS",
        "FLOOR_LOCAL_DEC",
        "_neutered_gate",
        "CONDITIONAL_ONLY_SYM",
        "UNTRACKED_TABLE_LOOKUP",
        "GLOBALS_FN_ALIAS_DEL",
        "BOUND_POP_ALIAS_DEL",
        "DICT_POP_ALIAS_DEL",
        "FLOOR_DELATTR_ALIAS",
        "FLOOR_SETATTR_ALIAS",
        "CLS_NS_POP",
        "CLS_NS_ASSIGN",
        "FN_NS_POP",
        "COMP_NS_POP",
        "LAMBDA_NS_POP",
        "FLOOR_CLS_LOCALS_POP",
        "FLOOR_CLS_FALLBACK_ALIAS",
        "FLOOR_PARAM_DEFAULT",
        "FLOOR_KW_PARAM_DEFAULT",
        "FLOOR_CALLER_TAINTED",
        "FLOOR_CROSS_METHOD_DEL",
        "FLOOR_SELF_DICT_DEL",
        "FLOOR_EXT_INST_DEL",
        "FLOOR_PROP_ALIAS",
        "FLOOR_ALIASED_SELF_DEL",
    ):
        manifest = tmp_path / f"manifest_{sym}.tsv"
        manifest.write_text(f"src/class_and_exc_shim.py\t{sym}\tprobe {sym}\n", encoding="utf-8")
        res = _run_checker("--check", root=tmp_path, manifest=manifest)
        assert res.returncode == 1, f"expected {sym} in class_and_exc_shim.py to be rejected"
        assert "not operatively defined in src/class_and_exc_shim.py" in res.stderr

    for rel_mod, sym in (
        ("src/exec_alias_shim.py", "EXEC_ALIAS_DEL"),
        ("src/eval_alias_shim.py", "EVAL_ALIAS_DEL"),
    ):
        manifest_ev = tmp_path / f"manifest_{sym}.tsv"
        manifest_ev.write_text(f"{rel_mod}\t{sym}\tprobe {sym}\n", encoding="utf-8")
        res_ev = _run_checker("--check", root=tmp_path, manifest=manifest_ev)
        assert res_ev.returncode == 1, f"expected {sym} in {rel_mod} to be rejected"
        assert f"not operatively defined in {rel_mod}" in res_ev.stderr

    # Untainted sibling member on Holder remains operatively defined.
    manifest_clean = tmp_path / "manifest_clean.tsv"
    manifest_clean.write_text("src/class_and_exc_shim.py\tFLOOR_CLEAN\tclean sibling member\n", encoding="utf-8")
    res_clean = _run_checker("--check", root=tmp_path, manifest=manifest_clean)
    assert res_clean.returncode == 0, res_clean.stderr

    # Manifest-anchored multi-entry scalar policy table selection passes; unanchored fails.
    (src_dir / "policy_table.py").write_text(
        "LOW = 'low'\n"
        "HIGH = 'high'\n"
        "WEIGHTS = {LOW: 0.2, HIGH: 0.8}\n",
        encoding="utf-8",
    )
    (src_dir / "policy_consumer.py").write_text(
        "from src.policy_table import WEIGHTS, HIGH\n"
        "ADMISSION_FLOOR = WEIGHTS[HIGH]\n",
        encoding="utf-8",
    )
    manifest_unanchored = tmp_path / "manifest_unanchored_policy.tsv"
    manifest_unanchored.write_text(
        "src/policy_consumer.py\tADMISSION_FLOOR\tunanchored table lookup\n",
        encoding="utf-8",
    )
    res_unanchored = _run_checker("--check", root=tmp_path, manifest=manifest_unanchored)
    assert res_unanchored.returncode == 1

    manifest_anchored = tmp_path / "manifest_anchored_policy.tsv"
    manifest_anchored.write_text(
        "src/policy_table.py\tWEIGHTS\tanchored policy table\n"
        "src/policy_consumer.py\tADMISSION_FLOOR\tanchored table selector\n",
        encoding="utf-8",
    )
    res_anchored = _run_checker("--check", root=tmp_path, manifest=manifest_anchored)
    assert res_anchored.returncode == 0, res_anchored.stderr

    # Policy table whose key binding is reassigned after dict construction (or table mutated) must fail.
    (src_dir / "stale_key_table.py").write_text(
        "LOW = 'low'\n"
        "HIGH = 'high'\n"
        "WEIGHTS = {LOW: 0.2, HIGH: 0.8}\n"
        "HIGH = 'missing'\n",
        encoding="utf-8",
    )
    (src_dir / "stale_key_consumer.py").write_text(
        "from src.stale_key_table import WEIGHTS, HIGH\n"
        "STALE_ADMISSION_FLOOR = WEIGHTS[HIGH]\n",
        encoding="utf-8",
    )
    manifest_stale_key = tmp_path / "manifest_stale_key_policy.tsv"
    manifest_stale_key.write_text(
        "src/stale_key_table.py\tWEIGHTS\tanchored policy table with later key rebind\n"
        "src/stale_key_consumer.py\tSTALE_ADMISSION_FLOOR\tconsumer indexing stale key\n",
        encoding="utf-8",
    )
    res_stale_key = _run_checker("--check", root=tmp_path, manifest=manifest_stale_key)
    assert res_stale_key.returncode == 1
    assert "not operatively defined in src/stale_key_consumer.py" in res_stale_key.stderr

    (src_dir / "mutated_table.py").write_text(
        "LOW = 'low'\n"
        "HIGH = 'high'\n"
        "WEIGHTS = {LOW: 0.2, HIGH: 0.8}\n"
        "WEIGHTS.pop(HIGH)\n",
        encoding="utf-8",
    )
    (src_dir / "mutated_table_consumer.py").write_text(
        "from src.mutated_table import WEIGHTS, HIGH\n"
        "MUTATED_ADMISSION_FLOOR = WEIGHTS[HIGH]\n",
        encoding="utf-8",
    )
    manifest_mutated_table = tmp_path / "manifest_mutated_table_policy.tsv"
    manifest_mutated_table.write_text(
        "src/mutated_table.py\tWEIGHTS\tanchored policy table mutated after construction\n"
        "src/mutated_table_consumer.py\tMUTATED_ADMISSION_FLOOR\tconsumer indexing popped key\n",
        encoding="utf-8",
    )
    res_mutated_table = _run_checker("--check", root=tmp_path, manifest=manifest_mutated_table)
    assert res_mutated_table.returncode == 1
    assert "not operatively defined in src/mutated_table_consumer.py" in res_mutated_table.stderr

    (src_dir / "consumer_mutates_table.py").write_text(
        "from src.policy_table import WEIGHTS, HIGH\n"
        "_w_alias = WEIGHTS\n"
        "_w_alias.clear()\n"
        "CLEARED_ADMISSION_FLOOR = WEIGHTS[HIGH]\n",
        encoding="utf-8",
    )
    manifest_consumer_mut = tmp_path / "manifest_consumer_mut_policy.tsv"
    manifest_consumer_mut.write_text(
        "src/policy_table.py\tWEIGHTS\tanchored policy table\n"
        "src/consumer_mutates_table.py\tCLEARED_ADMISSION_FLOOR\tconsumer clears imported table\n",
        encoding="utf-8",
    )
    res_consumer_mut = _run_checker("--check", root=tmp_path, manifest=manifest_consumer_mut)
    assert res_consumer_mut.returncode == 1
    assert "not operatively defined in src/consumer_mutates_table.py" in res_consumer_mut.stderr


def test_diff_mode_flags_symbol_and_whole_file_touches(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)

    (tmp_path / "gates.py").write_text("FLOOR = 0.65\nUNRELATED = 1\n", encoding="utf-8")
    (tmp_path / "test_anti_gaming.py").write_text("def test_gate():\n    assert True\n", encoding="utf-8")
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text(
        "gates.py\tFLOOR\tadmission floor\n"
        "test_anti_gaming.py\t-\tanti-gaming test\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=tmp_path, check=True)

    # Touching UNRELATED in gates.py does not trigger FLOOR; touching whole-file test does.
    (tmp_path / "gates.py").write_text("FLOOR = 0.65\nUNRELATED = 2\n", encoding="utf-8")
    (tmp_path / "test_anti_gaming.py").write_text("def test_gate():\n    assert 1 == 1\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "unrelated + test"], cwd=tmp_path, check=True)

    res1 = _run_checker("--diff", "HEAD~1", root=tmp_path, manifest=manifest)
    assert res1.returncode == 0
    assert "gates.py\t" not in res1.stdout
    assert "test_anti_gaming.py\tanti-gaming test" in res1.stdout

    # Touching FLOOR triggers gates.py too.
    (tmp_path / "gates.py").write_text("FLOOR = 0.35\nUNRELATED = 2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "weaken floor"], cwd=tmp_path, check=True)

    res2 = _run_checker("--diff", "HEAD~1", root=tmp_path, manifest=manifest)
    assert res2.returncode == 0
    assert "gates.py\tadmission floor" in res2.stdout
