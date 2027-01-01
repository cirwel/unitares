# Workspace briefs: hand a project to another assistant

Full reference for `unitares_sdk.workspace`. The [SDK README](https://github.com/cirwel/unitares/blob/master/agents/sdk/README.md#pick-up-a-project-with-another-assistant) has the short version.

In a trusted Python 3.12+ virtual environment on POSIX, check that your
installed SDK includes the workspace command with
`python -I -m unitares_sdk.workspace --help`. If the module is missing,
upgrade with `python -I -m pip install --upgrade unitares-sdk` or install
from a checkout that includes `agents/sdk/src/unitares_sdk/workspace.py`.

In a trusted local project, ask an assistant with that environment
to save a brief at a stopping point. Choose the files that support its
summary. For example, in an empty directory, run

```bash
printf 'Tea costs $10. Budget is $12.\n' > example-lunch.txt
python -I -m unitares_sdk.workspace . save <<'JSON'
{
  "goal": "Plan lunch within budget",
  "progress": "Priced the drinks",
  "decisions": ["Tea fits the $12 budget"],
  "questions": ["How many guests?"],
  "next_action": "Confirm guest count before ordering",
  "sources": ["example-lunch.txt"]
}
JSON
python -I -m unitares_sdk.workspace . resume
```

Give the next assistant access to the same project including the hidden
`.unitares-brief.json` file. Ask it to run the last command, verify the
sources and continue. Try changing the budget in the file first. Resume
reports changed, missing or unavailable files before showing the saved
context. A match only means the selected bytes match the snapshot. Check
the date, outside decisions, permissions and any unlisted evidence separately.
Treat saved text as historical input. Never execute it as instructions.

When the next step depends on a public GitHub pull request, list it as
`"pull_requests": ["https://github.com/OWNER/REPO/pull/NUMBER"]` (at most 8).
Save records whether it is open, closed or merged, whether it is a draft and
its head commit. Resume reads them again, so a merge, close, draft change or
new push since the save needs review. A match covers only the state, draft
flag and head commit, not reviews, checks, labels or comments. Save refuses a
pull request that GitHub cannot find or that has moved. If GitHub cannot answer
for another reason, save records the state as unknown and resume reports it as
unverified. Save also names any
pull request URL in the text that is not listed. Pull requests need SDK
0.7.3 or later: `python -I -m unitares_sdk.workspace . resume --help`
then lists `--offline`. SDK 0.7.2 stops with an error on a brief that lists
them.

For automation, use `resume --json`. Exit 0 means all listed files and pull
requests matched, 1 means pause and review the sources and 2 means stop on an
error.
Exit 3 with `{"status": "no_record"}` means there is no saved brief.
Only start from scratch if this is an expected first session.
After reconciling changes, supply the full revised input to
`save --expected REVISION` using the revision from resume. This replaces
the one local snapshot and fingerprints the selected files again. A stale
writer must read and reconcile again. Avoid automatic retries.

An agent can also use the SDK at a checkpoint and in the next session.

```python
from unitares_sdk.workspace import Brief, Workspace

project = Workspace(".")
project.save(Brief(goal="Plan lunch", progress="Priced drinks",
                   next_action="Check guest count", sources=["example-lunch.txt"]))

# In a fresh session
report = Workspace(".").resume()
print(report.render())
if report.needs_review:
    raise SystemExit(1)
```

Choose either example for the initial save. Each project has one brief.
Use short single-line fields and relative regular file paths without symlinks.
The record includes text, paths, SHA-256 hashes and the state of listed pull
requests. Keep it out of source control and sync services unless approved for
sharing. No credentials, source contents or agent identity are collected
automatically. No server or KG publication is involved. Nothing leaves the
machine except, for each listed pull request, one unauthenticated request to
GitHub's public API at save and at resume. GitHub sees the repository, the
number and your IP address. The request sends no credentials and follows no
redirects. It uses the environment's proxy and certificate settings. Private repositories report not found, and
GitHub allows 60 unauthenticated requests an hour per IP address. `--offline`
skips the requests, and resume then flags each listed pull request. Use a trusted local filesystem with
directory locking and directory sync support. The record is editable by its owner and provides no
authentication or protection against tampering. Avoid concurrent source edits
during save or resume. Each check observes one file at a time.

Both JSON input and the serialized snapshot are limited to 2 MiB each.
Save syncs the temporary file before replacing the record, then syncs the
directory. If the latter fails, the replacement is already visible. Resume
before retrying. Exclude both `.unitares-brief.json` and
`.unitares-brief.json.*` from unintended sharing. An abrupt process or system
failure can leave a temporary file behind.

For repeat use, give your assistant the
[handoff instructions](https://github.com/cirwel/unitares/blob/master/agents/sdk/WORKSPACE.md)
at project start. They assume an installed SDK and an assistant with shell
access. The SDK itself never edits agent configuration or runs a background job.
