"""Section 4 and Section 5 text rules: citations, author stratum, detector, descriptions."""

from __future__ import annotations

import pytest

from scripts.eval.cross_review_study import sources


def test_fix_subject_and_terminal_pr():
    assert sources.is_fix_subject("fix(core): x (#9)")
    assert sources.is_fix_subject("fix!: x")
    assert not sources.is_fix_subject("Fix: x")
    assert not sources.is_fix_subject("feat: fix x")
    assert sources.terminal_pr("fix: x [model:gpt-6.2-sol] (#3456)") == 3456
    assert sources.terminal_pr("fix: x (#3456) ") is None


def test_local_citations():
    cands = {101, 102, 103}
    text = "Defect-in: #101. See cirwel/unitares#102 and other/repo#103 and (#201)."
    assert sources.local_citations(text, fix_pr=201, candidate_prs=cands) == {101, 102}
    url = "https://github.com/cirwel/unitares/pull/103/files"
    assert sources.local_citations(url, fix_pr=201, candidate_prs=cands) == {103}


def test_qualified_case_and_token_boundaries():
    assert sources.local_citations("CIRWEL/unitares#101", fix_pr=201, candidate_prs={101}) == {101}
    assert sources.local_citations("abc#101", fix_pr=201, candidate_prs={101}) == set()
    assert sources.local_citations("abc#999", fix_pr=201, candidate_prs={101}) == set()


def test_defect_in_hex_runs():
    assert sources.defect_in_values("x\nDefect-in: abc1234 and deadbeefcafe\n") == [" abc1234 and deadbeefcafe"]
    assert sources.sha_runs("abc1234 and deadbeefcafe f00") == ["abc1234", "deadbeefcafe"]
    assert sources.sha_runs("ABC1234") == ["abc1234"]


def stratum(**kw):
    args = {"archived_body": None, "subject": "feat: x (#1)", "landing_message": "feat: x (#1)\n",
            "archive_trailers": [], "head_branch": None}
    args.update(kw)
    return sources.author_stratum(**args)


def test_author_stratum_declarations():
    assert stratum().reason == "no_model_declaration"
    got = stratum(subject="feat: x [model:claude-opus-5-5] (#1)")
    assert got.family == "anthropic" and "branch:unavailable" in got.basis
    assert stratum(landing_message="feat: x (#1)\n\nbody\n\nModel: GPT-6.2-sol\n").family == "openai"
    assert stratum(archived_body="Model: gemini-4-neon-high\nModel: gemini-x\n").family == "google"
    assert stratum(landing_message="feat: x\n\nModel: unavailable\n").reason == "unmappable_declaration"


def test_conflicting_and_neutral_declarations():
    conflicting = stratum(subject="feat: x [model:claude-opus-5-5] (#1)",
                          landing_message="feat\n\nModel: gpt-6.2-sol\n")
    assert conflicting.family is None and conflicting.reason == "declared_family_disagreement"
    neutral = stratum(subject="feat: x [model:gpt-6.2-sol] (#1)", head_branch="topic/x")
    assert neutral.family == "openai" and "branch:neutral" in neutral.basis
    contradicted = stratum(subject="feat: x [model:gpt-6.2-sol] (#1)", head_branch="claude/x")
    assert contradicted.reason == "branch_contradiction"
    coauthor = stratum(subject="feat: x [model:gpt-6.2-sol] (#1)",
                       landing_message="feat\n\nCo-authored-by: gemini-4-neon-high <x@y>\n")
    assert coauthor.family is None
    assert coauthor.reason == "coauthor_contradiction"
    human = stratum(subject="feat: x [model:gpt-6.2-sol] (#1)",
                    landing_message="feat\n\nCo-authored-by: Dev Person <dev@example.invalid>\n")
    assert human.family == "openai"


def test_author_stratum_refusals_and_vendor_word_co_authors():
    assert stratum(subject="feat: x [model:claude-opus-5-5] (#1)",
                   landing_message="f\n\nModel: unavailable\n").family is None
    # Amendment 1: a Co-authored-by value names a model only through the registered model
    # identifier pattern, so a vendor or product word contradicts nothing.
    other = stratum(subject="feat: x [model:gpt-6.2-sol] (#1)",
                    landing_message="f\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n")
    assert other.family == "openai"
    same = stratum(subject="feat: x [model:claude-opus-5-5] (#1)",
                   landing_message="f\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n")
    assert same.family == "anthropic"


