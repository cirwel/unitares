# 2 · Installation

[← Overview](01-overview.md) · [Manual index](README.md) · [Next: Running the server →](03-running-the-server.md)

## On your own machine

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), on macOS
or Linux (on Windows, inside WSL).

Connect each client once over MCP. Use command `uvx` with the single
argument `unitares`, or choose your [client's command](../../README.md#install).
No hooks are required. A client can also connect to a running local server
at `http://localhost:8767/mcp/`.

Using the [governance plugin](../integration/MCP_CLIENTS.md#plugins-and-skills)
for Claude Code or Codex? Start `uvx unitares` in a terminal and skip that
client in setup. The plugin connects to the running server.

The first agent starts the server and later ones share it. If UNITARES already runs on
this machine on port 8767, however it was installed, agents join that one. On
Linux, one that another person runs under their own account is left alone and
you get your own. If it runs on another port, set `UNITARES_LOCAL_PORT` to that
port in each agent's entry; otherwise they start a second server with its own data.

The first start downloads about 100 MB and creates the database. An agent may
stop waiting for it (Claude Code does after 30 seconds), so on a slow connection
type `uvx unitares` in a terminal once first.

Use `uvx unitares status` to find your settings and dashboard while the server
is running. `uvx unitares stop` stops the local server and keeps your data.

### What your version supports

Check the package with `uvx unitares --version`. The release column describes
the promoted tag. PyPI and cached installs can lag. For current source, run
`uvx --from . unitares` in a trusted checkout. If you join an existing server,
check its tools separately. A newer client cannot add a tool to that server.

<!-- BEGIN install features -->
| Feature | Release `6.0.0` | Current source |
|---|---|---|
| Repeat client setup | `uvx unitares connect` | `uvx --from . unitares connect` |
| Local edit leases | On by default | On by default |
| Advisory `file_claim` in the initial tool list | Yes | Yes |
| Local `settings.toml` keys | `file_claims`, `other_models`, `check_in_scores`, `search_by_meaning` | `file_claims`, `other_models`, `check_in_scores`, `search_by_meaning` |
| Local search by meaning | On by default. Disable with `search_by_meaning = false` | On by default. Disable with `search_by_meaning = false` |
| Compose embedding runtime | `numpy` | `numpy` |
| Compose knowledge backend | `postgres` | `postgres` |
<!-- END install features -->

If setup lists several clients by number, enter one number, a list such as
`1,3`, or `all`. Enter skips the list. At a yes/no prompt, Enter accepts
all named clients and `n` skips. To add a client later, use the **Repeat client setup** row
above. Without a prompt, use the [manual commands](../../README.md#install).

Setup leaves existing entries alone, including disabled ones. Check the
client's MCP settings if setup cannot read them. Local HTTP entries need
a running server. The standard `uvx unitares` command starts or joins one.

Change only the `settings.toml` keys your build accepts. An unknown key
prevents startup. Remove it and restart if you see “there is no setting”.

### File claims and edit leases

**The local server offers edit leases by default.** The `file_claims` setting
controls this service. [Optional edit hooks](../integration/MCP_CLIENTS.md#layers-that-add-the-lifecycle)
request a lease before each supported edit and release it afterwards.
Turning off leases leaves the separate advisory tool available on builds that include it.

Two clients on the same server can [check for concurrent work](../guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
with `file_claim`. The tool appears in the initial MCP list from interface 3.9.0.
It needs migration 088. The one-command install applies it automatically on a
build that includes it. A fresh Docker volume runs the bundled migrations.
For an existing server, check its migration plan before upgrading.
Check the [version table](#what-your-version-supports) first. To try unreleased changes,
build the current source with `docker compose up -d --wait --build`.

On builds with file claims, the dashboard's **Activity** tab shows counts by default. To see paths,
holders, reasons and expiry times, ask a connected agent to list active
claims with `file_claim(action="check")` in its bound session. For dashboard
details, see [operator access](03-running-the-server.md#34-the-dashboard).

### Search by meaning

Check the [version table](#what-your-version-supports) before configuring search.
With word search alone there is no search model to download. Leave the search
setting out of `settings.toml` on those builds.

When local semantic search is enabled, UNITARES downloads all-MiniLM-L6-v2
(about 91 MB) once in the background from huggingface.co and its hf.co servers.
The model runs locally. Until it is ready, search matches words and the server
retries failed downloads. The model works best in English and reads about the
first 200 words of a finding. Word search covers the rest.

On builds with the search switch, set `UNITARES_EMBEDDING_RUNTIME=none`
in the environment before the first start to avoid the initial download.
Use the setting in the table for later starts. Changes take effect on restart.
In Compose, an unset runtime means the stack does not select MiniLM by default.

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
git clone --branch v6.0.0 --depth 1 https://github.com/cirwel/unitares.git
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

[Connect a client over MCP](../integration/MCP_CLIENTS.md#ways-to-reach-the-server).
For automatic leases on supported edits, enable
[optional edit hooks](../integration/MCP_CLIENTS.md#layers-that-add-the-lifecycle).

---

[← Overview](01-overview.md) · [Manual index](README.md) · [Next: Running the server →](03-running-the-server.md)
