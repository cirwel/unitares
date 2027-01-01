# Ask another model

An agent can ask a different model for advice before it commits to something.
The tool is called `consult`. Your agent sends a question and the material to
judge, and gets an answer back in the same session.

Use it when a second pair of eyes is cheap and being wrong is not: a design
before you build it, an assumption nobody has checked, a summary you want
tested.

## What it looks like

These are real answers, captured on 2026-12-21, to a sample plan (shortened
here):

> Our checkout service calls a payment provider's "create charge" endpoint.
> About 1% of calls time out after 10 seconds. I will wrap the call in a retry
> helper: on timeout, wait one second and send the same request again, up to
> three times. If all three fail, show the customer "Payment failed, please try
> again."

One call asked two models at once. Each saw the same text, and neither saw the
other's answer. Each reply opened like this:

> **Codex:** A timeout can hide a successful charge. Retrying with identical
> JSON can charge the customer multiple times. Persist a unique idempotency key
> per logical payment and reuse it across retries and customer resubmissions.

> **Antigravity:** Retrying a timed-out charge without an idempotency key risks
> duplicate charges, because a timeout leaves the outcome unknown and the first
> call may have succeeded. Telling customers "Payment failed, please try again"
> worsens this by prompting manual retries on an already paid order; …

Both caught the double charge. Only Antigravity added that repeated 10-second
waits could tie up the server's threads. The answers took 16 and 30 seconds.

One example shows how it works, not how often it helps.

## Ways to ask

You can say it in plain words, such as "consult another model on this plan", or
have the agent make the call:

| You want | The call |
|---|---|
| A local model's view | `consult(brief="...", purpose="critique")` |
| A strong model from another company | `consult(brief="...", purpose="critique", effort="thorough", privacy="cloud_allowed")` |
| Two or three models at once | `consult(brief="...", purpose="critique", host_ids=["codex:host-adapter", "antigravity:host-adapter"], privacy="cloud_allowed")` |

What to expect:

- **The other model is given only what you paste,** unless you let it read a
  project (below). Put the diff or the text in `brief` (up to 32,000 characters).
- **Your text stays on local models unless the call says otherwise.** An outside
  model is used only with `privacy="cloud_allowed"`.
- **Answers stay separate.** When you ask several models, nothing merges or
  ranks what they say.
- **It is advice.** The server logs who was asked and a fingerprint of the text,
  not the text. To keep an objection attached to the work until someone settles
  it, use `request_review`.

## Turn it on

`consult` needs a model to ask, and UNITARES does not ship one.

### A local model (any install)

Start Ollama, or another OpenAI-compatible server, and give it a model. Then
tell UNITARES which model to use:

- **One-command install (`uvx unitares`):** with Ollama on its usual port, the
  agent names the model when it asks, `consult(model="<your-model>")`. This
  install has no setting for a default model.
- **Docker install:** from your checkout, run

  ```bash
  ./scripts/unitares model
  ```

  It lists the models it finds, saves your choice to `.env`, rebuilds the
  server and checks that the server can reach the model.
- **Source install:** run `./scripts/unitares model --no-docker`. It prints two
  settings, `UNITARES_MODEL_BASE_URL` and `UNITARES_MODEL_ID`. Set them in the
  server's environment and restart it.
- **Homebrew install:** put the same two settings in
  `$(brew --prefix)/etc/unitares/native.env` and restart the server.

To let agents choose a local model in one call, set
`UNITARES_CONSULT_MODEL_HINTS=gemma4:latest,qwen3.8:27b` in the server
environment using IDs from your own installation. Restart and refresh the
client tool list. The first three distinct valid IDs appear as examples in
the `model` description when field descriptions are enabled. Use up to 48
ASCII letters, digits, dots, underscores, colons or hyphens per ID, starting
with a letter or digit. Only name models you want all clients to see.

By default no examples are published. Registration never queries the model
server for hints. Examples neither select a default nor restrict model choice.
If an example becomes stale, pick a served ID from the `MODEL_NOT_SERVED`
response or check `list_inference_hosts`.

