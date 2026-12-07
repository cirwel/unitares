"""docs/STOP_PATHS.md stays tied to the code it describes.

Every symbol a record names must import, so a rename or removal fails here
until src/stop_paths.py is updated. The generated table must match the
records, so an edit to one without the other fails too.
"""

from __future__ import annotations

import importlib
import importlib.util
import re
from pathlib import Path

import pytest

from src.stop_paths import STOP_PATHS

REPO = Path(__file__).resolve().parents[1]

_ALL_SYMBOLS = sorted({symbol for path in STOP_PATHS for symbol in path.symbols})


def _load_catalog():
    spec = importlib.util.spec_from_file_location(
        "stop_paths_catalog", REPO / "scripts" / "dev" / "stop_paths_catalog.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("symbol", _ALL_SYMBOLS)
def test_every_named_symbol_exists(symbol):
    module_name, _, attr_path = symbol.partition(":")
    assert attr_path, f"{symbol!r} must be module:attribute"
    obj = importlib.import_module(module_name)
    for part in attr_path.split("."):
        assert hasattr(obj, part), f"{symbol}: {part!r} not found"
        obj = getattr(obj, part)


def test_records_are_complete_and_unique():
    names = [path.name for path in STOP_PATHS]
    assert len(names) == len(set(names))
    for path in STOP_PATHS:
        for field in ("trigger", "stops", "under_observe", "under_enforce", "way_out"):
            assert getattr(path, field).strip(), f"{path.name}: empty {field}"
        assert path.symbols, f"{path.name}: names no code"


def test_records_use_no_em_dashes():
    for path in STOP_PATHS:
        for value in (path.name, path.trigger, path.stops, path.under_observe,
                      path.under_enforce, path.way_out):
            assert "\u2014" not in value, path.name


def test_generated_table_is_fresh():
    catalog = _load_catalog()
    current = (REPO / "docs" / "STOP_PATHS.md").read_text(encoding="utf-8")
    assert current == catalog.render(), (
        "docs/STOP_PATHS.md is stale: run python3 scripts/dev/stop_paths_catalog.py"
    )


def test_render_escapes_pipes_and_newlines():
    catalog = _load_catalog()
    from src.stop_paths import StopPath

    row = catalog._row(StopPath(
        name="x", trigger="a | b\nc", stops="s", under_observe="o",
        under_enforce="e", way_out="w", symbols=("m:f",),
    ))
    assert "\n" not in row
    assert "a \\| b c" in row


def test_loop_cooldown_row_matches_observe_admission():
    """The row #3436 changed: advisory under observe, refusal under enforce."""
    row = next(path for path in STOP_PATHS if path.name == "Loop cooldown")
    assert "Advice only" in row.under_observe
    assert "refused" in row.under_enforce


def test_row_cross_references_name_real_rows():
    """A row points at another by name ("see the X row"), never by position,
    and the name it gives must be a real row."""
    names = {path.name for path in STOP_PATHS}
    for path in STOP_PATHS:
        text = " ".join((path.trigger, path.stops, path.under_observe,
                         path.under_enforce, path.way_out))
        assert not re.search(r"\((?:next|previous|above|below) row\)", text), path.name
        for ref in re.findall(r"see the (.+?) row\b", text):
            assert ref in names, (path.name, ref)
