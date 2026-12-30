# 2 · Installation

[← Overview](01-overview.md) · [Manual index](README.md) · [Next: Running the server →](03-running-the-server.md)

## On your own machine

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), on macOS
or Linux (on Windows, inside WSL).

Any MCP client: add `uvx unitares` as a local (stdio) server command, or
register it directly from a supported CLI:

```bash
agy mcp add unitares -- uvx unitares                   # Antigravity CLI
claude mcp add --scope user unitares -- uvx unitares   # Claude Code, in every folder
codex mcp add unitares -- uvx unitares                 # Codex
```

Without `--scope user`, Claude Code connects only in the folder where you typed
the command.

The first start downloads about 100 MB and creates the database. An agent may
stop waiting for it (Claude Code does after 30 seconds), so on a slow connection
type `uvx unitares` in a terminal once first.

The first agent starts the server and later ones share it. If UNITARES already
runs on this machine on port 8767, however it was installed, agents join that
one. On Linux, one that another person runs under their own account is left
alone and you get your own. If it runs on another port, set
`UNITARES_LOCAL_PORT` to that port in each agent's entry; otherwise they start a
second server with its own data.

| In a terminal | |
|---|---|
| `uvx unitares` | start it, print the dashboard address, offer to connect Claude Code, Codex, Antigravity and OpenCode, and check that an agent's command reaches it |
| `uvx unitares connect` | start it if needed, detect installed coding agents, and offer to connect any missing ones |
| `uvx unitares status` | show the dashboard, your data and your settings file |
| `uvx unitares stop` | stop it and keep your data |

The settings file, `settings.toml`, turns four parts on or off: `file_claims`,
`other_models`, `check_in_scores` (EISV) and `search_by_meaning`. All four start on. A change
counts from the next start.

### File claims and edit leases

Two clients on the same server can [check for concurrent work](../guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
with `file_claim`. The tool appears in the initial MCP list from interface 3.9.0.
It needs migration 088. The one-command install applies it automatically on a
build that includes it. A fresh Docker volume runs the bundled migrations.
For an existing server, check its migration plan before upgrading.
The published 5.2.0 package and images predate the tool. To try unreleased changes,
build the current source with `docker compose up -d --wait --build`.

The `file_claims` setting in the one-command install controls short **edit leases**
used by supported plugin hooks. Turning it off leaves advisory MCP claims available.
The dashboard's **Activity** tab shows counts by default. To see paths,
holders, reasons and expiry times, ask a connected agent to list active
claims with `file_claim(action="check")` in its bound session. For dashboard
details, see [operator access](03-running-the-server.md#34-the-dashboard).

### Search by meaning

Search by meaning can find a finding when you ask for it in other words. Its model,
all-MiniLM-L6-v2 (about 91 MB), is downloaded once, in the background, from huggingface.co and
the hf.co servers it points to. The model then runs on your machine: searching sends nothing off it.
Until the model is there, search matches words, and a failed download is tried again while the
server runs. The model works best in English and reads about the first 200 words of a finding;
word search covers the rest. To start without downloading it, run
`UNITARES_EMBEDDING_RUNTIME=none uvx unitares` the first time, then set `search_by_meaning = false`.
A settings file from an earlier version has no such line; add it to turn the search off.

All installs store findings and relational links (`knowledge.discovery_edges`)
in PostgreSQL (Apache AGE is retired); [Docker adds](03-running-the-server.md#38-parts-you-can-switch-on-or-off)
Redis, the Elixir lease plane, and optional `bge-m3`/hybrid search.

To update, run `uvx unitares stop`, then `uvx --refresh unitares`.

To remove it, note the folder that `uvx unitares status` calls "Your data", then:

```bash
claude mcp remove unitares   # and codex mcp remove unitares; otherwise the next agent starts it again
uvx unitares stop
uv cache clean unitares
```

Your findings are still in that folder. Delete it too if you do not want them.

## On a server

For a server other machines connect to, run it in Docker. You need Git and
Docker Compose; the last line, a check, also needs `make` and Python 3.

```bash
git clone --branch v5.2.0 --depth 1 https://github.com/cirwel/unitares.git
cd unitares
docker compose up -d --wait
make coordination-demo
```

`docker compose up -d --wait` is the one-command install/start, database
included. The first start downloads a few gigabytes. On a `master` checkout, add
`--build`. The check has two agents contend for one lease and hand it over.

- MCP: `http://localhost:8767/mcp/`
- Dashboard: `http://localhost:8767/dashboard`

If a port is taken, choose others and start again:

```bash
printf 'GOVERNANCE_HOST_PORT=18767\nLEASE_PLANE_HOST_PORT=18788\n' >> .env
docker compose up -d --wait
```

A variable exported in your shell overrides `.env`; `docker compose config`
prints what Compose will use. To keep your data when you take the stack down, run
`docker compose down` without `-v`.

Before other machines connect, read [Exposing beyond loopback](03-running-the-server.md#35-exposing-beyond-loopback)
and [Security posture](06-operating.md#63-security-posture). To update, see
[Updates and backups](06-operating.md#67-updates-and-backups).

## Other ways

- **Homebrew, on an Apple Silicon Mac (preview):** the
  [tap](https://github.com/cirwel/homebrew-unitares#first-time-setup) and its
  [setup guide](../install/HOMEBREW_SETUP.md).
- **Docker without cloning by hand:** [`scripts/install/launch.sh`](../../scripts/install/launch.sh)
  makes and starts a release checkout in `~/.unitares/stack`, or in
  `UNITARES_STACK_DIR`.
- **From source:** the [playbook](../install/PLAYBOOK.md), for working on UNITARES itself.

Use one install per machine. A second one does not bring the first one's data
with it: [Choosing an installation](../install/CHOOSING_INSTALLATION.md).

## Choose a model (optional)

`consult` and the local reviewer can use a model you run, such as one in Ollama.
UNITARES ships none and works without one. From a Docker checkout, with your
model server running:

```bash
./scripts/unitares model
```

It lists the models on offer, saves your choice and checks that the server can
reach it. Setting it by hand, and what counts as a local model:
[Model settings](03-running-the-server.md#39-model-settings). To ask Claude, Codex
or Antigravity, see [Ask another model](../guides/CONSULT.md).

## Next

[Connect the governance plugin](../integration/MCP_CLIENTS.md#layers-that-add-the-lifecycle),
to add automatic edit leases for supported tools.

---

[← Overview](01-overview.md) · [Manual index](README.md) · [Next: Running the server →](03-running-the-server.md)
