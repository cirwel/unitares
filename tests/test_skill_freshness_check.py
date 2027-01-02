"""The skill freshness checker compares cited sources to recorded content digests.

File mtime, the previous signal, is rewritten by every checkout, clone, rsync
and worktree, so CI could only run the calendar-age check and a skill whose
cited sources had moved on stayed green until its age window ran out. Commit
dates do not work either: the repository squash-merges, which stamps a change
with its merge time rather than the day it was verified against. These tests
run the checker the way CI does, as a subprocess against a throwaway layout.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECKER = REPO_ROOT / "scripts/client/_check_freshness.py"


def _agent_marker_names() -> list[str]:
    spec = importlib.util.spec_from_file_location("_check_freshness", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [name for name, _ in module.AGENT_ENV_MARKERS]


# The suite itself runs inside agent harnesses and on CI (CI=true), so every
# run starts from an environment without these; a test sets one to mean it.
AGENT_MARKERS = _agent_marker_names()


def _day(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()[:16]


class Layout:
    """<projects>/unitares holds both the skill and its cited source."""

    def __init__(self, projects: Path):
        self.projects = projects
        self.repo = projects / "unitares"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "skills" / "demo").mkdir(parents=True)

    @property
    def skill_file(self) -> Path:
        return self.repo / "skills" / "demo" / "SKILL.md"

    def skill(self, last_verified: str, *, digest: str | None, freshness_days: int = 14,
              source: str = "unitares/src/thing.py") -> None:
        digests = f'source_digests:\n  {source}: "{digest}"\n' if digest else ""
        self.skill_file.write_text(textwrap.dedent(f'''\
            ---
            name: demo
            description: >
              Two-line folded description that a stamp
              must leave exactly as it found it.
            last_verified: "{last_verified}"
            freshness_days: {freshness_days}
            source_files:
              # a comment inside the list survives too
              - {source}
            ''') + digests + "---\n# Demo\n")

    def source(self, content: str) -> None:
        (self.repo / "src" / "thing.py").write_text(content)

    def run(self, *args: str, stdin=subprocess.DEVNULL,
            **env: str | None) -> subprocess.CompletedProcess:
        """Runs without a terminal, as CI and agent shells do, with a named
        verifier so a stamp is accepted and no agent-harness marker set; pass
        SKILL_ATTESTATION_VERIFIER=None to unset it, stdin= a terminal to run
        as a person would, and a marker (CLAUDECODE="1") to run as a harness."""
        inherited = {key: value for key, value in os.environ.items()
                     if key not in AGENT_MARKERS}
        merged = {**inherited, "SKILL_FRESHNESS_FLOOR_DAYS": "30",
                  "SKILL_ATTESTATION_VERIFIER": "test", **env}
        return subprocess.run(
            [sys.executable, str(CHECKER), str(self.repo), str(self.projects), *args],
            capture_output=True, text=True, stdin=stdin,
            env={key: value for key, value in merged.items() if value is not None},
        )


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    return Layout(tmp_path)


def test_a_source_matching_its_digest_is_fresh_whatever_its_mtime(layout: Layout):
    """The file was written seconds ago; its content is what was verified."""
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=_digest("x = 1\n"))
    result = layout.run()
    assert result.returncode == 0, result.stdout
    assert "FRESH" in result.stdout


def test_a_source_whose_content_changed_is_stale_and_named(layout: Layout):
    layout.source("x = 2\n")
    layout.skill(last_verified=_day(1), digest=_digest("x = 1\n"))
    result = layout.run()
    assert result.returncode == 1
    assert "STALE" in result.stdout
    assert "unitares/src/thing.py changed since" in result.stdout
    assert "--stamp demo" in result.stdout
    # The hint an agent copies names the verifier, or its stamp is refused.
    assert 'SKILL_ATTESTATION_VERIFIER="' in result.stdout


def test_stale_names_every_drifting_source_not_only_the_first(layout: Layout):
    # Until 2026-09-25 the report stopped at the first drift, which on #2430
    # named a file master changed rather than one the branch did.
    (layout.repo / "src" / "other.py").write_text("y = 2\n")
    layout.source("x = 2\n")
    layout.skill_file.write_text(textwrap.dedent(f'''\
        ---
        name: demo
        last_verified: "{_day(1)}"
        freshness_days: 14
        source_files:
          - unitares/src/thing.py
          - unitares/src/other.py
        source_digests:
          unitares/src/thing.py: "{_digest("x = 1\n")}"
          unitares/src/other.py: "{_digest("y = 1\n")}"
        ---
        # Demo
        '''))
    result = layout.run()
    assert result.returncode == 1
    assert result.stdout.count("STALE") == 2, result.stdout
    assert "unitares/src/thing.py changed since" in result.stdout
    assert "unitares/src/other.py changed since" in result.stdout
    assert "re-check the claims that cite them" in result.stdout


def test_a_cited_source_without_a_digest_is_stale(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    result = layout.run()
    assert result.returncode == 1
    assert "has no recorded digest" in result.stdout


def test_an_absent_source_is_reported_not_guessed(layout: Layout):
    """A source in another repository is skipped and counted, as in the plugin mirror."""
    layout.skill(last_verified=_day(1), digest=None, source="elsewhere/src/bot.py")
    result = layout.run()
    assert result.returncode == 0, result.stdout
    assert "1 cited source(s) absent from this checkout" in result.stdout


def _attestations(layout: "Layout") -> list:
    adir = layout.repo / "skills" / ".attestations" / "demo"
    return sorted(adir.glob("*.json")) if adir.is_dir() else []


def test_stamp_writes_a_new_attestation_and_never_touches_skill_md(layout: Layout):
    layout.source("x = 2\n")
    layout.skill(last_verified=_day(10), digest=_digest("x = 1\n"))
    before = layout.skill_file.read_bytes()

    result = layout.run("--stamp", "demo")
    assert result.returncode == 0, result.stdout
    assert layout.skill_file.read_bytes() == before

    [path] = _attestations(layout)
    record = json.loads(path.read_text())
    assert record["schema"] == "unitares.skill_attestation.v1"
    assert record["skill"] == "demo"
    assert record["verified_date"] == _day(0)
    assert record["source_digests"] == {"unitares/src/thing.py": _digest("x = 2\n")}
    assert layout.run().returncode == 0


# Who re-checked the skill. Agents on the operator's machine commit under the
# operator's git identity, so a git user.name fallback without a terminal
# recorded agent stamps as the operator's own re-check.

def _git_user(layout: Layout, name: str) -> None:
    """A repository whose git user.name the old fallback would have recorded."""
    subprocess.run(["git", "init", "-q", str(layout.repo)], check=True)
    subprocess.run(["git", "-C", str(layout.repo), "config", "user.name", name], check=True)


def _stamp_at_a_terminal(layout: Layout, **env: str | None) -> subprocess.CompletedProcess:
    pty = pytest.importorskip("pty")
    leader, follower = pty.openpty()
    try:
        return layout.run("--stamp", "demo", stdin=follower, **env)
    finally:
        os.close(follower)
        os.close(leader)


def test_a_stamp_records_the_verifier_the_variable_names(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    _git_user(layout, "Operator Name")
    result = layout.run("--stamp", "demo",
                        SKILL_ATTESTATION_VERIFIER="  Agent (re-checked demo claims)  ")
    assert result.returncode == 0, result.stdout + result.stderr
    [path] = _attestations(layout)
    assert json.loads(path.read_text())["verifier"] == "Agent (re-checked demo claims)"


@pytest.mark.parametrize("unset", [None, "", "   "])
def test_a_stamp_without_a_verifier_or_a_terminal_is_refused(layout: Layout, unset):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    _git_user(layout, "Operator Name")
    before = layout.skill_file.read_bytes()

    result = layout.run("--stamp", "demo", SKILL_ATTESTATION_VERIFIER=unset)

    assert result.returncode == 2, result.stdout + result.stderr
    assert _attestations(layout) == []
    assert not (layout.repo / "skills" / ".attestations").exists()
    assert layout.skill_file.read_bytes() == before
    assert "REFUSED" in result.stderr
    assert "SKILL_ATTESTATION_VERIFIER=" in result.stderr      # how to set it
    assert "--stamp demo" in result.stderr                      # the command to re-run
    assert "stdin is not a terminal" in result.stderr           # why it is not a person
    assert "Operator Name" not in result.stdout + result.stderr


def test_a_refused_stamp_writes_no_skill_of_several(layout: Layout):
    # Refused before any skill is touched, so a partial run leaves nothing
    # half-attested with the wrong name.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    result = layout.run("--stamp", "demo", "absent-skill", SKILL_ATTESTATION_VERIFIER=None)
    assert result.returncode == 2
    assert not (layout.repo / "skills" / ".attestations").exists()
    assert "--stamp demo absent-skill" in result.stderr


def test_a_person_at_a_terminal_falls_back_to_the_git_user(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    _git_user(layout, "Operator Name")

    result = _stamp_at_a_terminal(layout, SKILL_ATTESTATION_VERIFIER=None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verifier: Operator Name (git user.name" in result.stdout
    [first] = _attestations(layout)
    assert json.loads(first.read_text())["verifier"] == "Operator Name"

    # At a terminal too, the variable names the verifier when set.
    result = _stamp_at_a_terminal(layout, SKILL_ATTESTATION_VERIFIER="Someone else")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "git user.name" not in result.stdout
    newest = _attestations(layout)[-1]
    assert json.loads(newest.read_text())["verifier"] == "Someone else"


def test_a_terminal_stamp_with_no_git_user_is_refused(layout: Layout, tmp_path: Path):
    # Before this, the record said `"verifier": "unknown"`, naming nobody.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    subprocess.run(["git", "init", "-q", str(layout.repo)], check=True)
    no_config = tmp_path / "empty-gitconfig"
    no_config.write_text("")
    result = _stamp_at_a_terminal(layout, SKILL_ATTESTATION_VERIFIER=None,
                                  GIT_CONFIG_GLOBAL=str(no_config), GIT_CONFIG_NOSYSTEM="1")
    assert result.returncode == 2, result.stdout + result.stderr
    assert not (layout.repo / "skills" / ".attestations").exists()
    assert "git user.name is not set" in result.stderr
    assert "SKILL_ATTESTATION_VERIFIER=" in result.stderr


# A terminal on stdin is not a person when a harness gave the agent's command
# a pseudo-terminal (Codex exec_command with tty, Hermes' terminal tool with
# pty). Until 2026-09-27 such a stamp still recorded the git user. Each value
# below is one a harness was seen setting on the operator's machine.
@pytest.mark.parametrize("marker, value", [
    ("CLAUDECODE", "1"),
    ("AI_AGENT", "claude-code_2-1-283_agent"),
    ("AI_AGENT", "hermes-agent"),
    ("CODEX_THREAD_ID", "019db8d2-da62-7bf2-8a80-efd3516f2979"),
    ("CODEX_CI", "1"),
    ("CI", "true"),
])
def test_an_agent_harness_at_a_terminal_is_refused(layout: Layout, marker, value):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    _git_user(layout, "Operator Name")
    before = layout.skill_file.read_bytes()

    result = _stamp_at_a_terminal(layout, SKILL_ATTESTATION_VERIFIER=None, **{marker: value})

    assert result.returncode == 2, result.stdout + result.stderr
    assert not (layout.repo / "skills" / ".attestations").exists()
    assert layout.skill_file.read_bytes() == before
    assert "REFUSED" in result.stderr
    assert f"{marker} is set" in result.stderr                  # why it is not a person
    assert "stdin is not a terminal" not in result.stderr       # it was one
    assert "SKILL_ATTESTATION_VERIFIER=" in result.stderr
    assert "--stamp demo" in result.stderr
    assert "Operator Name" not in result.stdout + result.stderr


def test_a_harness_without_a_terminal_names_both_reasons(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    _git_user(layout, "Operator Name")
    result = layout.run("--stamp", "demo", SKILL_ATTESTATION_VERIFIER=None, CLAUDECODE="1")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "CLAUDECODE is set (Claude Code sets it" in result.stderr
    assert "stdin is not a terminal" in result.stderr


def test_a_harness_that_names_its_verifier_stamps_at_a_terminal(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    _git_user(layout, "Operator Name")
    result = _stamp_at_a_terminal(layout, CODEX_THREAD_ID="019db8d2",
                                  SKILL_ATTESTATION_VERIFIER="Codex (re-checked demo)")
    assert result.returncode == 0, result.stdout + result.stderr
    [path] = _attestations(layout)
    assert json.loads(path.read_text())["verifier"] == "Codex (re-checked demo)"


@pytest.mark.parametrize("value", ["", "0", "false", "FALSE", "  "])
def test_a_marker_switched_off_keeps_the_terminal_fallback(layout: Layout, value):
    # `CI=false` is how a person turns CI behaviour off in their own terminal.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    _git_user(layout, "Operator Name")
    result = _stamp_at_a_terminal(layout, SKILL_ATTESTATION_VERIFIER=None, CI=value)
    assert result.returncode == 0, result.stdout + result.stderr
    [path] = _attestations(layout)
    assert json.loads(path.read_text())["verifier"] == "Operator Name"


def test_only_the_stamp_needs_a_verifier(layout: Layout):
    # The check CI runs, and the release-cut prune, record no verifier and
    # run without a terminal, so the refusal must not reach them.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    layout.run("--stamp", "demo")
    check = layout.run(SKILL_ATTESTATION_VERIFIER=None, CI="true")
    assert check.returncode == 0, check.stdout + check.stderr
    prune = layout.run("--prune", "3", SKILL_ATTESTATION_VERIFIER=None, CI="true")
    assert prune.returncode == 0, prune.stdout + prune.stderr


def test_two_stamps_write_two_distinct_files(layout: Layout):
    # Distinct names are what keep concurrent pull requests from conflicting.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    layout.run("--stamp", "demo")
    layout.run("--stamp", "demo")
    paths = _attestations(layout)
    assert len(paths) == 2 and paths[0].name != paths[1].name


def test_same_second_stamps_sort_in_the_order_they_were_made(layout: Layout):
    # Names lead with a microsecond UTC timestamp, so the lexically last file
    # is the newest even for stamps inside one second; the random suffix must
    # never decide which record wins.
    import re
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    for content in ("x = 1\n", "x = 2\n", "x = 3\n"):
        layout.source(content)
        layout.run("--stamp", "demo")
    paths = _attestations(layout)
    assert all(re.fullmatch(r"\d{8}T\d{12}Z-[0-9a-f]{8}\.json", p.name) for p in paths)
    newest = json.loads(paths[-1].read_text())
    assert newest["source_digests"] == {"unitares/src/thing.py": _digest("x = 3\n")}
    assert layout.run().returncode == 0


def test_a_new_stamp_records_changed_content(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    assert layout.run().returncode == 1          # no record of this content
    layout.run("--stamp", "demo")
    assert layout.run().returncode == 0          # now there is one


_CURRENT = object()


def _attest(layout: "Layout", stem: str, verified_date: str, digests: dict,
            skill_digest=_CURRENT) -> None:
    """Write an attestation by hand, as a merged branch would have left it.

    By default it certifies the skill text currently on disk; pass a digest
    for other text, or None for a record older than `skill_digest`."""
    if skill_digest is _CURRENT:
        skill_digest = hashlib.sha256(layout.skill_file.read_bytes()).hexdigest()[:16]
    adir = layout.repo / "skills" / ".attestations" / "demo"
    adir.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": "unitares.skill_attestation.v1", "skill": "demo",
        "verified_at": f"{verified_date}T00:00:00Z", "verified_date": verified_date,
        "verifier": "test", "source_digests": digests,
    }
    if skill_digest is not None:
        record["skill_digest"] = skill_digest
    (adir / f"{stem}.json").write_text(json.dumps(record))


def test_a_newer_attestation_with_an_old_digest_does_not_mask_a_matching_one(layout: Layout):
    # The 2026-09-24 unitares-governance case. Master verified the skill against
    # the changed source (x = 2). A branch cut before that change stamped the
    # skill later, recording the OLD digest (x = 1) for a source it never
    # touched, and merged after. Its attestation sorts newest; the older one
    # still records exactly the current content, so the skill is fresh.
    layout.source("x = 2\n")
    layout.skill(last_verified=_day(20), digest=None)
    src = "unitares/src/thing.py"
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(2), {src: _digest("x = 2\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(1), {src: _digest("x = 1\n")})
    result = layout.run()
    assert result.returncode == 0, result.stdout
    assert "FRESH" in result.stdout
    # The age still comes from the newest verified date on record.
    assert "verified 1 days ago" in result.stdout


def test_an_older_attestation_for_different_skill_text_does_not_vouch(layout: Layout):
    # Skill v1 was stamped against source X, v2 against Y, and the source then
    # reverted to X. v2 was never reviewed against X, so X is not fresh for it.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    v1 = hashlib.sha256(layout.skill_file.read_bytes()).hexdigest()[:16]
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(3), {src: _digest("x = 1\n")},
            skill_digest=v1)
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(2), {src: _digest("x = 2\n")})
    result = layout.run()
    assert result.returncode == 1, result.stdout
    assert "no attestation records its current content" in result.stdout


def test_an_older_attestation_without_a_skill_digest_vouches_only_as_newest(layout: Layout):
    # Records written before `skill_digest` existed cannot say which skill text
    # they certified, so they keep the old newest-only behaviour.
    src = "unitares/src/thing.py"
    layout.source("x = 2\n")
    layout.skill(last_verified=_day(20), digest=None)
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(2), {src: _digest("x = 2\n")},
            skill_digest=None)
    assert layout.run().returncode == 0                  # newest: still the record
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(1), {src: _digest("x = 1\n")},
            skill_digest=None)
    assert layout.run().returncode == 1                  # older and unscoped: no vouching


def test_a_newest_attestation_for_other_skill_text_does_not_vouch(layout: Layout):
    # Concurrent branches: one stamped v1 (its file sorts newest), the other
    # edited the skill to v2 and stamped that. v2 is the text on disk, so only
    # the v2 record vouches; v1's source digest does not.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    v1 = hashlib.sha256(layout.skill_file.read_bytes()).hexdigest()[:16]
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(2), {src: _digest("x = 2\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(1), {src: _digest("x = 1\n")},
            skill_digest=v1)
    result = layout.run()
    assert result.returncode == 1, result.stdout
    layout.source("x = 2\n")
    assert layout.run().returncode == 0


def test_an_uncertified_skill_edit_falls_back_to_the_newest_record(layout: Layout):
    # Editing SKILL.md without re-stamping keeps the pre-existing behaviour:
    # the newest attestation's digests still vouch.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(1), {src: _digest("x = 1\n")})
    layout.skill_file.write_text(layout.skill_file.read_text() + "unstamped edit\n")
    assert layout.run().returncode == 0


def test_a_newer_stamp_of_other_skill_text_does_not_reset_aging(layout: Layout):
    # The current text was last certified 45 days ago. A stale branch then
    # stamped DIFFERENT skill text yesterday. Nobody re-verified the text on
    # disk, so it is still 45 days old and AGING.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(60), digest=None, freshness_days=14)
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(45), {src: _digest("x = 1\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(1), {src: _digest("x = 1\n")},
            skill_digest="0123456789abcdef")
    result = layout.run()
    assert result.returncode == 1, result.stdout
    assert "AGING" in result.stdout
    assert "verified 45 days ago" in result.stdout


def _newest_record(layout: "Layout") -> dict:
    return json.loads(_attestations(layout)[-1].read_text())


def test_a_stamp_records_the_change_it_re_checked(layout: Layout):
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    assert "superseded_digests" not in _newest_record(layout)     # nothing changed
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    assert _newest_record(layout)["superseded_digests"] == {src: [_digest("x = 1\n")]}
    layout.run("--stamp", "demo")
    assert "superseded_digests" not in _newest_record(layout)     # same content again


def test_a_base_merge_that_changed_a_source_master_re_verified_stays_fresh(layout: Layout):
    # The 2026-09-25 #2430 case. A branch edited the skill (v2) and stamped it
    # against x = 1. Master changed the source to x = 2 and re-stamped its own
    # text (v1) across that change. After merging master, v2 is on disk with
    # x = 2: nobody paired the two, but each change was re-checked.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")                    # master: v1 at x = 1
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")                    # master: v1 across x = 1 -> 2
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {src: _digest("x = 1\n")})
    result = layout.run()
    assert result.returncode == 0, result.stdout
    assert f"re-verified since for another version of this text: {src}" in result.stdout
    assert "verified 3 days ago" in result.stdout    # v2's own date, not master's


def test_a_transition_does_not_vouch_for_content_nobody_recorded(layout: Layout):
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {src: _digest("x = 1\n")})
    layout.source("x = 3\n")                        # the branch's own, unstamped change
    result = layout.run()
    assert result.returncode == 1, result.stdout
    assert "no attestation records its current content" in result.stdout


def test_a_revert_is_not_carried_forward(layout: Layout):
    # v2 was verified at 2 BEFORE v1 was re-checked across 1 -> 2, so that
    # re-check is eligible for v2. The source then reverts to 1. A transition
    # runs one way: nothing carries v2 from 2 back to 1.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    v1_text = layout.skill_file.read_text()
    layout.skill_file.write_text(v1_text + "v2 prose\n")
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {src: _digest("x = 2\n")})
    layout.skill_file.write_text(v1_text)
    layout.run("--stamp", "demo")                    # v1 at 1
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")                    # v1 across 1 -> 2
    assert _newest_record(layout)["superseded_digests"] == {src: [_digest("x = 1\n")]}
    layout.skill_file.write_text(v1_text + "v2 prose\n")
    layout.source("x = 1\n")
    result = layout.run()
    assert result.returncode == 1, result.stdout


def test_prune_keeps_the_record_that_carries_a_source_forward(layout: Layout):
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    carrier = _attestations(layout)[-1]
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {src: _digest("x = 1\n")})
    _attest(layout, "20991231T000000000000Z-ffffffff", _day(1), {src: _digest("x = 2\n")},
            skill_digest="0123456789abcdef")         # newest, other text, no transition
    assert layout.run().returncode == 0
    result = layout.run("--prune", "1")
    assert result.returncode == 0
    assert carrier in _attestations(layout)
    # v2's own record vouches; the carrier certified v1 and is counted apart.
    assert "kept 1 older record(s) that still vouch for the current text" in result.stdout
    assert "kept 1 record(s) whose re-check carries a source to its current content" in result.stdout
    assert layout.run().returncode == 0


def test_a_prune_on_master_keeps_the_carrier_an_open_branch_needs(layout: Layout):
    # Master re-checks v1 across 1 -> 2, then re-stamps v1 with no source
    # change (the answer to AGING). Its own text no longer needs the carrier,
    # but a branch holding v2, certified at 1 before the re-check, still does.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    carrier = _attestations(layout)[-1]
    layout.run("--stamp", "demo")
    assert layout.run("--prune", "1").returncode == 0
    assert carrier in _attestations(layout)
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")    # the branch
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {src: _digest("x = 1\n")})
    assert layout.run().returncode == 0


def test_prune_drops_a_carrier_older_than_the_aging_window(layout: Layout):
    # A carrier helps only a text certified before it, and a text certified
    # that long ago reads AGING anyway, so history this old goes.
    src = "unitares/src/thing.py"
    layout.source("x = 2\n")
    layout.skill(last_verified=_day(60), digest=None)
    adir = layout.repo / "skills" / ".attestations" / "demo"
    adir.mkdir(parents=True)
    (adir / "20200101T000000000000Z-aaaaaaaa.json").write_text(json.dumps({
        "schema": "unitares.skill_attestation.v1", "skill": "demo",
        "verified_at": f"{_day(45)}T00:00:00Z", "verified_date": _day(45), "verifier": "test",
        "source_digests": {src: _digest("x = 2\n")}, "skill_digest": "0123456789abcdef",
        "superseded_digests": {src: [_digest("x = 1\n")]}}))
    _attest(layout, "20991231T000000000000Z-ffffffff", _day(1), {src: _digest("x = 2\n")})
    assert layout.run("--prune", "1").returncode == 0
    assert [p.name for p in _attestations(layout)] == ["20991231T000000000000Z-ffffffff.json"]


def test_prune_survives_unreadable_frontmatter(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.run("--stamp", "demo")
    layout.skill_file.write_text(layout.skill_file.read_text().replace(
        "freshness_days: 14", "freshness_days: abc"))
    result = layout.run("--prune", "1")
    assert result.returncode == 0, result.stderr
    assert len(_attestations(layout)) == 1


def test_a_branch_stamped_after_masters_re_check_still_re_stamps(layout: Layout):
    # The limit of ordering by stamp time: v2 stamped at 1 AFTER master's
    # 1 -> 2 re-check is, in the records, the same as a revert followed by an
    # unstamped re-land, so it fails closed and the branch re-stamps.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20991231T000000000000Z-bbbbbbbb", _day(0), {src: _digest("x = 1\n")})
    assert layout.run().returncode == 1


def test_a_later_stamp_records_only_the_change_it_re_checked(layout: Layout):
    # v2 stamped at 1 after master's 1 -> 2 re-check stays STALE on 2. Master
    # then moves to 3 and re-stamps v1: it moved on from 2, not from 1, so v2
    # is still not carried past the 1 -> 2 re-check that predates it.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    layout.source("x = 3\n")
    before = set(_attestations(layout))
    layout.run("--stamp", "demo")                    # master, before the merge
    [stamp] = set(_attestations(layout)) - before
    assert json.loads(stamp.read_text())["superseded_digests"] == {src: [_digest("x = 2\n")]}
    # The merge brings the branch's v2 and its stamp at 1, made after master's
    # 1 -> 2 re-check but before master's 2 -> 3 one.
    stamp.rename(stamp.parent / "20991231T000000000000Z-cccccccc.json")
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20991230T000000000000Z-bbbbbbbb", _day(0), {src: _digest("x = 1\n")})
    assert layout.run().returncode == 1


def test_a_stamp_of_rewritten_text_records_no_transition(layout: Layout):
    # Master changed the source AND rewrote the skill to match: its re-check
    # found v1's wording wrong. Restoring v1 (a doc-only revert, or a merge
    # taking one side of SKILL.md whole) must not ride that stamp to FRESH.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    v1_text = layout.skill_file.read_text()
    layout.source("x = 2\n")
    layout.skill_file.write_text(v1_text + "rewritten for x = 2\n")
    layout.run("--stamp", "demo")
    assert "superseded_digests" not in _newest_record(layout)
    layout.skill_file.write_text(v1_text)
    assert layout.run().returncode == 1


def test_a_re_stamp_at_content_already_accepted_records_no_transition(layout: Layout):
    # v1 is certified at 1 and at 2; the source reverts to 1, which v1 still
    # accepts, and v1 is re-stamped for AGING. That checked no change, so it
    # must not write a 2 -> 1 edge carrying v2 (certified at 2 only) onto 1.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    v1_text = layout.skill_file.read_text()
    layout.skill_file.write_text(v1_text + "v2 prose\n")
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {src: _digest("x = 2\n")})
    layout.skill_file.write_text(v1_text)
    layout.source("x = 1\n")
    assert layout.run().returncode == 0
    before = set(_attestations(layout))
    layout.run("--stamp", "demo")
    [stamp] = set(_attestations(layout)) - before
    assert "superseded_digests" not in json.loads(stamp.read_text())
    layout.skill_file.write_text(v1_text + "v2 prose\n")
    assert layout.run().returncode == 1


def test_a_stamp_after_editing_back_to_older_certified_text_records_no_transition(layout: Layout):
    # v1 and then v2 were certified at 1. At 2 the verifier finds v2 wrong and
    # restores v1, which was certified once. That is still an edit in this
    # re-check, so it records no transition that would carry v2 to 2.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    v1_text = layout.skill_file.read_text()
    layout.skill_file.write_text(v1_text + "v2 prose\n")
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.skill_file.write_text(v1_text)
    layout.run("--stamp", "demo")
    assert "superseded_digests" not in _newest_record(layout)
    layout.skill_file.write_text(v1_text + "v2 prose\n")
    assert layout.run().returncode == 1


def test_a_transition_recorded_before_the_current_text_was_verified_does_not_carry(layout: Layout):
    # v1 was re-checked across 1 -> 2, the source reverted, a branch edited
    # the skill (v2) and stamped it at 1, then re-landed 2 without stamping.
    # The only 1 -> 2 re-check predates v2, so it says nothing about v2.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    layout.source("x = 1\n")
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    result = layout.run()
    assert result.returncode == 1, result.stdout
    assert "STALE" in result.stdout


def test_prune_keeps_the_carrier_of_a_source_absent_where_it_runs(layout: Layout):
    ext = "elsewhere/src/bot.py"
    bot = layout.projects / "elsewhere" / "src" / "bot.py"
    bot.parent.mkdir(parents=True)
    bot.write_text("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None, source=ext)
    layout.run("--stamp", "demo")
    bot.write_text("x = 2\n")
    layout.run("--stamp", "demo")
    carrier = _attestations(layout)[-1]
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {ext: _digest("x = 1\n")})
    _attest(layout, "20991231T000000000000Z-ffffffff", _day(1), {ext: _digest("x = 2\n")},
            skill_digest="0123456789abcdef")         # newest, other text, no transition
    assert layout.run().returncode == 0
    elsewhere = layout.projects / "empty-projects"
    elsewhere.mkdir()
    pruned = subprocess.run(
        [sys.executable, str(CHECKER), str(layout.repo), str(elsewhere), "--prune", "1"],
        capture_output=True, text=True)
    assert pruned.returncode == 0, pruned.stderr
    assert carrier in _attestations(layout)
    assert layout.run().returncode == 0


def test_a_malformed_transition_field_is_ignored_by_check_and_prune(layout: Layout):
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    layout.run("--stamp", "demo")
    layout.source("x = 2\n")
    layout.run("--stamp", "demo")
    layout.skill_file.write_text(layout.skill_file.read_text() + "v2 prose\n")
    _attest(layout, "20200101T000000000000Z-bbbbbbbb", _day(3), {src: _digest("x = 1\n")})
    adir = layout.repo / "skills" / ".attestations" / "demo"
    (adir / "20991231T000000000000Z-ffffffff.json").write_text(json.dumps({
        "schema": "unitares.skill_attestation.v1", "skill": "demo",
        "verified_at": f"{_day(1)}T00:00:00Z", "verified_date": _day(1), "verifier": "test",
        "source_digests": {src: _digest("x = 2\n")}, "skill_digest": "0123456789abcdef",
        "superseded_digests": ["not", "a", "map"]}))
    assert layout.run().returncode == 0
    result = layout.run("--prune", "1")
    assert result.returncode == 0, result.stderr
    assert layout.run().returncode == 0


def test_stamp_records_the_skill_text_it_certified(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    assert layout.run("--stamp", "demo").returncode == 0
    [path] = _attestations(layout)
    record = json.loads(path.read_text())
    assert record["skill_digest"] == hashlib.sha256(layout.skill_file.read_bytes()).hexdigest()[:16]


def test_a_source_whose_digest_is_in_no_attestation_is_stale(layout: Layout):
    layout.source("x = 3\n")
    layout.skill(last_verified=_day(20), digest=_digest("x = 0\n"))
    src = "unitares/src/thing.py"
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(2), {src: _digest("x = 1\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(1), {src: _digest("x = 2\n")})
    result = layout.run()
    assert result.returncode == 1
    assert "STALE" in result.stdout
    assert f"{src} changed since {_day(1)}: no attestation records its current content" in result.stdout


def test_the_legacy_frontmatter_digest_still_counts(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(3), digest=_digest("x = 1\n"))
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(1),
            {"unitares/src/thing.py": _digest("x = 9\n")})
    result = layout.run()
    assert result.returncode == 0, result.stdout


def test_aging_uses_the_newest_date_even_if_its_file_sorts_first(layout: Layout):
    # File-name order and date order normally agree; the date must not depend on it.
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(60), digest=None, freshness_days=14)
    src = "unitares/src/thing.py"
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(1), {src: _digest("x = 1\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(50), {src: _digest("x = 1\n")})
    result = layout.run()
    assert result.returncode == 0, result.stdout
    assert "verified 1 days ago" in result.stdout


def test_a_stamp_carries_an_absent_sources_most_recent_digest(layout: Layout):
    # A source this checkout cannot see keeps the digest recorded where it was
    # visible, taken from the newest attestation that records it.
    layout.skill(last_verified=_day(1), digest=None, source="elsewhere/src/bot.py")
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(3), {"elsewhere/src/bot.py": "old"})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(2), {"elsewhere/src/bot.py": "new"})
    assert layout.run("--stamp", "demo").returncode == 0
    newest = json.loads(_attestations(layout)[-1].read_text())
    assert newest["source_digests"] == {"elsewhere/src/bot.py": "new"}


def test_a_stamp_does_not_carry_a_digest_certified_for_other_skill_text(layout: Layout):
    # The skill text was edited since the only record that saw the absent
    # source. Carrying that digest would have the new stamp certify the edited
    # prose against content nobody reviewed it against, so it stays unrecorded.
    layout.skill(last_verified=_day(1), digest=None, source="elsewhere/src/bot.py")
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(3), {"elsewhere/src/bot.py": "old"},
            skill_digest="0123456789abcdef")
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(2), {"elsewhere/src/bot.py": "legacy"},
            skill_digest=None)
    result = layout.run("--stamp", "demo")
    assert result.returncode == 0, result.stdout
    assert "1 absent source(s) left unrecorded" in result.stdout
    newest = json.loads(_attestations(layout)[-1].read_text())
    assert newest["source_digests"] == {}


def test_a_recent_attestation_keeps_an_old_frontmatter_date_fresh(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(45), digest=None, freshness_days=14)
    assert layout.run().returncode == 1          # stale: no digest, and aging
    layout.run("--stamp", "demo")
    result = layout.run()
    assert result.returncode == 0, result.stdout
    assert "verified 0 days ago" in result.stdout


def test_migrate_moves_frontmatter_digests_into_an_attestation(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(3), digest=_digest("x = 1\n"))
    assert layout.run("--migrate").returncode == 0
    text = layout.skill_file.read_text()
    assert "source_digests" not in text
    assert "must leave exactly as it found it." in text      # rest untouched
    [path] = _attestations(layout)
    record = json.loads(path.read_text())
    assert record["verified_date"] == _day(3)
    assert record["source_digests"] == {"unitares/src/thing.py": _digest("x = 1\n")}
    # The digest is of the migrated (stripped) text, the text now on disk.
    assert record["skill_digest"] == hashlib.sha256(layout.skill_file.read_bytes()).hexdigest()[:16]
    assert layout.run().returncode == 0


def test_prune_keeps_only_the_newest(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(1), digest=None)
    for _ in range(3):
        layout.run("--stamp", "demo")
    newest = _attestations(layout)[-1]
    assert layout.run("--prune", "1").returncode == 0
    assert _attestations(layout) == [newest]


def test_prune_keeps_the_newest_record_for_the_current_skill_text(layout: Layout):
    # A newer concurrent stamp for DIFFERENT skill text sorts first. Pruning by
    # recency alone would delete the only record for the text on disk, and the
    # skill would fall back to the mismatched record and read STALE.
    src = "unitares/src/thing.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(3), {src: _digest("x = 1\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(2), {src: _digest("x = 0\n")},
            skill_digest="0123456789abcdef")
    _attest(layout, "20260103T000000000000Z-cccccccc", _day(1), {src: _digest("x = 9\n")},
            skill_digest="fedcba9876543210")
    assert layout.run().returncode == 0
    result = layout.run("--prune", "1")
    assert result.returncode == 0
    assert "kept 1 older record(s) that still vouch for the current text" in result.stdout
    names = [p.name for p in _attestations(layout)]
    assert names == ["20260101T000000000000Z-aaaaaaaa.json", "20260103T000000000000Z-cccccccc.json"]
    assert layout.run().returncode == 0


def test_prune_keeps_every_current_text_record_with_a_unique_digest(layout: Layout):
    # Records for the current text vouch as a union: the source currently
    # matches only an OLDER one, and another carries the only digest of a
    # source not visible here. Both stay; a fully covered duplicate and a
    # record for other skill text go.
    src, ext = "unitares/src/thing.py", "elsewhere/src/bot.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    _attest(layout, "20251230T000000000000Z-88888888", _day(5), {src: _digest("x = 1\n")})
    _attest(layout, "20251231T000000000000Z-99999999", _day(4), {ext: "e1"})
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(3), {src: _digest("x = 1\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(2), {src: _digest("x = 2\n")})
    _attest(layout, "20260103T000000000000Z-cccccccc", _day(1), {src: _digest("x = 0\n")},
            skill_digest="0123456789abcdef")
    _attest(layout, "20251201T000000000000Z-77777777", _day(9), {src: _digest("x = 7\n")},
            skill_digest="fedcba9876543210")
    assert layout.run().returncode == 0
    result = layout.run("--prune", "1")
    assert result.returncode == 0
    assert "pruned 2 attestation(s)" in result.stdout
    names = [p.name for p in _attestations(layout)]
    assert names == ["20251231T000000000000Z-99999999.json",
                     "20260101T000000000000Z-aaaaaaaa.json",
                     "20260102T000000000000Z-bbbbbbbb.json",
                     "20260103T000000000000Z-cccccccc.json"]
    assert layout.run().returncode == 0


def test_a_prune_never_leaves_the_mirror_sync_refusing(layout: Layout):
    # Whatever --prune deletes, the direction guard must let rsync --delete
    # delete from the mirror too; otherwise sync-plugin-skills.sh exits 4 on
    # canonical's own intentional pruning, forever.
    import shutil
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "dev"))
    from skills_direction_guard import regressions

    src, ext = "unitares/src/thing.py", "elsewhere/src/bot.py"
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(20), digest=None)
    _attest(layout, "20251231T000000000000Z-99999999", _day(4), {ext: "e1", src: _digest("x = 5\n")})
    _attest(layout, "20260101T000000000000Z-aaaaaaaa", _day(3), {src: _digest("x = 1\n")})
    _attest(layout, "20260102T000000000000Z-bbbbbbbb", _day(2), {src: _digest("x = 1\n")})
    _attest(layout, "20260103T000000000000Z-cccccccc", _day(1), {src: _digest("x = 0\n")},
            skill_digest="0123456789abcdef")
    mirror = layout.projects / "mirror"
    shutil.copytree(layout.repo / "skills", mirror)
    assert layout.run("--prune", "1").returncode == 0
    assert regressions(layout.repo / "skills", mirror) == []


def test_migrate_keeps_the_frontmatter_when_the_attestation_cannot_be_written(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(3), digest=_digest("x = 1\n"))
    before = layout.skill_file.read_bytes()
    blocker = layout.repo / "skills" / ".attestations"
    blocker.write_text("not a directory\n")      # mkdir of .attestations/demo fails
    result = layout.run("--migrate")
    assert result.returncode != 0
    assert layout.skill_file.read_bytes() == before


def test_this_repo_sources_resolve_in_a_checkout_not_named_unitares(tmp_path: Path):
    # A worktree is rarely named "unitares"; before 2026-09-24 every cited
    # unitares/ path was "absent" there and the check passed vacuously.
    projects = tmp_path
    repo = projects / "unitares-some-worktree"
    (repo / "src").mkdir(parents=True)
    (repo / "skills" / "demo").mkdir(parents=True)
    (repo / "src" / "thing.py").write_text("x = 2\n")
    (repo / "skills" / "demo" / "SKILL.md").write_text(textwrap.dedent(f'''\
        ---
        name: demo
        last_verified: "{_day(1)}"
        freshness_days: 14
        source_files:
          - unitares/src/thing.py
        source_digests:
          unitares/src/thing.py: "{_digest("x = 1\n")}"
        ---
        # Demo
        '''))
    result = subprocess.run(
        [sys.executable, str(CHECKER), str(repo), str(projects)],
        capture_output=True, text=True,
        env={**os.environ, "SKILL_FRESHNESS_FLOOR_DAYS": "30"},
    )
    assert result.returncode == 1
    assert "STALE" in result.stdout and "absent" not in result.stdout


def test_age_only_override_skips_the_source_check(layout: Layout):
    layout.source("x = 2\n")
    layout.skill(last_verified=_day(10), digest=_digest("x = 1\n"))
    result = layout.run(SKILL_FRESHNESS_AGE_ONLY="1")
    assert result.returncode == 0, result.stdout
    assert "FRESH" in result.stdout


def test_calendar_age_still_fails_past_the_window(layout: Layout):
    layout.source("x = 1\n")
    layout.skill(last_verified=_day(45), digest=_digest("x = 1\n"), freshness_days=14)
    result = layout.run()
    assert result.returncode == 1
    assert "AGING" in result.stdout


# --- anchored sources: `path.py#name` and `path.md#Heading` digest one fragment ---

_ANCHORED = "unitares/src/thing.py#keep"
_TWO_FUNCS = "def keep():\n    return 1\n\n\ndef other():\n    return 2\n"


def _fragment_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def test_an_anchored_source_stays_fresh_when_another_symbol_changes(layout: Layout):
    layout.source(_TWO_FUNCS.replace("return 2", "return 3"))
    layout.skill(last_verified=_day(1), source=_ANCHORED,
                 digest=_fragment_digest("def keep():\n    return 1\n"))
    result = layout.run()
    assert result.returncode == 0, result.stdout
    assert "FRESH" in result.stdout


def test_an_anchored_source_is_stale_when_its_own_symbol_changes(layout: Layout):
    layout.source(_TWO_FUNCS.replace("return 1", "return 9"))
    layout.skill(last_verified=_day(1), source=_ANCHORED,
                 digest=_fragment_digest("def keep():\n    return 1\n"))
    result = layout.run()
    assert result.returncode == 1
    assert "STALE" in result.stdout
    assert f"{_ANCHORED} changed since" in result.stdout


def test_an_anchor_that_no_longer_resolves_is_stale_not_fresh(layout: Layout):
    layout.source("def other():\n    return 2\n")
    layout.skill(last_verified=_day(1), source=_ANCHORED,
                 digest=_fragment_digest("def keep():\n    return 1\n"))
    result = layout.run()
    assert result.returncode == 1
    assert "anchor no longer resolves" in result.stdout


def test_anchors_resolve_assignments_methods_and_markdown_sections(tmp_path: Path):
    spec = importlib.util.spec_from_file_location(
        "_check_freshness", Path("scripts/client/_check_freshness.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    py = tmp_path / "m.py"
    py.write_text(
        "LIMIT = 3\n\n\n@dec\ndef f():\n    pass\n\n\nclass C:\n    def m(self):\n        return 1\n\n    def n(self):\n        return 2\n"
    )
    assert mod.fragment_text(py, "LIMIT") == "LIMIT = 3\n"
    assert mod.fragment_text(py, "f") == "@dec\ndef f():\n    pass\n"
    assert mod.fragment_text(py, "C.m") == "    def m(self):\n        return 1\n"
    assert mod.fragment_text(py, "C.zzz") is None
    md = tmp_path / "d.md"
    md.write_text("# Title\n\nintro\n\n## Keep\n\nbody\n\n### Sub\n\nmore\n\n## Next\n\nend\n")
    assert mod.fragment_text(md, "Keep") == "## Keep\n\nbody\n\n### Sub\n\nmore\n\n"
    assert mod.fragment_text(md, "Next") == "## Next\n\nend\n"
    assert mod.fragment_text(md, "Missing") is None
    assert mod.split_anchor("unitares/a.py#x.y") == ("unitares/a.py", "x.y")
    assert mod.split_anchor("unitares/a.py") == ("unitares/a.py", None)


def test_merged_with_catches_ci_merge_commit_staleness(tmp_path: Path):
    repo = tmp_path / "unitares"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "shared.py").write_text("line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\n")
    skill_dir = repo / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        f'last_verified: "{_day(1)}"\n'
        "freshness_days: 30\n"
        "source_files:\n"
        "  - unitares/src/shared.py\n"
        "---\n"
        "# Demo\n"
    )
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    git("init", "-b", "master")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    env = {**os.environ, "SKILL_ATTESTATION_VERIFIER": "test-setup"}
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", ".")
    git("commit", "-m", "initial")

    # Feature branch modifies line1 and stamps cleanly.
    git("checkout", "-b", "feat")
    (repo / "src" / "shared.py").write_text("line1 = 10\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\n")
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", ".")
    git("commit", "-m", "feat edit")

    # Master modifies line5 (non-conflicting) and stamps cleanly.
    git("checkout", "master")
    (repo / "src" / "shared.py").write_text("line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 50\n")
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", ".")
    git("commit", "-m", "master edit")

    # Back on feat: local check is FRESH, but --merged-with master catches STALE!
    git("checkout", "feat")
    local = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path)],
        capture_output=True, text=True,
    )
    assert local.returncode == 0, local.stdout

    merged = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--merged-with", "master"],
        capture_output=True, text=True,
    )
    assert merged.returncode == 1
    assert "STALE" in merged.stdout
    assert "Merged freshness check against master failed" in merged.stdout
    # Working tree must remain completely untouched.
    assert git("status", "--porcelain").stdout.strip() == ""


def test_merged_with_passes_when_base_change_is_unrelated(tmp_path: Path):
    repo = tmp_path / "unitares"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a = 1\n")
    (repo / "src" / "b.py").write_text("b = 1\n")
    skill_dir = repo / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        f'last_verified: "{_day(1)}"\n'
        "freshness_days: 30\n"
        "source_files:\n"
        "  - unitares/src/a.py\n"
        "---\n"
        "# Demo\n"
    )
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    git("init", "-b", "master")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    env = {**os.environ, "SKILL_ATTESTATION_VERIFIER": "test-setup"}
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", ".")
    git("commit", "-m", "initial")

    git("checkout", "-b", "feat")
    (repo / "src" / "a.py").write_text("a = 2\n")
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", ".")
    git("commit", "-m", "feat edit")

    git("checkout", "master")
    (repo / "src" / "b.py").write_text("b = 2\n")
    git("add", ".")
    git("commit", "-m", "unrelated master edit")

    git("checkout", "feat")
    merged = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--merged-with", "master"],
        capture_output=True, text=True,
    )
    assert merged.returncode == 0, merged.stdout + merged.stderr


def test_merged_with_fails_closed_when_git_merge_tree_unsupported(tmp_path: Path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("_check_freshness", CHECKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "check_skills", lambda *a: 0)
    monkeypatch.setattr(mod, "_git_bytes", lambda *a: b"deadbeef\n")
    from types import SimpleNamespace
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=129, stdout="", stderr="unknown option `write-tree'"),
    )
    rc = mod.check_merged_skills(str(tmp_path), str(tmp_path), "origin/master")
    assert rc == 2
    assert "needs git 2.38+" in capsys.readouterr().err


def test_merged_with_fails_closed_when_ref_unresolvable(tmp_path: Path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("_check_freshness", CHECKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "check_skills", lambda *a: 0)
    monkeypatch.setattr(mod, "_git_bytes", lambda *a: None)
    rc = mod.check_merged_skills(str(tmp_path), str(tmp_path), "origin/typo-ref")
    assert rc == 2
    assert "could not be resolved" in capsys.readouterr().err


def _init_attestation_repo(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    repo = tmp_path / "unitares"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a = 1\n")
    skill_dir = repo / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        f'last_verified: "{_day(1)}"\n'
        "freshness_days: 30\n"
        "source_files:\n"
        "  - unitares/src/a.py\n"
        "---\n"
        "# Demo\n"
    )
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    git("init", "-b", "master")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    env = {**os.environ, "SKILL_ATTESTATION_VERIFIER": "test-setup"}
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", ".")
    git("commit", "-m", "initial")
    return repo, skill_dir, env


def test_merged_with_blocks_deleted_vouching_base_attestation(tmp_path: Path):
    """Reproduces #3894: replacing a merged attestation instead of appending must fail pre-merge."""
    repo, _, env = _init_attestation_repo(tmp_path)
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    adir = repo / "skills" / ".attestations" / "demo"
    [base_att] = sorted(adir.glob("*.json"))

    # Branch modifies cited source, deletes master's attestation, and re-stamps
    # (same SKILL.md digest, different source digest): local check is FRESH,
    # yet plugin mirror sync would refuse because master's record carried a=1.
    git("checkout", "-b", "feat")
    (repo / "src" / "a.py").write_text("a = 2\n")
    base_att.unlink()
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", "-A")
    git("commit", "-m", "replace base attestation")

    local = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path)],
        capture_output=True, text=True,
    )
    assert local.returncode == 0, local.stdout

    # Even though master is an ancestor of feat (tree_oid == HEAD^{tree}),
    # --merged-with master must catch the base attestation deletion.
    merged = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--merged-with", "master"],
        capture_output=True, text=True,
    )
    assert merged.returncode == 1
    assert "Attestation regression against master" in merged.stdout
    assert base_att.name in merged.stdout
    assert f"git checkout master -- skills/.attestations/demo/{base_att.name}" in merged.stdout

    # Restoring the deleted base record clears the check.
    git("checkout", "master", "--", f"skills/.attestations/demo/{base_att.name}")
    git("commit", "-m", "restore base attestation")
    restored = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--merged-with", "master"],
        capture_output=True, text=True,
    )
    assert restored.returncode == 0, restored.stdout + restored.stderr


