# Inference Hosts Reference

**Status:** Current reference for how an operator configures which models
UNITARES may ask, as the code in this repository defines it.

This page covers the operator's side: the inference hosts file, the dialectic
reviewer's host list, and the agent orchestrator's launch profiles. Other
documents cover the rest:

- [Ask another model](../guides/CONSULT.md): using `consult`, and turning on a
  local model or the subscription CLIs.
- [Model settings](../manual/03-running-the-server.md#39-model-settings): the
  local endpoint's settings, and how the server decides what counts as local.
- [Model calls](../integration/INTENT_MAP.md#model-calls): which tool to use,
  and `consult`'s routing and failover rules.
- [Build lane](agent-orchestrator-build-lane.md): the `build.claude` profile.
- [Open items](../proposals/active/inference-hosts-config-v0.md): what is
  designed and not built, and a map from the section numbers code comments cite.

"Merged" is not "enabled": the hosts file, the orchestrated reviewer and launch
profiles are each off until an operator sets them.

## Rules that hold everywhere

- **The operator orders; the system only shortens.** Where a list of hosts is
  configured, the code may skip a host for a named reason. It never adds one,
  reorders the list, or picks by cost, speed, quality or past verdicts. There is
  no router.
- **No metered default.** A metered host is used only when an operator names it.
- **No silent privacy change.** A request for local privacy is refused, never
  sent, when the endpoint is not local. Callers that have no privacy argument
  (check-in coaching, knowledge synthesis, the local reviewer, the local resident
  runner) count as local.
- **No secret values in configuration.** The hosts file and profile spawns name
  the environment variable that holds a key, never the key. A raw reviewer spawn
  still carries the value of the MCP bearer token, which is one reason to use
  [launch profiles](#launch-profiles).
- **A model's answer is evidence, not authority.** It does not lower risk,
  override a verdict, or count as peer review.
- **Only operator-controlled files declare hosts.** A tool argument, a project
  file or a peer server cannot add one. UNITARES does not use MCP sampling, and
  does not call a peer server's hosts.

## The inference hosts file

`UNITARES_INFERENCE_HOSTS_FILE` names a YAML file. Without it, built-in defaults
apply. `src/inference_config.py` parses it.

```yaml
version: 1
hosts:
  hf:router: { enabled: false }   # switch a built-in host off
jobs:
  consult.thorough:   { prefer: [claude:host-adapter, codex:host-adapter] }
  dialectic_reviewer: { prefer: [codex:host-adapter, claude:host-adapter] }
```

**Built-in hosts** are `ollama:local`, `hf:router`, `claude:host-adapter`,
`codex:host-adapter`, `antigravity:host-adapter`, `hermes:host-adapter`,
`muse:host-adapter`, `grok:host-adapter` and `opencode:host-adapter`. The file can set a built-in's
`enabled` and `family`, and list it in jobs. It cannot change how one runs.

- `enabled: false` stops `consult`, `delegate_inference`, `call_model` and the
  orchestrated reviewer's list from using that host. Internal local callers (the
  in-process reviewer, check-in coaching, knowledge synthesis) do not read it for
  `ollama:local`; unset `UNITARES_MODEL_ID` to stop those.
- `family` affects `consult`. The reviewer ignores it.

**Jobs** are a closed set:

| Job | Read by | Most hosts |
|---|---|---|
| `consult.thorough` | Both tools skip `explicit_only` entries for automatic calls. `consult` walks the remaining list. `delegate_inference` takes the first enabled, supported entry regardless of family and never tries another host. | 7 |
| `dialectic_reviewer` | the orchestrated dialectic reviewer | 3 |
| `pr_review` | nothing yet; the review gate has its own settings | 4 |

Without a `consult.thorough` job, the server picks a host only when exactly one
is eligible. With several, the agent must name one. The routing details are in
[Model calls](../integration/INTENT_MAP.md#model-calls).

To keep a host available by name while excluding it from automatic selection,
list it under both `prefer` and `explicit_only` in the `consult.thorough` job.

```yaml
version: 1
jobs:
  consult.thorough:
    prefer: [claude:host-adapter, codex:host-adapter, antigravity:host-adapter]
    explicit_only: [claude:host-adapter]
```

Only this job accepts `explicit_only`. It defaults to an empty list and must
contain distinct entries from `prefer`. Automatic consultations, including
failover, and unpinned delegations use the remaining order. If none remain,
no host is selected automatically. Explicit `host_id` and council `host_ids`
requests still follow the existing access rules. A client that supplies a
default host ID makes an explicit request.

Upgrade the server and orchestrator profile reader before adding the field.
Older readers reject the file. Before rolling back either reader, remove the
field. To keep the host out of automatic routing, also remove it from `prefer`
in the same update. Older versions will then refuse a named consultation with it.
If every preferred host requires a named request, keep the nonempty `prefer`
list and set `enabled: false` on those hosts before downgrading. This also
disables named calls and affects other jobs using those hosts. Postpone the
downgrade if those calls must remain available.

**Projects** (`projects:`) lists the git checkouts a `consult` host may read, by
absolute path. None is listed by default. The rules are in
[Let Claude or Codex read a project](../guides/CONSULT.md#let-claude-or-codex-read-a-project).

**Declared hosts** (`external:<operator>/<name>`, kind `openai_http` or `cli`) are
parsed and validated, but nothing can call one yet. A job that lists one skips it.
Their `egress_class` and `may_approve` fields have no effect until then.

**Families** are `anthropic`, `openai`, `google`, `meta`, `zhipu`, `xai`, `other:<slug>`
and `unknown`. A family belongs to the model served, not to the host. When
`consult` picks the host itself, it skips hosts of the caller's own family; when
that family is not known, none is skipped. Naming a host (`host_id` or `host_ids`)
does not apply this rule, so a caller can ask its own family. `other:<slug>` names are not coordinated between operators, so
do not treat two of them as proof of independence.

**Errors fail closed.** The file must be a regular file owned by the server's
user and not writable by group or others. A file that does not load (bad syntax,
an unknown or duplicate field, an unknown family or job, a job naming an
undeclared host, something that looks like a credential) makes every job it would
configure refuse with the line or field at fault. The server does not fall back
to the defaults, because that could re-enable a host the operator switched off.
For the same reason `hf:router`, and a configured endpoint that is not local, are
refused; a local endpoint still answers.
The doctor's `inference_hosts_file` check prints what loaded.

The file is re-read when it changes. The reviewer's launch profile is an
exception: see [Freshness](#freshness).

## The dialectic reviewer's hosts

By default an in-process reviewer uses the local model. The orchestrated reviewer
(`UNITARES_DIALECTIC_ORCHESTRATED_REVIEW=1`) can ask stronger hosts. It is a
separate process under `agents/dialectic_reviewer/`.

**Its list** comes from the `dialectic_reviewer` job. Without that job it comes
from `UNITARES_DIALECTIC_REVIEWER_HOSTS` (comma-separated, at most three), or else
`UNITARES_DIALECTIC_REVIEWER_HOST` (one host). Names are `codex`, `claude`,
`antigravity` and `external`. Hosts the file switches off are removed.

`external` is one OpenAI-compatible server, set by
`UNITARES_DIALECTIC_EXTERNAL_BASE_URL`, `_MODEL` and `_API_KEY_ENV` (the key
variable's name). It can be named in the two settings above, not in the job.

**How the list is walked:**

- A host that does not answer (error, timeout, nonzero exit, empty reply) moves
  to the next one.
- A host that answers ends the list, even if its reply cannot be parsed. A repair
  attempt goes to the same host. An unparsed reply may be an objection, so it is
  never traded for another host's approval.
- The first listed host to answer is pinned for the rest of the session. If it
  fails later, that round can object but not approve; the list does not restart.
- After the list, the local model runs as the floor.

**Who may approve.** An approval stands only when its provenance says
`vouched: true`. A listed host that answered sets it. So does the local model when
no list is configured at all. Everything else, a missing field included, is
withheld and the reviewer abstains. So with a list configured, the local model may
object but not approve in the orchestrated reviewer.

**A configured list also stops the in-process reviewer.** When any host is listed,
or the list cannot be resolved, the in-process local reviewer does not stand in: a
review nobody claims waits for facilitation. Setting a list without
`UNITARES_DIALECTIC_ORCHESTRATED_REVIEW=1` therefore leaves such reviews waiting,
and so does a failed dispatch. Automatic recovery of a paused agent follows the
same rule: when no peer is available it asks the local model, which may object,
but its approval is recorded as withheld and does not release the agent.

**The local model is never a listed host:**

- In `UNITARES_DIALECTIC_REVIEWER_HOSTS`, naming it makes the list invalid.
- `UNITARES_DIALECTIC_REVIEWER_HOST=local` means "no list", so the local model is
  the reviewer and can approve.
- In the `dialectic_reviewer` job, it is dropped and the other hosts are used.

An `external` host is refused when it can reach a local address by any spelling, or
is the configured local endpoint, because it could be the local model under another
name. A strong model on the operator's own network therefore cannot approve yet.

**An invalid list calls no host.** The same holds when the hosts file does not
load, or when a job leaves no host the reviewer can call. The orchestrated
reviewer's local model then answers without approval authority.

**Each verdict records** the list, every attempt with its outcome, the answering
host and its declared family, `vouched`, `vouched_by` and `authorized_by`, and a
digest of the host order, the Claude model and the external URL and model. Each
reconsideration round records its own.

Each listed host after the first adds its timeout to the reviewer's lifetime cap
(420 s by default for the CLIs, 180 s for `external`).

## Launch profiles

The agent orchestrator can start processes in two ways. A **raw spawn** takes a
command, arguments and environment from the caller. A **profile spawn** names a
profile the operator defined and fills in only the variables it declares.

Profiles exist because a command allowlist does not bound a caller who holds the
orchestrator's token: `env`, the working directory or an extra flag can make an
allowed command run other code, or send a secret elsewhere.

**What profiles protect against:** a relay passing on input an attacker
influenced, and a holder of the bearer token alone. They do not bound a process
running as the operator's user, or a holder of the node's Erlang cookie.

**Turning them on:**

| Setting | Where | Meaning |
|---|---|---|
| `AGENT_ORCHESTRATOR_PROFILES_FILE` | orchestrator | The JSON profiles file. Its owner must be the orchestrator's user; neither it nor its directory may be writable by others |
| `AGENT_ORCHESTRATOR_PROFILES_GENERATE=1` | orchestrator | `scripts/ops/orchestrator-profiles.py` owns the whole file and rewrites it. Do not set it for a hand-written file |
| `AGENT_ORCHESTRATOR_RAW_SPAWN` | orchestrator | `allow` or `deny`. Unset, it is `deny` whenever a profiles file is named, even one that is missing or broken, and `allow` otherwise |
| `UNITARES_ORCHESTRATOR_PROFILES=1` | governance server | Send profile spawns instead of raw ones |

The file format, the order in which the child's environment is built, request
validation and admission limits are documented in
`elixir/agent_orchestrator/lib/agent_orchestrator/profiles.ex`. The generator's
inputs and the profiles it writes are documented at the top of
`scripts/ops/orchestrator-profiles.py`: `host.*`, `dialectic.reviewer`,
`council.*`, `build.claude` and `adopt.codex`. A lane whose CLI or directory is not
configured is left out.

**To move an existing install:** deploy the orchestrator and lease plane with the
profiles file and an explicit `AGENT_ORCHESTRATOR_RAW_SPAWN=allow`; switch every
caller to profiles; then remove the `allow`. The doctor warns while it stands.

**Rules for a profile, and for adding one:**

- It fixes everything that changes what runs. It takes no prompt and no model on
  the command line: a small client reads them from declared variables and hands the
  prompt to the CLI.
- For a metered host, the profile fixes the model or lists the allowed ones.
- A directory a caller may name is resolved and accepted only under roots the
  profile fixes.
- **The reviewer takes only a session id.** It reads the thesis, evidence and
  parent from the session record, and its host list is fixed in the profile. A
  caller who could supply those could get a verdict on invented evidence.
- A profile that starts codex keeps codex's confinement: denied reads outside its
  workspace, no MCP servers, hooks, plugins or apps, and a refusal to run when
  administrator configuration exists.
- Secrets are bound to the profile by variable name, and must exist in the
  orchestrator's own environment. A profile whose secret is missing is
  `unconfigured` and refuses to start; the others still work.
- Environment variables are not secret from other processes of the same user.

**A refused profile spawn is the result.** Callers never fall back to a raw spawn
or to running the work in-process. A dialectic session whose reviewer is refused
waits for facilitation.

**One token starts any profile.** A holder can start a review the session already
needs, get an answer to their own prompt within a host or council lane's
confinement, or spend a subscription's quota up to the profile's limits. Where
`build.claude` or `adopt.codex` is configured, they can also start a lane that
writes files; read
[what the build lane does not bound](agent-orchestrator-build-lane.md) before
turning it on. This is accepted for a single-operator install. Keep the limits low
on anything metered.

### Freshness

A profile fixes where secrets are sent, so an outdated one is an outdated policy.

- When the generator owns the file, the orchestrator reruns it at start and every
  minute from the inputs recorded in `<file>.inputs.json`. It refuses profile
  spawns until the first run succeeds, and while the last run failed or overran, or
  left a file that does not load.
- A hand-maintained file is not regenerated. If a replacement does not validate,
  the last good set stays in force and the error is reported.
- The reviewer profile's host list is resolved when the file is generated, so a
  change to the inference hosts file reaches the reviewer at the next regeneration.
- `/v1/health` on the orchestrator (with the bearer) reports the loaded file and
  its state. The doctor's `orchestrator_profiles` check compares the loaded digest,
  the file on disk and a fresh generation.

## Changing this area

- **Renaming a setting:** add the old name to `SETTING_ALIASES` in
  `src/local_inference_env.py` with the release that removes it. A test fails once
  `VERSION` reaches that release. A name that never shipped gets no alias.
- **The local-model review used by automatic recovery has a 45 s limit**
  (`llm_assisted_dialectic`), while one local call has measured 43 to 70 s. Do not
  make that path slower.
- **Adding a local-model setting:** make sure it reaches every process that reads
  it: Compose, the LaunchAgent template and the reviewer dispatcher. Never forward
  a key's value to a spawned process.
- **Host names, timeouts and provenance keys** are listed in both `src/` and
  `agents/`, because agents may not import `src`. Contract tests hold the copies
  together.
- **The files that decide approval** (`reviewer.py`, `host_list.py`,
  `host_backends.py`) need two reviewer families; `scripts/dev/review_policy.json`
  has the list.
- **Do not route the reviewer through `delegate_inference`.** It is itself an
  orchestrator child and would start a second one.
- **Cooldowns are kept per runner on purpose.** The server uses Redis and the pull
  request review gate uses a file in its checkout, because each may not be able to
  reach the other's store.
