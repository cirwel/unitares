# Inference hosts and jobs from one operator file (v0)

**Status:** Built (partial): the hosts file, the `consult.thorough` and
`dialectic_reviewer` jobs, and launch profiles are built. Declared hosts, the
review gate's job and the retirement of raw spawns are not.

- **What is true now:** [Inference Hosts Reference](../../operations/inference-hosts-reference.md).
- **The original design:** `git show 92efe8b4f:docs/proposals/active/inference-hosts-config-v0.md`.
  The operator accepted it on 2026-10-15.

This page also holds the open items and section maps of two related designs:
[one local model endpoint](local-inference-one-endpoint-v0.md) and
[dialectic reviewer hosts](dialectic-reviewer-hosts-v0.md).

## Open items

### Hosts and jobs

| Item | Condition | Source |
|---|---|---|
| **Declared hosts** (`openai_http`, `cli`) | Validated by the parser, callable by nothing. Each declared `cli` host becomes a generated profile with its secrets bound by name, tools off and no session persistence, and an isolated `HOME` (or `claude --bare`) and `CODEX_HOME`: with the operator's `HOME`, a CLI pointed at a third party can fall back to the operator's own login and send it there. Evidence needed: a declared host answers end to end and receives neither the operator's keys nor logins | hosts 2.2, 2.5, step 4d |
| **`egress_class`** | Decided: it bounds what a host may receive, and a host whose retention terms are unstated is `public_only`. Must be enforced, and shown by `list_inference_hosts`, in the change that makes declared hosts callable. A host listed for dialectic review must admit agent work, so a `public_only` host cannot be listed there. Pinning a host skips only the family exclusion, never this check. For pull requests, what counts as public follows the visibility of the repository under review | hosts 2.3, 2.7, 6, 7.1, 7.2; reviewer 2.2 |
| **Switching off `ollama:local` and `hf:router`** | `enabled: false` is accepted for them and has no effect. Make standard `consult` and `call_model` honour it | hosts 2.2 |
| **Discovery and results** | `list_inference_hosts` was to show `enabled` and the jobs that use each host. `consult` results were to carry `model_declared` when a host reports no model, and `independence: unverified` when the caller's family is unknown | hosts 2.4, 2.7 |
| **`may_approve` on declared hosts** | Defaults to false. Must take effect when the reviewer can call declared hosts. The single `external` settings then become an alias for one entry | reviewer 2.2, 2.4 |
| **Provenance of the configuration** | Each call was to record the operator principal, the credential's variable name and a digest of the loaded file. The digest is computed but not recorded | hosts 2.8 |
| **`pr_review` job** | The review gate reads a tracked repository file, collects distinct families in order up to the number `review_policy.json` requires. `review_providers.json` becomes an alias. Keep the gate's current author exclusion, including its refusal on sensitive paths when authorship is unknown; it is newer and stricter than decision 7.3 | hosts 2.4, step 5 |
| **Self-hosting documents** | An example hosts file, `.env.example` and Compose entries, and JSON Schemas for both files | hosts step 4e |

### Launch profiles

| Item | Condition | Source |
|---|---|---|
| **Retire raw spawns** | After a soak with non-zero spawn counts per profile and zero fallbacks, remove `cmd_allowlist` and the raw path. An effect proposed before the move and replayed after it must be refused, not run raw. A raw reviewer spawn carries the MCP bearer's value in its request, which a profile spawn does not | hosts step 4c |
| **Tokens per caller** | One bearer starts any profile. Scoping profiles to separate tokens was left for later | hosts 2.5 |

### The dialectic reviewer

| Item | Condition | Source |
|---|---|---|
| **Cooldowns** | The reviewer neither records nor reads them, so it spends a full timeout on a host known to be out of quota. Key them by host and credential. Forward the Redis location to the reviewer as configuration. If Redis cannot be read, continue without them and record a warning | reviewer 2.5, step 2 |
| **Independence from the paused agent** | Not checked: an agent can be reviewed by its own family. Resolve the paused agent's family from an adapter-recorded or substrate-recorded model first and its self-declared `model_type` last, record the source, skip a host of that family, and withhold an approval whose served family turns out to match. Where a host reports the model it used and that model's family differs from the declared one, record it and withhold any approval | reviewer 2.3, step 3; hosts 2.3 |
| **Does an approval count when a family is unknown?** | For the operator. Recommended: count it, recorded as `independence: unverified`, and revisit with data; withholding would mean an agent with an unrecognised model can never be released by review | reviewer 7.3 |
| **Which local review paths follow the approval rule** | With hosts listed, `request_review` does not let the local model approve. `reviewer_mode='llm'` does not check the list. Bring it under the same rule | reviewer 2.2 |
| **Hosts that serve several families** | Such a host must pin a model or count as `unknown`, and a different pinned model takes that model's family. Antigravity is `unknown` to the reviewer and `google` by default in the hosts file, and the reviewer ignores the file's `family`. Settle this with the independence work | reviewer 2.3; hosts 2.4 |
| **Should a no-list install's local model keep approval authority?** | It does today, so such an install can still clear a paused agent. A probe on 2026-07-02 showed the local model used then affirming a planted flaw | reviewer 6 |
| **Retire the older list settings** | `UNITARES_DIALECTIC_REVIEWER_HOSTS` and `_HOST` were to become expiring aliases of the job. No expiry is set | reviewer 2.1; hosts step 3 |
| **Before changing the live host order** | Re-read each host's results and failure reasons from provenance | reviewer 5 |

