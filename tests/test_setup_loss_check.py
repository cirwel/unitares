"""The setup loss check: what passes, what fails, and that CI runs every setup."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("setup_loss_check", ROOT / "scripts/ci/setup_loss_check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

LOSSES = json.loads(check.LOSSES.read_text(encoding="utf-8"))
CORE = "a check-in is recorded"
OPTIONAL = "a check-in gets scores"


def test_a_loss_nobody_accepted_fails():
    assert check.judge("s", {OPTIONAL: "gone"}, {"s": {}}) == [f"s lost: {OPTIONAL} (gone)"]


def test_an_accepted_loss_passes():
    assert check.judge("s", {OPTIONAL: "gone", CORE: None}, {"s": {OPTIONAL: "why"}}) == []


def test_an_accepted_loss_that_works_fails():
    assert "has it after all" in check.judge("s", {OPTIONAL: None}, {"s": {OPTIONAL: "why"}})[0]


def test_an_ability_not_asked_for_is_not_judged():
    assert check.judge("s", {CORE: None}, {"s": {OPTIONAL: "why"}}) == []


@pytest.mark.parametrize("accepted, problem", [
    ({CORE: "why"}, "core ability cannot be an accepted loss"),
    ({OPTIONAL: " "}, "no reason given"),
    ({"no such ability": "why"}, "unknown ability"),
])
def test_a_bad_list_fails(accepted, problem):
    assert any(problem in line for line in check.judge("s", {}, {"s": accepted}))


def test_a_setup_that_is_not_listed_fails():
    assert check.judge("new", {}, {"s": {}})


@pytest.mark.parametrize("setup", LOSSES)
def test_the_real_list_is_sound(setup):
    assert check.judge(setup, {}, LOSSES) == []


def test_ability_names_are_unique():
    names = [name for name, *_ in check.ABILITIES]
    assert len(names) == len(set(names))


def test_ci_checks_every_listed_setup():
    matrix = (ROOT / ".github/workflows/minimal-core-matrix.yml").read_text()
    package = (ROOT / ".github/workflows/tests.yml").read_text()
    for setup in LOSSES:
        assert f"- config: {setup}\n" in matrix or f' {setup}"' in package, setup


def test_a_refusal_counts_as_a_failure(monkeypatch):
    server = check.Server("http://x", {"session_a": "s"})
    monkeypatch.setattr(server, "http", lambda *_: (200, {"result": {"refused": True}}))
    with pytest.raises(AssertionError):
        server.call("sync_state")


def test_a_server_that_answers_nothing_loses_everything(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(check.Server, "http", lambda *_: (404, "not found"))
    monkeypatch.setattr(check.sys, "argv", ["x", "--url", "http://x", "--setup", "full", "--state", str(tmp_path / "s")])
    monkeypatch.setattr(check.time, "sleep", lambda _: None)
    assert check.main() == 1
    assert "ok  " not in capsys.readouterr().out


@pytest.mark.parametrize("binding, matched", [
    ("registry", True), ("no_binding", False), ("audit_trail_fallback", False), ("missing_prediction", False), (None, False),
])
def test_only_a_real_match_counts_as_matched(monkeypatch, binding, matched):
    server = check.Server("http://x", {"session_a": "s"})
    monkeypatch.setattr(server, "call", lambda *_, **__: {"outcome_id": "o", "prediction_binding": binding})
    if matched:
        check.outcome_binds(server, "p")
    else:
        with pytest.raises(AssertionError):
            check.outcome_binds(server, "p")


@pytest.mark.parametrize("rows, right", [
    (["wanted"], True), (["wanted", "earlier-run"], True), (["earlier-run"], False), ([], False),
    (["wanted", "unrelated"], False),
])
def test_a_search_must_return_the_finding_and_leave_out_the_unrelated_one(monkeypatch, rows, right):
    server = check.Server("http://x", {"findings": ["wanted", "other", "unrelated"]})
    monkeypatch.setattr(server, "call", lambda *_, **__: {"discoveries": [{"discovery_id": row} for row in rows]})
    if right:
        check.found(server, 0, query="pool")
    else:
        with pytest.raises(AssertionError):
            check.found(server, 0, query="pool")


@pytest.mark.parametrize("author, right", [("a", True), ("b", False), (None, False)])
def test_a_finding_must_be_saved_under_the_agent_that_wrote_it(monkeypatch, author, right):
    server = check.Server("http://x", {"uuid_a": "a", "uuid_b": "b"})
    monkeypatch.setattr(server, "call", lambda *_, **__: {"discovery_id": "d", "discovery": {"agent_id": author}})
    if right:
        check.finding_saved(server)
    else:
        with pytest.raises(AssertionError):
            check.finding_saved(server)


def test_an_agent_without_an_identity_is_not_recognised(monkeypatch):
    server = check.Server("http://x", {"uuid_b": None, "session_b": None})
    monkeypatch.setattr(server, "call", lambda *_, **__: {})
    with pytest.raises(AssertionError):
        check.same_agent(server, "b")


def test_every_agent_needs_an_identity_and_a_session(monkeypatch):
    server = check.Server("http://x", {})
    replies = iter([{"uuid": "a", "client_session_id": "s"}, {}])
    monkeypatch.setattr(server, "call", lambda *_, **__: next(replies))
    with pytest.raises(AssertionError, match="agent b got no identity"):
        check.identity(server)


def test_no_prediction_to_carry_over_fails_even_where_the_loss_is_accepted(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(check, "ABILITIES", [(name, core, after, lambda _: None) for name, core, after, _ in check.ABILITIES])
    monkeypatch.setattr(check, "judge", lambda *_: [])
    monkeypatch.setattr(check.Server, "call", lambda *_, **__: {})
    monkeypatch.setattr(check.sys, "argv",
                        ["x", "--url", "http://x", "--setup", "minimal-core", "--state", str(tmp_path / "s")])
    assert check.main() == 1
    assert "no prediction to try after the restart" in capsys.readouterr().out


@pytest.mark.parametrize("before, after, counted", [(3, 5, True), (3, 3, False), (None, 2, True), (None, None, False)])
def test_only_links_made_by_this_run_count(monkeypatch, before, after, counted):
    server = check.Server("http://x", {"session_a": "s", "links_before": before})
    monkeypatch.setattr(server, "call", lambda *_, **__: {"total_edges": after})
    monkeypatch.setattr(check.time, "sleep", lambda _: None)
    if counted:
        check.link_count(server)
    else:
        with pytest.raises(AssertionError):
            check.link_count(server)