def test_merged_with_blocks_in_place_edit_of_base_attestation(tmp_path: Path):
    repo, _, _ = _init_attestation_repo(tmp_path)
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    adir = repo / "skills" / ".attestations" / "demo"
    [base_att] = sorted(adir.glob("*.json"))

    git("checkout", "-b", "feat")
    (repo / "src" / "a.py").write_text("a = 2\n")
    data = json.loads(base_att.read_text(encoding="utf-8"))
    data["source_digests"]["unitares/src/a.py"] = _digest("a = 2\n")
    base_att.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "edit base attestation in place")

    merged = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--merged-with", "master"],
        capture_output=True, text=True,
    )
    assert merged.returncode == 1
    assert base_att.name in merged.stdout


def test_merged_with_allows_branch_only_cleanup_and_safe_prune(tmp_path: Path):
    repo, _, env = _init_attestation_repo(tmp_path)
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    adir = repo / "skills" / ".attestations" / "demo"

    # Add a redundant duplicate record on master so --prune has a safe target.
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", "-A")
    git("commit", "-m", "redundant master stamp")

    # Branch creates two stamps of its own, drops the first branch-only stamp,
    # and runs --prune 1: neither regresses base attestations.
    git("checkout", "-b", "feat")
    (repo / "src" / "a.py").write_text("a = 2\n")
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    before_second = set(adir.glob("*.json"))
    (repo / "src" / "a.py").write_text("a = 3\n")
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    # Delete the branch-only a=2 stamp (never on master).
    base_names = {
        Path(p).name
        for p in git("ls-tree", "-r", "--name-only", "master", "skills/.attestations/demo").stdout.splitlines()
    }
    for p in before_second:
        if p.name not in base_names:
            p.unlink()
    # Safe prune on master's redundant identical stamp.
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--prune", "1"],
        check=True, capture_output=True, text=True, env=env,
    )
    git("add", "-A")
    git("commit", "-m", "branch cleanup and safe prune")

    merged = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--merged-with", "master"],
        capture_output=True, text=True,
    )
    assert merged.returncode == 0, merged.stdout + merged.stderr


