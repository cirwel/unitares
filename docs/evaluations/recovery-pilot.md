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

## Rechecking a pass against the current files

### From a terminal

From the root of a trusted POSIX checkout, use the built-in completion
profile to run `tests/test_completion_check.py`. A successor in the same
checkout can check the saved result without executing pytest.

```sh
python3 -m scripts.dev.test_handoff run --profile completion
python3 -m scripts.dev.test_handoff check --profile completion
```

The profile uses the same ID, command and six inputs as the explicit
invocation below. Results work in either direction. Keep the input list in
`scripts/dev/test_handoff.py` current when dependencies change. The profile
does not discover transitive imports or environment changes.

For a custom test, use a stable, non-sensitive ID, its input paths and
the expected command from trusted settings. Replace `run` with `check` for
comparison only. Use either a profile or the full explicit form.

```sh
python3 -m scripts.dev.test_handoff run --id completion \
  --file scripts/eval/completion_check.py --file src/outcome_corroboration.py \
  --file pyproject.toml --file tests/conftest.py \
  --file tests/test_completion_check.py --file tests/completion_check/synthetic-task-v0.json \
  -- python3 -m pytest tests/test_completion_check.py -q --no-cov
```

A check prints JSON and exits 0 for a matching pass or 1 when a rerun is
needed. Exit 2 with a diagnostic means the result was unavailable, busy or
invalid. A run streams test output and returns the test exit code on normal
completion. It invalidates the prior result before running, so an interrupted
attempt cannot leave the older pass available. Stop the whole test process
group if you must interrupt it. Killing only the wrapper can leave a test
process running after its lock is released.

Only the latest result per ID is kept in the ignored `.unitares/test-results/`
directory. This file contains a tool result with the ID, timestamp, exit code
and a digest on success. It omits raw arguments, file contents and output.
Neither mode submits a server check-in. Use trusted storage. Anyone who can
edit the file can change this advisory evidence. A matching pass says
nothing about inputs missing from the list, executable permissions or the
runtime environment. Keep terminal output private. Diagnostics can include
local paths and test output goes directly to the terminal.

### From Python

The separate completion evaluator can compare a past test with a working tree
even if the handoff omitted the last edit. A trusted local caller chooses the
command and lists its source, tests, fixtures and configuration. For example,
run this from a checkout containing `total.py` and `test_total.py`.

```python
from pathlib import Path
import sys
from scripts.eval.completion_check import LocalTest, evaluate_claim, parse_contract

test = LocalTest(Path.cwd(), (sys.executable, "-m", "pytest", "test_total.py"),
                 ("total.py", "test_total.py"))
item = test.run("C1")
```

Save the returned item in the test check-in's `recent_tool_results` before the
completion claim. At recovery, reconstruct the same local configuration from
trusted settings without calling `run`. With the stored records in time order
and the actual claim object from that list, evaluate the current files.

```python
checks = parse_contract({"checks": [{"id": "C1", "tool_kinds": ["test"]}]})
report = evaluate_claim(checks, records, claim, local_tests={"C1": test})
print(report["completion_check"]["recheck"])
```

A pass carries a SHA-256 digest of the check ID, command arguments and sorted
relative paths with their file digests. Matching across checkout roots is
intentional. The result includes its observation time so delayed submission
does not move a pass past a newer failure. A mismatch, unreadable input or old
pass without a digest requires a recheck. A recorded failure still needs a
later pass. Omitting `local_tests` keeps historical replay independent of disk.

Bind only evidence checks that accept test tool results at the
`tool_observed` grade or below. Use distinct relative file paths. The checker normalizes redundant separators
and dots and rejects symlinks below the chosen root. Only run trusted commands
in a stable workspace. Recovery reads declared local
paths and never executes a command from evidence. The digest cannot authenticate
a report or cover undeclared dependencies, environment changes or edits reverted
between the two snapshots. No live hook or server setting enables this option.
