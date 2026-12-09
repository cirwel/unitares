"""Unit tests for the mechanical PR-archive exporter (no network)."""
import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "cross_review_pr_archive",
    Path(__file__).resolve().parents[1] / "scripts" / "eval" / "cross_review_pr_archive.py",
)
archive = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(archive)


def test_trailer_lines_reads_only_a_pure_final_trailer_block():
    msg = "subject\n\nbody text\n\nModel: gpt-6.2-sol\nCo-authored-by: A <a@example.com>\n"
    assert archive.trailer_lines(msg) == ["Model: gpt-6.2-sol", "Co-authored-by: A <a@example.com>"]
    assert archive.trailer_lines("subject\n\nNot: a trailer block\nbecause this line is prose\n") == []
    assert archive.trailer_lines("subject only") == []


def test_row_for_matches_the_section_12_field_set():
    node = {"title": "t", "body": "b", "headRefName": "codex/x", "headRefOid": "a" * 40,
            "baseRefOid": "b" * 40, "author": {"login": "someone"},
            "commits": {"nodes": [{"commit": {"message": "s\n\nModel: m", "authors": {"nodes": [
                {"email": "e@example.com", "user": {"login": "someone"}}]}}}]}}
    row = archive.row_for(7, "c" * 40, node, "patches/7.diff")
    from scripts.eval.cross_review_study import screening
    assert set(row) == set(screening.ARCHIVE_FIELDS)
    assert row["commit_trailers"] == ["Model: m"] and row["author_emails"] == ["e@example.com"]