def test_merged_with_head_parent_works_in_shallow_depth2_merge_checkout(tmp_path: Path):
    """Simulates GitHub Actions smoke job (`fetch-depth: 2` on refs/pull/N/merge)."""
    repo, _, env = _init_attestation_repo(tmp_path)
    git = lambda r, *args: subprocess.run(
        ["git", "-C", str(r), *args], check=True, capture_output=True, text=True
    )
    adir = repo / "skills" / ".attestations" / "demo"
    [base_att] = sorted(adir.glob("*.json"))

    # Branch deletes master's attestation and re-stamps; create a synthetic PR merge commit.
    git(repo, "checkout", "-b", "pr-head")
    (repo / "src" / "a.py").write_text("a = 2\n")
    base_att.unlink()
    subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--stamp", "demo"],
        check=True, capture_output=True, text=True, env=env,
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "pr deletes base attestation")

    git(repo, "checkout", "master")
    git(repo, "merge", "--no-ff", "--no-edit", "pr-head")

    # Shallow clone of depth 2 containing only the merge commit and its parents.
    shallow_parent = tmp_path / "ci"
    shallow_parent.mkdir()
    shallow = shallow_parent / "unitares"
    subprocess.run(
        ["git", "clone", "--depth", "2", f"file://{repo}", str(shallow)],
        check=True, capture_output=True, text=True,
    )
    assert git(shallow, "rev-parse", "--verify", "HEAD^1").returncode == 0

    res = subprocess.run(
        ["python3", str(CHECKER), str(shallow), str(shallow_parent), "--merged-with", "HEAD^1"],
        capture_output=True, text=True,
    )
    assert res.returncode == 1
    assert "Attestation regression against HEAD^1" in res.stdout
    assert base_att.name in res.stdout
    # CI HEAD^1 hint points developers to origin/master rather than local HEAD^1.
    assert f"git checkout origin/master -- skills/.attestations/demo/{base_att.name}" in res.stdout


def test_merged_with_allows_removing_an_entire_skill(tmp_path: Path):
    repo, skill_dir, _ = _init_attestation_repo(tmp_path)
    git = lambda *args: subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    git("checkout", "-b", "remove-skill")
    import shutil
    shutil.rmtree(skill_dir)
    shutil.rmtree(repo / "skills" / ".attestations" / "demo")
    git("add", "-A")
    git("commit", "-m", "remove demo skill")

    merged = subprocess.run(
        ["python3", str(CHECKER), str(repo), str(tmp_path), "--merged-with", "master"],
        capture_output=True, text=True,
    )
    assert merged.returncode == 0, merged.stdout + merged.stderr
