# 2 · Installation

[← Overview](01-overview.md) · [Manual index](README.md) · [Next: Running the server →](03-running-the-server.md)

## On your own machine

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), on macOS
or Linux (on Windows, inside WSL).

Any MCP client: add `uvx unitares` as a local (stdio) server command, or
register it directly from a supported CLI:

```bash
agy mcp add unitares -- uvx unitares      # Antigravity CLI
claude mcp add unitares -- uvx unitares   # Claude Code
codex mcp add unitares -- uvx unitares    # Codex
```

The first
agent starts the server and later ones share it. If UNITARES already runs on
this machine on port 8767, however it was installed, agents join that one. If it
runs on another port, set `UNITARES_LOCAL_PORT` to that port in each agent's
entry; otherwise they start a second server with its own data.

| In a terminal | |
|---|---|
| `uvx unitares` | start it, print the dashboard address, offer to connect Claude Code, Codex and Antigravity, and check that an agent's command reaches it |
| `uvx unitares connect --dry-run` | show what would be added for the running server |
| `uvx unitares connect --yes` | add missing entries without prompting, even after the first welcome |
| `uvx unitares status` | show the dashboard, your data and your settings file |
| `uvx unitares stop` | stop it and keep your data |

Run `uvx unitares connect` in a terminal to confirm the changes yourself.
It leaves existing entries alone, including disabled ones and plugin entries.
Start your server before using `connect`. A nonzero exit status means no
supported client was found, setup could not finish, or a client reported
a failing connection. Check the output for any entries already added.

For Docker, Homebrew or a server you run from source, use `connect` while
that server is running. Set `UNITARES_LOCAL_PORT` if it uses a different port.
Both the welcome and `connect` register its HTTP address directly. If it stops,
restart it to reconnect. A manually added `uvx unitares` launcher can start
a separate local store during an outage. Setup warns about recognized active
launchers and leaves them in place. To switch an existing launcher to
HTTP, remove that entry in your client first, then run `connect` again.
Automatic setup checks the endpoint without credentials. If the server
requires authentication, configure the HTTP address and authentication
in each client manually.

The settings file, `settings.toml`, turns four parts on or off: `file_claims`,
`other_models`, `check_in_scores` (EISV) and `search_by_meaning`. All four start on. A change
counts from the next start.

Search by meaning can find a finding when you ask for it in other words. Its model,
all-MiniLM-L6-v2 (about 91 MB), is downloaded once, in the background, from huggingface.co and
the hf.co servers it points to. The model then runs on your machine: searching sends nothing off it.
Until the model is there, search matches words, and a failed download is tried again while the
server runs. The model works best in English and reads about the first 200 words of a finding;
word search covers the rest. To start without downloading it, run
`UNITARES_EMBEDDING_RUNTIME=none uvx unitares` the first time, then set `search_by_meaning = false`.
A settings file from an earlier version has no such line; add it to turn the search off.

This install keeps no AGE graph between findings;
[Docker does](03-running-the-server.md#38-parts-you-can-switch-on-or-off).

To update, run `uvx unitares stop`, then `uvx --refresh unitares`.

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
`--build`. The check has two agents contend for one claim and hand it over.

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
so Claude Code and Codex claim a file before editing it.

---

[← Overview](01-overview.md) · [Manual index](README.md) · [Next: Running the server →](03-running-the-server.md)
