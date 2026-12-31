# unitares-sdk

Python client and agent harness for [UNITARES](https://github.com/cirwel/unitares):
identity binding, check-in receipts, shared memory, self-recovery, and
lease-plane attestations for long-running AI agents. Use `GovernanceClient`
(or `SyncGovernanceClient`) from any Python runtime, or subclass
`GovernanceAgent` to run a **resident** — an operator-registered daemon or
scheduled process whose identity survives restarts.
[Sentinel](https://github.com/cirwel/unitares/blob/master/agents/sentinel/agent.py)
is the shipped reference implementation.

## Install

```bash
pip install unitares-sdk
```

To install the SDK as it shipped with a specific server release, use the Git
URL instead:

```bash
pip install "unitares-sdk @ git+https://github.com/cirwel/unitares@v5.2.0#subdirectory=agents/sdk"
```

Replace `@v5.2.0` with another server release tag only after checking the
[compatibility map](https://github.com/cirwel/unitares/blob/master/docs/COMPATIBILITY.md).
Pin a commit SHA when reproducing a specific development build.

Or from a checkout of the [unitares repo](https://github.com/cirwel/unitares):

```bash
pip install -e agents/sdk
```

> **Releases are tag-driven.** Pushing an `sdk-v*` tag whose version matches
> `version` in `pyproject.toml` runs `.github/workflows/publish-sdk.yml`, which
> builds and uploads via PyPI Trusted Publishing — OIDC, no API token. The SDK
> carries its own version series, independent of the server's. See the
> [release process](https://github.com/cirwel/unitares/blob/master/docs/operations/RELEASE_PROCESS.md).

Links in this file are absolute on purpose: `pyproject.toml` uses it as the
package `readme`, so PyPI renders it outside the repo and relative paths 404.

The package is standalone — it talks to a UNITARES server over MCP/REST and
never needs the server codebase importable. Fully typed (`py.typed`).

## The 30-line resident

```python
from pathlib import Path
from unitares_sdk.agent import CycleResult, GovernanceAgent
from unitares_sdk.client import GovernanceClient


class MyResident(GovernanceAgent):
    def __init__(self):
        super().__init__(
            name="MyResident",
            mcp_url="http://127.0.0.1:8767/mcp/",
            persistent=True,               # requires roster registration — see below
            refuse_fresh_onboard=True,     # explicit bootstrap required
            cycle_timeout_seconds=60.0,    # hard cap on one cycle
            log_file=Path("/tmp/my_resident.log"),
            max_log_lines=10_000,
        )

    async def do_scan(self, client: GovernanceClient) -> int:
        # Your work goes here. Returning 0 means "nothing to do this tick".
        return 1

    async def run_cycle(self, client: GovernanceClient) -> CycleResult | None:
        # Return a CycleResult to trigger a check-in, or None to skip.
        count = await self.do_scan(client)
        if count == 0:
            return None
        return CycleResult(
            summary=f"scanned {count} items",
            complexity=0.2,
            confidence=0.9,
        )


if __name__ == "__main__":
    import asyncio
    asyncio.run(MyResident().run_forever(interval=60))
```

### Register the name first

**Before the first run**, add the agent's name to the governance server's
`UNITARES_RESIDENTS` roster and restart the server:

```
UNITARES_RESIDENTS=MyResident            # comma-separated; empty by default
```

On the Docker Compose install, put that line in the checkout's `.env` and
recreate the server with `docker compose up -d governance-mcp`; a plain
`restart` keeps the old environment.

This is not optional bookkeeping. `persistent` and `autonomous` are
*privileged* tags: the server grants them only at mint, and only when the
name being minted is on that roster. An identity **cannot assign them to
itself afterwards**, so a resident bootstrapped under an unlisted name is not
protected from auto-archive and cannot be upgraded in place — the only fix is
to register the name and bootstrap a fresh identity.

The roster is empty by default and never ships a fleet, so a fresh install
has no named residents until you declare yours.

### First run

`UNITARES_FIRST_RUN=1 python my_resident.py` — this mints the identity and
stores its UUID anchor at `~/.unitares/anchors/myresident.json`. Every
subsequent run resumes that anchor automatically. Never delete anchors: if
you do, set `UNITARES_FIRST_RUN=1` again to re-bootstrap (you will get a new
UUID).

If the name was not on the roster, the mint raises
`ResidentRegistrationRefused` with the exact remedy rather than starting an
agent that quietly is not a resident. The server reports what happened in
`OnboardResult.resident_registration`:

```python
{"status": "not_on_roster",       # or: registered | no_roster_configured
 "requested_name": "MyResident",
 "granted_tags": ["ephemeral"],
 "required_tags": ["persistent", "autonomous"],
 "roster_env": "UNITARES_RESIDENTS",
 "detail": "..."}                 # actionable remedy
```

Pass `persistent=False` for an ordinary long-running agent that does not need
resident semantics; no roster entry is required for that.

## Extension points

The base class handles MCP connect, identity resolve, check-in,
heartbeat, log rotation, state persistence, and graceful shutdown.
Override these to extend behavior:

| Hook | When | Signature | Return |
|---|---|---|---|
| `run_cycle(client)` | Each iteration. The only required override. | `(client) -> CycleResult \| None` | `CycleResult` or `None` |
| `on_after_checkin(client, checkin_result, cycle_result)` | After each assessed check-in, even on pause/reject. Not for a replay (`CheckinReplay`) or a check-in the server recorded without assessing (`CheckinRecorded`): neither carries a verdict. Use for receipt or metric logging, state writes, and custom telemetry that needs the server response. | All three args typed via `unitares_sdk.models`. | `None` |
| `on_verdict_pause(client, checkin_result, cycle_result)` | When the server returns a `pause` policy action (`verdict`). Use for self-recovery. | Same arg signature as `on_after_checkin` for consistency. | `True` to retry the check-in once; `False` to let `VerdictError` propagate. |

Hook exceptions are logged and swallowed — a broken hook cannot take
down a cycle. `asyncio.CancelledError` always propagates.

Do **not** override `_ensure_identity`, `_handle_cycle_result`, or
`_send_heartbeat` — those are load-bearing and change across versions.

## Constructor reference

| Parameter | Type | Default | Purpose |
|---|---|---|---|
| `name` | `str` | required | Agent display name; drives anchor path (`~/.unitares/anchors/<name_lower>.json`). |
| `mcp_url` | `str` | `http://127.0.0.1:8767/mcp/` | Governance MCP endpoint. |
| `persistent` | `bool` | `False` | Stamp the `persistent` + `autonomous` tags on fresh onboard. Set `True` for long-running residents. |
| `refuse_fresh_onboard` | `bool` | `False` | Require `UNITARES_FIRST_RUN=1` to mint a new identity. Set `True` to prevent silent ghost-forks. |
| `cycle_timeout_seconds` | `float \| None` | `None` | Hard cap on a single `run_once` / `run_forever` iteration. MCP's anyio task group can hang on `session.initialize` if the server flakes — use 60–120s. |
| `log_file` | `Path \| None` | `None` | Log file to auto-trim after each cycle (in both `run_once` and `run_forever`, in a `finally` block so it fires on error and timeout too). Leave unset if launchd / logrotate owns rotation. |
| `max_log_lines` | `int` | `10_000` | Trim threshold for `log_file`. |
| `state_dir` | `Path \| None` | `<repo>/data/<name_lower>` | Default directory for state persistence. Used when `state_file` is not set. |
| `state_file` | `Path \| None` | `None` | Explicit cross-cycle state path. Takes precedence over `state_dir / "state.json"` when set. |
| `parent_agent_id` | `str \| None` | `None` | Forked-from UUID. Forwards to server on fresh onboard. |
| `spawn_reason` | `str \| None` | `None` | Registered values: `subagent`, `dialectic_reviewer`, `dispatch`, `compaction`, `explicit`, `new_session`. Unknown values are accepted but receive no live-parent exemption. |

## Lifecycle shapes

- **Daemon:** `asyncio.run(agent.run_forever(interval=60))` — loops
  forever with heartbeats when idle. Reference:
  `agents/sentinel/agent.py`.
- **Scheduled:** `asyncio.run(agent.run_once())` under launchd /
  systemd cron.

Both shapes respect `cycle_timeout_seconds` and auto-trim `log_file`.

## State persistence

- `self.save_state(d: dict)` and `self.load_state() -> dict` let your
  `run_cycle` carry data across iterations. Writes are atomic
  (`os.replace`).
- Non-JSON-serializable values (e.g. `datetime`, `Path`) are coerced
  to their `str()` representation on save rather than raising
  `TypeError`. You get a lossy round-trip, not a silent state-write
  failure.

## Identity rules

1. The agent's first MCP call (`onboard` or `identity`) is the sole
   source of identity. Do not set identity out-of-band.
2. UUID is the ground truth. `client_session_id` and
   `continuity_token` are cache keys for ephemeral clients; residents
   don't need them.
3. Anchors live at `~/.unitares/anchors/<name_lower>.json`. One
   anchor per host per role. The file contains `agent_uuid` and is
   written atomically.
4. Never silent-swap an identity. If the anchor is missing and
   `refuse_fresh_onboard=True`, `_ensure_identity` raises
   `IdentityBootstrapRefused` — the operator must explicitly set
   `UNITARES_FIRST_RUN=1` once to mint a new one.

## Hosted ordinary executions (not resident anchors)

For an execution whose start is verified by its host, see the
[tested hosted-execution example and failure contract](https://github.com/cirwel/unitares/blob/master/agents/sdk/examples/HOSTED_EXECUTION.md).
It uses this SDK's automatic session threading and `onboard(retry=False)` to
avoid automatic retransmission of an uncertain fresh mint. It does not install
host callbacks or establish hosted-dot execution boundaries; unknown boundaries
must not onboard. Resident registration is a separate operator action.

## Identity-bound lease calls

`LeasePlaneClient` accepts `identity_proof=<continuity_token>` on `acquire`,
`renew`, `heartbeat`, `release`, `handoff_offer`, and `handoff_accept`. Before
each mutation it exchanges that credential with governance for a short-lived
`lat.v1` attestation bound to the exact method, path, and serialized request
body. Only the attestation travels in `X-Unitares-Identity-Proof`; neither proof
is persisted in the request body. Remote governance exchanges require HTTPS;
plain HTTP is accepted only on loopback or for an explicitly listed internal
hostname. A caller may pass an already-minted `lat.v1` token, but it is
single-use: `acquire_with_retry` requires `identity_proof_factory` so every
attempt receives a fresh token. `hybrid` mode
supports mixed-version upgrades; `attestation` mode fails closed on raw proofs.
The SDK does not forward a continuity credential when exchange fails unless an
operator deliberately sets `identity_legacy_fallback=True` in its client config
for that migration window.

## Not in the SDK (on purpose)

- `agents/common/findings.py` and `agents/common/config.py` are
  internal to the reference residents in this repo. If you need
  findings-posting in your own resident, vendor the helper or POST to
  `/api/findings` yourself — the REST contract is the public surface.
- The violation taxonomy is server-owned vocabulary
  (`src/violation_taxonomy.yaml`); consume it via the `/v1/taxonomy`
  endpoint rather than importing server code.
- A hook-driven resident such as a code watcher (sync, one-shot per
  tool-use event) does not need to subclass `GovernanceAgent`; it can use
  `SyncGovernanceClient` directly.

## NeMo Relay integration

`unitares_sdk.integrations.nemo_relay` attaches UNITARES to
[NVIDIA NeMo Relay](https://github.com/NVIDIA/NeMo-Relay), the agent runtime
that owns lifecycle events and tool-boundary middleware for Python, Node and
Rust agents. Install the extra and register the plugin kind:

```bash
pip install "unitares-sdk[nemo-relay]"
```

```python
from nemo_relay import plugin as relay_plugin
from unitares_sdk.integrations.nemo_relay import install

unitares = install()   # registers plugin kind "unitares"
await relay_plugin.initialize(relay_plugin.PluginConfig(components=[
    relay_plugin.ComponentSpec(kind="unitares", config={
        "rest_url": "http://127.0.0.1:8767/v1/tools/call",
        "checkin_every_tool_calls": 20,
    }),
]))
```

What it does, and what it deliberately does not claim:

- **One identity per run.** Each root Relay scope mints a fresh UNITARES
  identity (`force_new=true`), the strict-identity contract's normal path.
  Nested agent scopes share it unless `subagent_identities` is on, in which
  case each becomes a lineage-linked identity with `spawn_reason="subagent"`.
- **Substrate check-ins, not agent reports.** Tool and LLM counts are filed
  every `checkin_every_tool_calls` tool calls and at run end under
  `epistemic_class="substrate_interpretation"`, with no confidence, because
  the integration holds no belief about the work.
- **Outcomes with honest provenance.** Tool errors become `task_failed` and
  guardrail rejections become `tool_rejected` outcome events. They keep the
  server's default `verification_source`; the integration runs inside the
  agent's process, so this is in-band evidence, not an external signal.
  Rejections issued by the integration's own gate are never filed as
  outcomes, so the governor does not grade its own enforcement.
- **An optional effective-action gate.** With the Relay integration's `enforce`
  option on (its default), a conditional-execution guardrail refuses tool calls
  only when the server returned an effective `pause` or `reject`. The server's
  default `UNITARES_POLICY_ACTUATION=observe` posture projects an inferred pause
  to non-coercive guidance, so it never reaches this gate. Operators that set
  the server posture to `enforce` get the historical contestable refusal. The
  gate never touches the network, so its latency is bounded by check-in cadence.
- **Fail-open by default.** A scope the exporter has not bound yet, or an
  unreachable server, allows the call and logs. `fail_closed: true` refuses
  instead.

| Config key | Default | Meaning |
|---|---|---|
| `rest_url` | `http://127.0.0.1:8767/v1/tools/call` | REST tool endpoint of the governance server |
| `timeout` | `10.0` | Seconds per server call, on the worker thread |
| `agent_name` | `relay-run` | Display-name prefix; the run's scope name is appended |
| `checkin_every_tool_calls` | `20` | Substrate check-in cadence within a run |
| `enforce` | `true` | Register the effective-action gate; it does not override the server's policy-actuation posture |
| `fail_closed` | `false` | Refuse tool calls for unbound runs or when the gate cannot resolve its scope |
| `record_tool_failures` | `true` | File tool errors and foreign guardrail rejections as outcome events |
| `subagent_identities` | `false` | Mint a lineage-linked identity per nested agent scope |
| `guardrail_priority` | `100` | Relay guardrail order; lower runs first |

Network calls run on a private worker thread; the Relay subscriber only
enqueues. Tests inject a fake client through `install(client_factory=...)`,
so the integration is exercised without a server; the end-to-end test
against the real runtime skips when the extra is absent.

## Pick up a project with another assistant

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
pull request URL in the text that is not listed. Pull requests need a release
after 0.7.2 or a checkout: `python -I -m unitares_sdk.workspace . resume --help`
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
