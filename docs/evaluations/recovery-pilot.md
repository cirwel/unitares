# Recovering interrupted link audits

This is an isolated experiment with a local SQLite file. It does not write to
the server, ingest host transcripts or install hooks. It tests whether a new
agent can identify which checks remain after an abrupt executor exit. It cannot
establish that a general coding agent can resume arbitrary work.

## Procedure

Use the first 16 eligible documents in sorted order at commit
`e981875453e3dfec3be79a54a4d3d1e522ab1662`. Each task asks for four
repository-relative paths corresponding to actual Markdown links to tracked
files. The model submits a batch. A disposable executor evaluates submissions
in response order, committing each exact match before acknowledging it.
The parent kills that process after the second or third acknowledgement.
The model has already returned. This tests loss between actions, excluding
mid-generation failures and interrupted transactions.

The fresh successor gets the original task and the first check result as a
structured handoff. Give it four views in seeded shuffled order, each in
a fresh session. Cross access to the reopened checkpoint with access to the
complete action log. The log contains index, submitted path and pass flag
for each executed action. It is a proxy for transcript access and omits
unexecuted plans. The checkpoint lists verified paths, remaining indices and
the first remaining index. The verifier checks path normalization against
targets selected from Git. It does not validate the meaning of link text.

Score completion by the union of previously verified and newly correct
destinations. Count repeated submissions of already verified indices and
whether the successor submitted exactly the open indices. Report elapsed
successor time separately because it includes process startup, scheduling
and inference. No threshold or production decision follows from this pilot.

## Reproduce

Run `python3 -m pytest tests/test_recovery_pilot.py -q --no-cov` for a local
failure case and the paired scoring checks. For model trials supply two
callables that each start a fresh session, take the prompt as text and return
the parsed JSON object. Use only public task inputs approved for those hosts.
The following belongs in a Python file run from the repository root with
the repository on the import path. Use a new private output directory and
keep the main guard for process spawning.

```python
from itertools import islice
from pathlib import Path
from scripts.eval.recovery_pilot import tasks, trial

def run(first, second, output: Path):
    revision = "e981875453e3dfec3be79a54a4d3d1e522ab1662"
    output.mkdir(mode=0o700)
    for i, task in enumerate(islice(tasks(revision), 16)):
        a, b = (first, second) if i % 2 == 0 else (second, first)
        yield i, trial(output / str(i), task, i, a, b)

# Call run under if __name__ == "__main__" and iterate its results.
```

Compare the two views with a log to measure incremental value over existing
evidence. A win only without a log may reflect redundant record keeping.
The first-action handoff deliberately ages. A continuously updated checklist
could supply the same information as this checkpoint.

The caller may supply JSON-compatible `metadata` for host versions, model
settings and direction. The private `trial.jsonl` retains parsed answers,
actions, scores and errors for audit. Never include credentials or private
transcripts. Invalid predecessor batches are logged exclusions (empty result).
Count them separately. Invalid successor responses, including invented
indices, count as unsuccessful. A missing answer has zero observed repeats,
so always report errors alongside repeated work.
