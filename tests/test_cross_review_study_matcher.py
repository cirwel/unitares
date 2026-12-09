"""Section 12 identity matcher: patterns, exemptions, ordering and redaction."""

from __future__ import annotations

import pytest

from scripts.eval.cross_review_study.core import SpecGap
from scripts.eval.cross_review_study.matcher import Matcher, expand_matcher, sha_inventory_for_units

KNOWN_SHA = "a" * 7 + "1" * 33  # mixed: digit and letter
LETTER_SHA = "abcdefabcdef" + "0" * 28
DIGIT_SHA = "1234567890" + "f" * 30


def make(**kw) -> Matcher:
    args = {"author_emails": [], "author_logins": [], "host_ids": [], "sha_inventory": [LETTER_SHA, DIGIT_SHA]}
    args.update(kw)
    return Matcher(expand_matcher(**args))


def ids(m: Matcher, text: str) -> list[str]:
    return [x.pid for x in m.scan(text)]


@pytest.mark.parametrize("text", [
    "Anthropic", "a claude call", "OpenAI", "open-ai", "open ai", "ChatGPT", "codex", "GPT-4", "google",
    "Gemini", "antigravity", "UNITARES_X", "cirwel", "gemini-4-neon-high",
])
def test_literal_substrings_match_case_insensitively(text):
    assert make().has_match(text)


def test_agy_is_a_bounded_token():
    m = make()
    assert m.has_match("run agy now")
    assert not m.has_match("stagy agyx")


def test_local_url_passes_and_lookalikes_match():
    m = make()
    assert not m.has_match("http://localhost:8767/mcp/")
    assert not m.has_match("http://127.0.0.1/x?y=1#z")
    assert not m.has_match("http://[::1]:80/")
    assert m.has_match("https://localhost.example/")
    assert m.has_match("https://localhost@other.example/")
    assert m.has_match("https://example.com/path")
    assert m.has_match("git@github.com:owner/repo.git")
    assert m.has_match("ssh://host/path")


def test_exempt_url_remains_subject_to_other_rules():
    assert make().has_match("http://localhost:8767/codex")


def test_exempt_url_with_inner_external_url_refuses():
    with pytest.raises(SpecGap):
        make().scan("http://localhost:1/?next=https://other.example/")


def test_pr_tokens_and_hex_tokens():
    m = make()
    assert m.has_match("see #12")
    assert not m.has_match("x#12")
    assert m.has_match("commit a1b2c3d")
    assert not m.has_match("fedcbaf")  # all letters, not a known prefix
    assert m.has_match("abcdefabc")  # all-letter prefix of a frame SHA
    assert m.has_match("1234567")  # all-digit prefix of a frame SHA
    assert not m.has_match("7654321")
    assert not m.has_match("a1b2c3")  # six characters


def test_uuid_and_email():
    m = make()
    assert m.has_match("agent 135486de-a5a1-4d97-9b0c-923b79f097aa done")
    assert m.has_match("mail me@example.org")


def test_known_handle_and_unrelated_at_name_and_decorator():
    m = make(author_logins=["octo-dev"], author_emails=["octo@x.example"], host_ids=["builder-7"])
    assert m.has_match("reviewed by @octo-dev")
    assert m.has_match("octo-dev wrote")
    assert m.has_match("ran on builder-7")
    assert m.has_match("@builder-7")
    assert not m.has_match("@dataclass\nclass X:\n    pass")
    assert not m.has_match("@spec attribute and @someone_else")
    assert not m.has_match("octo-developer")


def test_leftmost_then_longest_then_pattern_bytes():
    m = make()
    found = m.scan("gpt-6.2-sol and claude")
    assert [f.pid for f in found] == ["pin:openai", "literal:claude"]
    assert (found[0].start, found[0].end) == (0, 11)


def test_redaction_replaces_each_match_with_one_tilde():
    m = make()
    redacted, found = m.redact("claude and codex mention #4")
    assert redacted == "~ and ~ mention ~"
    assert len(found) == 3


def test_matcher_document_freezes_digests():
    doc = expand_matcher(author_emails=["b@x.example", "a@x.example"], author_logins=[], host_ids=[],
                         sha_inventory=[LETTER_SHA])
    assert doc["metadata_sources"]["author_emails"] == ["a@x.example", "b@x.example"]
    assert set(doc["digests"]) == {"rule_text_sha256", "patterns_sha256", "metadata_sha256",
                                   "sha_prefix_inventory_sha256"}
    assert "sha_prefix_ambiguous" not in doc


def test_sha_inventory_is_the_entire_pure_hex_prefix_inventory():
    # Amendment 1, Section 12: only inventory SHAs make a pure-hex token match; there is no
    # second, refusing tier.
    inventory = "a" * 40
    outside = "b" * 39 + "1"
    matcher = Matcher(expand_matcher(author_emails=[], author_logins=[], host_ids=[], sha_inventory=[inventory]))
    assert matcher.has_match("see aaaaaaa here")
    assert not matcher.has_match("see ccccccc here")
    assert not matcher.has_match("see bbbbbbb here")
    assert outside.startswith("bbbbbbb")


class _Landing:
    def __init__(self, sha, parents):
        self.sha, self.parents = sha, parents


def test_sha_inventory_for_units_adds_each_first_parent_once():
    units = [_Landing("1" * 40, ["2" * 40, "9" * 40]), _Landing("3" * 40, ["1" * 40]), _Landing("4" * 40, [])]
    assert sha_inventory_for_units(units) == ["1" * 40, "2" * 40, "3" * 40, "4" * 40]


def test_frozen_rule_text_is_the_registered_matcher_rules_verbatim():
    # Section 12: "Freeze the rule text, expanded patterns, metadata sources, SHA-prefix
    # inventory, and their digests before screening MATERIAL." The frozen rule text is the
    # registered matcher rules as amended, byte for byte, and the matcher document commits to it.
    from pathlib import Path

    from scripts.eval.cross_review_study import core, matcher
    from scripts.eval.cross_review_study.core import sha256_text

    text = (Path(__file__).resolve().parents[1] / core.PROTOCOL_RELPATH).read_text(encoding="utf-8")
    start = text.index("Use one matcher for reviewer material")
    end_marker = "Consume through its end and continue."
    end = text.index(end_marker, start) + len(end_marker)
    assert matcher.RULE_TEXT == text[start:end]
    assert "This set is the entire inventory for the pure-hex prefix test." in matcher.RULE_TEXT
    doc = expand_matcher(author_emails=[], author_logins=[], host_ids=[], sha_inventory=[LETTER_SHA])
    assert doc["rule_text"] == matcher.RULE_TEXT
    assert doc["digests"]["rule_text_sha256"] == sha256_text(matcher.RULE_TEXT)
