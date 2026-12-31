# Local full PR review

Ollama can review a full diff with read-only tools against a frozen PR head.
A local review usually supplies advice. Published findings still need a
response. One model can also supply a second independent family on a
capability PR outside the [sensitive paths](github-workflow-conventions.md#second-family-review).

### Review with Muse Glimmer

**Muse Glimmer (Local)** runs through Ollama as `muse-glimmer-1.5:30b`.
**Muse Wonder (Hosted)** runs through a subscription via the CLI or T3.
When the provider confirms `muse-wonder-1.0`, use the matching host in
the independent review record. For example, for a CLI review use
`unitares-github -- review record review.txt --independent --reviewer-name muse-wonder-1.0@hosted-cli`.
For T3, use `muse-wonder-1.0@hosted-t3`. These names declare where
the review ran. A bare ID leaves the host unspecified. Both models
belong to Meta. A clean manual Wonder review can satisfy ordinary review,
but it cannot supply a family for the two-family check. Glimmer has the
limited pairing rule below.

Use this command in a trusted checkout with the installed Ollama model.
Omit `--record` to keep the review local.

```sh
unitares-github -- review local --pr NUMBER --model muse-glimmer-1.5:30b --record
```

The gate credits [Muse Glimmer 1.5 30B](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B)
as Meta when another independent hosted family passes. Both families must
be outside the authors. The runner checks the local architecture and
installed digest before inference. Each turn must return the exact model
and show the approved digest and sufficient context in Ollama's loaded models.
The runner resolves the target branch on `origin` and reads the pin from
`scripts/dev/review_policy.json` at that commit. A tag update
with a different digest needs a new policy review. These checks rely on
the local Ollama service and the same trusted posters as other reviews.

The gate requires a full review of the current head and diff, with a clean
verdict or complete dispositions. A manual model name, a review of an
earlier head or a targeted fix check cannot supply local Meta coverage. An
advisory review of selected files remains advisory.

For a local Glimmer finding, `review.sh dispose` binds the response to the original
run ID, head and base. For [offline dispositions](github-workflow-conventions.md#recording-a-review-without-gh)
on any PR, copy the full `muse-local@<digest>` name into `--reviewer` and the
original review comment URL into `--cites`. The response closes findings only
for that run. Only the latest verified full Glimmer review of the current
head and diff can earn local Meta credit. Hosted Muse follows the
[manual review rules](github-workflow-conventions.md#second-family-review).
Both routes share one Meta family.

### Other local reviews

Agents using `unitares-github` run `unitares-github -- review local` in
the selected repository. The standalone script below calls GitHub and Git
directly and requires authorization for both.

```sh
scripts/dev/review-local.sh --pr NUMBER
scripts/dev/review-local.sh --pr NUMBER --second-family --record
```

Gemma4 is the default for both configurations. The legacy `--second-family`
flag selects `review.localSecondModel`. It changes only which model runs.
Gemma, Qwen and other local models remain supplemental.

Install Ollama and the models before running. Inference uses a local Ollama
endpoint and accepts installed local GGUF or MLX `safetensors` models that
advertise architecture and tool support (cloud-backed models remain rejected).
The following Git settings select installed models per repository.

```sh
git config review.localModel gemma4:latest
git config review.localSecondModel gemma4:latest
git config review.verifier ollama:gemma4:latest
```

The last setting configures the **targeted fix verifier**. For full reviews,
the runner checks the installed architecture to identify the model's lineage
for cycle accounting. Pass `--model NAME` to override either model for one run.

`--repo PATH` selects the repository without switching branches. The runner fetches
the PR head/base, sends the complete diff, supplies as many of the first three source excerpts as fit, and allows only read/search against the
frozen head. Supplied context is labelled as runner-provided, never as model-requested tool calls. It never edits source, runs repository commands supplied by a model,
or activates hooks/skills. Model output and provenance stay under the repository's
common Git directory in `local-reviews/`. Source is sent only to a loopback Ollama
HTTP endpoint; proxies and redirects are disabled. One local review runs at a time
across repositories to avoid simultaneous large-model loads.

Default context is 131,072 tokens for both models (sized for the reference deployment's 128 GiB review host) with a conservative byte-based admission budget;
131,072 is also the maximum (further capped by the installed model's context length); `--context` can only lower it, down to 16,384.
Generation and model-requested tools share one deadline (`--budget`, default
1,800 seconds, maximum 3,600). The clock starts after setup and stops before
posting. At expiry the runner interrupts the current call, records the local
run as UNREVIEWED and exits 2. A late reply cannot publish a verdict.
Context overflow, missing source context/inspection, incomplete generation, malformed output,
and tool/time exhaustion fail as UNREVIEWED. If no excerpt fits, the reviewer must use a read tool before returning a verdict. No truncated full diff earns a pass.

Run the outage checks offline with
`python3 -m pytest -m chaos tests/test_review_local.py tests/test_review_gate.py -q --no-cov`.
They simulate a stalled reviewer, late replies, a tool batch that runs out of time,
and an unavailable provider. They also check that an explicitly chosen alternate
can finish an ordinary review while a sensitive change still needs independent coverage.

Review without `--record` first when trying a new model. `--record` uses the provenance-aware gate in the runner checkout and explicitly posts
through the canonical gate renderer. Before posting, the runner rechecks the
PR head, target branch name and its live tip, including after waiting for the
PR lock. If any changed, rerun the review.
Exit codes: 0 = CLEAN, 1 = FINDINGS, 2 = UNREVIEWED/error. A CLEAN exit does
not itself assert CI green, family coverage, readiness, or authorization to merge.
Assess findings independently and follow the normal gate/disposition workflow.

The [cycle count](github-workflow-conventions.md#round-cap) is advisory by
default. Completed local reviews count toward spending even when unposted.
The ledger counts the local run and its posted receipt once. If the cap is
enabled, an operator can authorize one more cycle with a bounded comment grant.
Pass `--review-cycle-grant COMMENT_ID` to use that grant.

Local and hosted reviewers share a PR lock for coordination. Local inference
runs in a separate execution slot, so a hosted request cannot join a local
run. Honor operator pauses. A local run does not resume paused sweeps.

For a shared shortcut, set `git config alias.review-local "!ABSOLUTE/PATH/TO/scripts/dev/review-local.sh"`.
The canonical gate is imported from the runner checkout, never from the PR being reviewed.

Qwen is opt-in: `git review-local --pr NUMBER --model qwen3-coder-next-64k:latest`.
The installed Qwen model repeated identical tools in the initial pilots; Gemma completed
a full review of #2585. Repeating an identical tool more than twice fails UNREVIEWED.
Tool messages follow the [Ollama API](https://docs.ollama.com/capabilities/tool-calling).