@pytest.mark.parametrize("value, family", [
    ("external:codex-gpt-6.2-sol", "openai"),
    ("openai", "openai"),
    (" Anthropic ", "anthropic"),
    ("claude-code-claude-opus-5-5", "anthropic"),
    ("agy-gemini-4-neon-high", "google"),
    ("external:gemini-4", "google"),
    ("agent:135486de-a5a1-4d97-9b0c-923b79f097aa", "unknown"),
    ("check:lint", "unknown"),
    ("operator", "unknown"),
    ("codex", "unknown"),
    ("claude-code", "unknown"),
    ("external:automated security scan", "unknown"),
    ("gpt-6.2-gemini-x", "unknown"),
])
def test_detector_value_mapping(value, family):
    assert sources.map_detector_value(value)[0] == family


def test_detector_host_prefix_and_hyphen():
    assert sources.map_detector_value("claude-code-xyz")[0] == "unknown"
    assert sources.map_detector_value("gpt-6.2-claudette")[0] == "openai"


def test_detector_family_across_sources_with_opaque_discovery_id():
    message = ("fix: x (#2)\n\nDetected-by: external:codex-gpt-6.2-sol\n"
               "Detection-record: 2026-11-28T14:29:38.517716+00:00\n")
    assert sources.detector_family(fix_pr_body=None, landed_message=message)[0] == "openai"
    body = "Detected-by: agent:135486de-a5a1-4d97-9b0c-923b79f097aa\n"
    assert sources.detector_family(fix_pr_body=body, landed_message=message)[0] == "unknown"
    fenced = "```\nDetected-by: openai\n```\n> Detected-by: google\n"
    assert sources.detector_family(fix_pr_body=None, landed_message=fenced)[0] == "unknown"


def test_description_cleaning():
    body = ("Fixes the drop.\n"
            "> quoted assertion\n"
            "## review notes\nreviewer said x\n### deeper\nstill review\n"
            "## Testing\nran tests\n"
            "Model: gpt-6.2-sol\nUNITARES agent: x\nco-authored-by: y\nSigned-off-by: z\n"
            "Review: ok\nDetected-by: operator\nDetection-trigger: prompted\nDefect-in: #1\n"
            "Prompted-by: operator\n")
    assert sources.clean_description(body) == ["Fixes the drop.", "## Testing", "ran tests"]


def test_description_normalization():
    assert sources.clean_description("## Review\nx\n") == []
    assert sources.clean_description("text\n  > indented quote\n") == ["text"]
    assert sources.clean_description("line\r\n") == ["line"]
    assert sources.clean_description("```\n# review inside fence\n```\n") == [
        "```", "# review inside fence", "```"]


def test_fix_description_sources():
    landed = "fix: x (#2)\n\nBody text.\n\nModel: gpt-6.2-sol\n"
    desc = sources.fix_description(archive_title=None, archive_body=None, has_row=False, landed_message=landed)
    assert desc.source == "landed_description" and desc.lines == ["fix: x (#2)", "Body text.", ""]
    assert desc.has_primary_evidence
    title_only = sources.fix_description(archive_title=None, archive_body=None, has_row=False,
                                         landed_message="fix: x (#2)\n\nModel: gpt-6.2-sol\n")
    assert not title_only.has_primary_evidence
    archived = sources.fix_description(archive_title="T", archive_body="B", has_row=True, landed_message=landed)
    assert archived.source == "archived_pr" and archived.lines == ["T", "B"]
    # Amendment 1, Section 4.2: a null archived body sends both fields to the landed pair.
    fallback = sources.fix_description(archive_title="T", archive_body=None, has_row=True, landed_message=landed)
    assert fallback.source == "landed_description" and fallback.lines == desc.lines


def test_crlf_subject_and_description():
    message = "fix: remove extra (#17)\r\n\r\nRepair.\r\n"
    assert sources.terminal_pr(sources.message_subject(message)) == 17
    assert sources.message_body(message) == "Repair.\n"
