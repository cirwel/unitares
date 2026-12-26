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


def test_trailer_spacing_crlf_and_empty_values():
    fields = ["Model:gpt-x", "UNITARES agent: abc", "Co-authored-by:\tA", "Empty:"]
    assert archive.trailer_lines("s\r\n\r\n\r\n" + "\r\n".join(fields) + "\r\n \t\n") == fields


def test_metadata_reads_both_connections(monkeypatch):
    def page(nodes, cursor=None):
        return {"nodes": nodes, "pageInfo": {"endCursor": cursor, "hasNextPage": bool(cursor)}}

    def commit(oid, cursor=None):
        return {"commit": {"oid": oid, "message": "s\n\nModel:" + oid, "authors": page([], cursor)}}

    first = {"headRefOid": "abc", "commits": page([commit("a")], "next")}
    responses = iter([{"pullRequest": {"headRefOid": "abc", "commits": page([commit("b", "more")])}},
                      {"object": {"authors": page([{"email": "dev@example.invalid"}])}}])
    monkeypatch.setattr(archive, "_repository", lambda fields: next(responses))
    archive.complete_metadata(1, first)
    row = archive.row_for(1, "c" * 40, first, None)
    assert row["commit_trailers"] == ["Model:a", "Model:b"]
    assert row["author_emails"] == ["dev@example.invalid"]


def test_unavailable_diff(monkeypatch):
    for error in [OSError(), archive.subprocess.TimeoutExpired("gh", 180)]:
        def fail(*args, **kwargs):
            raise error
        monkeypatch.setattr(archive.subprocess, "run", fail)
        assert archive.fetch_diff(7) is None
