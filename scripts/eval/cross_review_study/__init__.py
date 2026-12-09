"""Runner library for the registered cross-vendor review study (v0).

The registered protocol is
``docs/proposals/registered/cross-vendor-review-study-v0.md``. Section 12 of
that file and the numerical and textual rules before it are the
implementation contract; this package transcribes them. Where the text leaves
a selection, blinding, scoring, classification, prompt, key, rubric or
analysis decision open, the code raises :class:`core.SpecGap` naming the
clause instead of choosing. The entry point is
``scripts/eval/run_cross_review_study.py``.
"""