### The local endpoint

| Item | Condition | Source |
|---|---|---|
| **An API key for the endpoint** | Not supported. Add one shared client and `UNITARES_MODEL_API_KEY_ENV` together. An external endpoint with a key must use `https` unless `UNITARES_MODEL_ALLOW_INSECURE_HTTP=1`. With no key, send a fixed placeholder, so the OpenAI library does not pick up a stray `OPENAI_API_KEY` and send it elsewhere. Model listing and the doctor must send the key too. The key's value must also be in the orchestrator's own environment, or the reviewer's calls fail authentication. Compose installs must use the default name `UNITARES_MODEL_API_KEY`, because Compose cannot forward a name chosen at run time | endpoint 2.2, 2.3, 2.6, step 2 |
| **Drop Ollama's native route** | Only after structured answers through `response_format` match or beat it on the reviewer's real prompts. Constrained decoding with thinking off once returned valid objects with every field empty | endpoint 5.1 |
| **External use by callers with no privacy argument** | Always refused today. `UNITARES_MODEL_ALLOW_EXTERNAL=1` was designed as the operator's explicit permission. It must not change the classification, or affect `consult` | endpoint 2.3.1 |
| **A configurable fallback endpoint** | `UNITARES_MODEL_FALLBACK_*`; unset, the Hugging Face router as today. One primary and one fallback, never a router. `consult`'s route checks must accept the resolved routes in the same change | endpoint 2.4, step 3 |
| **Availability from `GET {base}/models`** | The registry still probes a socket. An external endpoint needs a longer budget than 0.5 s | endpoint 2.5, step 3 |
| **`call_model` contract change** | Designed to accept `cloud_allowed` and a `fallback` provider. `call_model` has since been deprecated, so check whether this is still wanted before building it | endpoint step 5 |
| **Test a second server** | Pass against one non-Ollama server (vLLM or llama.cpp) in CI or a recorded run before claiming any OpenAI-compatible server works | endpoint 5.2 |

A comparison tool, and models that take part as identified agents, are open items
of the earlier [delegation proposal](../archive/inference-delegation-capability-registry-v0.md).

## Section map

Code comments cite these designs by section or step.

| Design | Section or step | Now |
|---|---|---|
| Hosts | 1, 5, 6 | Original only |
| Hosts | 2.1 to 2.4, 2.9, steps 1 and 2 | [The inference hosts file](../../operations/inference-hosts-reference.md#the-inference-hosts-file) |
| Hosts | 2.5, steps 4, 4a and 4b | [Launch profiles](../../operations/inference-hosts-reference.md#launch-profiles) |
| Hosts | 2.6 | [Changing this area](../../operations/inference-hosts-reference.md#changing-this-area) |
| Hosts | 2.7 | [Interface contract](../../INTERFACE_CONTRACT.md#thorough-consultation-failover) |
| Hosts | 2.8, 3 | [Rules that hold everywhere](../../operations/inference-hosts-reference.md#rules-that-hold-everywhere) |
| Hosts | Step 3 | [The dialectic reviewer's hosts](../../operations/inference-hosts-reference.md#the-dialectic-reviewers-hosts) |
| Hosts | Steps 4c, 4d, 4e and 5 | [Open items](#open-items) |
| Hosts | 7 Decisions | Applied in the reference and open items. 7.4 lapsed: the operator ended that provider's trial the same day |
| Reviewer | 1, 3, 4 and 7.1 | Original only |
| Reviewer | 5 and 6 | [Open items](#the-dialectic-reviewer) |
| Reviewer | 2.1, 2.2, 2.6, 2.7, step 1 | [The dialectic reviewer's hosts](../../operations/inference-hosts-reference.md#the-dialectic-reviewers-hosts) |
| Reviewer | 2.3 to 2.5, steps 2 to 4, 7.3 | [Open items](#the-dialectic-reviewer) |
| Reviewer | 7.2 | Decided 2026-10-04: any listed host that may approve can approve, not only the first |
| Endpoint | 1, 3 and 4 (order of work) | Original only |
| Endpoint | 5.1 and 5.2 | [Open items](#the-local-endpoint) |
| Endpoint | 6 | [Changing this area](../../operations/inference-hosts-reference.md#changing-this-area) |
| Endpoint | 2.1, 2.3, steps 1 and 4 | [Model settings](../../manual/03-running-the-server.md#39-model-settings) |
| Endpoint | 2.1.1, 2.1.2, 2.6 | [Changing this area](../../operations/inference-hosts-reference.md#changing-this-area) |
| Endpoint | 2.2, 2.3.1, 2.4, 2.5, steps 2, 3 and 5 | [Open items](#the-local-endpoint) |
| Endpoint | 7 Decisions | Applied: the setting names, no default model, and no built-in trust of Tailscale's address range |