Other servers, and which addresses count as local, are in
[Choose a model](../manual/02-install.md#choose-a-model-optional).

### Claude, Codex, Antigravity, Hermes, Muse and Grok

This uses the command-line tools you are already signed in to, on your existing
plans (including Hermes Agent backed by Nous Portal `z-ai/glm-5.3`, the `zhipu`
family, configurable via `UNITARES_HERMES_PROVIDER` and `UNITARES_HERMES_MODEL`).
Muse Code uses the `muse` CLI (`muse:host-adapter`, default `muse-wonder-1.0`).
Grok uses the optional Grok Build SDK (`grok:host-adapter`, default `grok-4.7`)
when `cursor_sdk` is importable under `-I` by the server Python, or by the
interpreter named in `UNITARES_GROK_CLI` (`pip install cursor-sdk`). A saved
Grok Build login is enough; the consult lane does not take `CURSOR_API_KEY`.

**With the one-command install (`uvx unitares`)**, check `list_inference_hosts`
and sign in to the corresponding CLI on the server machine. Look for
`claude:host-adapter`, `codex:host-adapter`, `antigravity:host-adapter`,
`hermes:host-adapter`, `muse:host-adapter` and `grok:host-adapter`. Hermes,
Muse and Grok can connect as MCP clients independently of whether the server
can ask them for advice.

Set `other_models = false` in the server's `settings.toml`
to disable consultations through these CLIs. `uvx unitares status` shows the file path while the server runs.

**With a source install,** the server has to run directly on the
same machine as the tools, which the Docker image does not contain. It also
needs one extra service, the agent orchestrator, which starts the tools and
collects their answers. You need [Elixir](https://elixir-lang.org/install.html).

1. Make a token that the server and the service share:

   ```bash
   mkdir -p ~/.config/unitares
   (umask 077; echo "export AGENT_ORCHESTRATOR_BEARER_TOKEN=$(openssl rand -hex 32)" > ~/.config/unitares/orchestrator.env)
   ```

2. Build and start the service, from your checkout. It listens on
   `127.0.0.1:8789` only, and refuses callers without the token:

   ```bash
   (cd elixir/agent_orchestrator && MIX_ENV=prod mix deps.get --only prod)
   UNITARES_SECRETS_ENV=~/.config/unitares/orchestrator.env ./elixir/agent_orchestrator/scripts/start.sh
   ```

   It logs a warning that the idempotency database is not configured. `consult`
   does not use it.

3. Start the UNITARES server with the same token and the feature switched on:

   ```bash
   source ~/.config/unitares/orchestrator.env
   export UNITARES_HOST_ADAPTER_ENABLED=1
   python src/mcp_server.py --port 8767
   ```

4. Ask your agent to run `list_inference_hosts`. Each tool it can reach shows
   `available: true`.

### Let Claude or Codex read a project

Off until you list the projects. In the file `UNITARES_INFERENCE_HOSTS_FILE`
names, add the top directory of each git checkout:

```yaml
version: 1
projects:
  - /Users/you/projects/my-app
```

Then restart the agent orchestrator, which must run with
[launch profiles](../operations/inference-hosts-reference.md#launch-profiles).
An agent opts in per call:

```
consult(brief="...", purpose="critique", host_id="codex:host-adapter",
        privacy="cloud_allowed", project_dir="/Users/you/projects/my-app")
```

- **It covers the whole project.** Any file in it can go to the model's provider,
  including untracked ones. `.git`, `.env` files and `.unitares` are blocked at
  any depth; a password in an ordinary file is not. List only projects you would share.
- **It covers that project only.** Listing the main checkout also covers its git
  working copies, so a branch can be read where it is checked out. Listing one
  working copy covers just that one. Nothing can be changed.
- **Only callers on the server's machine can use it,** not remote connectors. A
  relay that adds no forwarding header, such as an SSH tunnel or a default nginx
  `proxy_pass`, looks local. A stdio bridge must forward to a running server.
- **Not under `/tmp` or `/var/tmp`.** Hosts are never given those.
- **No git history.** Paste the diff if the question is about a change. A project
  that contains a bare repository or a separate git directory is refused.
- **Antigravity, Hermes, Muse and Grok cannot read a project.** Asked alongside
  the others in `host_ids`, they answer from the brief.

Each consultation's audit record says whether the host had the `brief` or a
`project`, and which one. A call in which no host was started says `brief`.

If you call `consult` with `effort="thorough"` and name no host, the server
picks for you and skips models from the caller's own company. With more than one
to choose from, it asks the agent to name one (`host_id`) or for an order set in
the inference hosts file; the
[intent map](../integration/INTENT_MAP.md#model-calls) covers that and the other
routing rules.
