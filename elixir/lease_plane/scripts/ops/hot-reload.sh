#!/usr/bin/env bash
# Hot-code-reload helper for the Surface Lease Plane (BEAM).
#
# Recompiles the lease_plane app in THIS working tree and swaps the named
# modules into the *running* node in place — no restart, no dropped leases.
# This is the operational realization of the running-process-vs-master-commit
# fix: after `git pull` in the deploy worktree, run this to make the live node
# actually run the new code.
#
#   scripts/ops/hot-reload.sh UnitaresLeasePlane.HTTPRouter [More.Modules ...]
#   scripts/ops/hot-reload.sh --changed     # reload every module whose loaded
#                                           # md5 differs from the on-disk beam
#
# --changed compares GROUND TRUTH: the md5 of each module loaded in the node
# vs the md5 of the beam on disk after compile. It deliberately does NOT use
# "what did this invocation's compile rewrite" — that mtime heuristic was
# defeated 2026-06-11 when something else compiled the tree between the
# deploy pull and the reload, so `mix compile` no-oped, the marker matched
# nothing, and the script reported "node already runs current code" while the
# node demonstrably ran the OLD code (PR #614's forwarder fix had to be
# loaded by naming the modules explicitly). Modules present on disk but not
# loaded in the node are skipped: the node's code path points at this ebin,
# so they load the current disk version on first use anyway.
#
# Requires:
#   - LEASE_PLANE_NODE_COOKIE in the environment or explicit UNITARES_SECRETS_ENV file
#   - the node started named (start.sh with the cookie present)
#
# SCOPE — what reloads cleanly vs. what does not:
#   Stateless modules (HTTPRouter, plugs, Canonicalize, pure logic) reload
#   cleanly: requests are served by transient processes that pick up new code
#   on the next call. Long-lived *stateful* GenServers (LeaseHolder,
#   HandoffServer, the periodic workers) are the relup / code_change frontier:
#   `:code.purge` KILLS any process still executing the old module, and a
#   changed state shape needs `code_change/3`. Reload those only when you know
#   the state shape is unchanged — otherwise do a full restart for that change.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
# scripts/ops/hot-reload.sh -> lease_plane root is two levels up
LEASE_PLANE_DIR="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
# Credentials are inherited or loaded from an explicitly selected source.
SECRETS_FILE="${UNITARES_SECRETS_ENV:-}"
if [[ -n "$SECRETS_FILE" && ( "$SECRETS_FILE" != /* || ! -r "$SECRETS_FILE" || ! -f "$SECRETS_FILE" ) ]]; then
    echo "error: UNITARES_SECRETS_ENV must name an absolute, readable regular file" >&2
    exit 1
fi

if [[ -f "$SECRETS_FILE" ]]; then
    # shellcheck disable=SC1090
    set -a; source "$SECRETS_FILE"; set +a
fi
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
# Match start.sh and deploy-lease-plane.sh, which build and boot under MIX_ENV=prod.
export MIX_ENV="${MIX_ENV:-prod}"
# Colon-separated: the SDK path dep (unitares_sdk) compiles into its own ebin
# in this _build — a changed SDK classifier must be scannable or --changed
# silently skips it and the node keeps the stale module.
EBIN="$LEASE_PLANE_DIR/_build/$MIX_ENV/lib/lease_plane/ebin:$LEASE_PLANE_DIR/_build/$MIX_ENV/lib/unitares_sdk/ebin"

if [[ -z "${LEASE_PLANE_NODE_COOKIE:-}" ]]; then
    echo "[hot-reload] LEASE_PLANE_NODE_COOKIE unset — the node is not named; cannot reload. Set it in $SECRETS_FILE and restart the plane once." >&2
    exit 1
fi

NODE_SNAME="${LEASE_PLANE_NODE_SNAME:-unitares-lease-plane}"
TARGET_NODE="${NODE_SNAME}@$(hostname -s)"
export ERL_EPMD_ADDRESS="127.0.0.1"

cd "$LEASE_PLANE_DIR"

declare -a MODS=()
HR_MODE="explicit"
if [[ "${1:-}" == "--changed" ]]; then
    HR_MODE="changed"
    mix compile >/dev/null
else
    if [[ $# -lt 1 ]]; then
        echo "usage: hot-reload.sh <Module> [Module ...] | --changed" >&2
        exit 2
    fi
    mix compile >/dev/null
    for m in "$@"; do MODS+=("Elixir.$m"); done
fi

CTRL='
node = System.get_env("HR_NODE") |> String.to_atom()
case Node.ping(node) do
  :pong -> :ok
  :pang ->
    IO.puts(:stderr, "[hot-reload] cannot reach #{inspect(node)} — node named + cookie correct?")
    System.halt(1)
end

ebins = System.get_env("HR_EBIN") |> String.split(":", trim: true)

# Fail closed if the running node boots from a different _build/<env> or
# checkout than the one we just compiled — otherwise :code.load_file would
# silently reload stale beams from the live node code path and report "ok".
case :rpc.call(node, :code, :get_path, []) do
  paths when is_list(paths) ->
    node_paths = Enum.map(paths, &List.to_string/1)
    missing = Enum.reject(ebins, &(&1 in node_paths))

    if missing != [] do
      IO.puts(
        :stderr,
        "[hot-reload] REFUSING: target node #{inspect(node)} code path does not include " <>
          "#{inspect(missing)} (MIX_ENV or checkout mismatch — set MIX_ENV to match the running node or restart it)"
      )

      System.halt(1)
    end

  other ->
    IO.puts(:stderr, "[hot-reload] REFUSING: could not inspect code path on #{inspect(node)}: #{inspect(other)}")
    System.halt(1)
end

mods =
  case System.get_env("HR_MODE") do
    "changed" ->
      # Ground truth: a module needs reloading iff the md5 the node is
      # RUNNING differs from the md5 of the beam ON DISK. Immune to who
      # compiled the tree, and when.
      ebins
      |> Enum.flat_map(&Path.wildcard(Path.join(&1, "*.beam")))
      |> Enum.flat_map(fn beam ->
        with {:ok, {mod, disk_md5}} <- :beam_lib.md5(String.to_charlist(beam)),
             {:file, _} <- :rpc.call(node, :code, :is_loaded, [mod]),
             loaded_md5 when is_binary(loaded_md5) <-
               :rpc.call(node, mod, :module_info, [:md5]),
             true <- loaded_md5 != disk_md5 do
          [mod]
        else
          # not loaded in the node (loads fresh from disk on first use),
          # already current, or beam unreadable — nothing to swap
          _ -> []
        end
      end)

    _ ->
      Enum.map(System.argv(), &String.to_atom/1)
  end

if mods == [] do
  IO.puts("[hot-reload] node matches disk beams (md5-verified) — nothing to reload.")
  System.halt(0)
end

Enum.each(mods, fn m ->
  :rpc.call(node, :code, :purge, [m])
  case :rpc.call(node, :code, :load_file, [m]) do
    {:module, ^m} -> IO.puts("[hot-reload] ok   #{inspect(m)}")
    other ->
      IO.puts(:stderr, "[hot-reload] FAIL #{inspect(m)} -> #{inspect(other)}")
      System.halt(1)
  end
end)
IO.puts("[hot-reload] reloaded #{length(mods)} module(s) on #{inspect(node)} — no restart")
'

# The cookie never goes on a command line: `--cookie` lands in beam.smp's argv,
# where any process listing reads it. This client node instead runs with a
# private HOME whose ~/.erlang.cookie holds it (mode 400, removed on exit).
COOKIE_HOME=""
# Always returns 0: under set -e a failing EXIT trap would replace the
# client's exit status (no cookie directory exists for default-cookie services).
cleanup_cookie_home() { if [[ -n "$COOKIE_HOME" ]]; then rm -rf "$COOKIE_HOME"; fi; return 0; }
trap cleanup_cookie_home EXIT
# A signal's default action would kill this shell before its EXIT trap runs:
# Ctrl-\ (SIGQUIT, the documented way to detach an IEx shell) reaches the whole
# foreground group. A handler is reset to the default in the client after
# exec, so the client still gets the signal; this shell runs the cleanup once
# the client has exited.
trap 'cleanup_cookie_home' QUIT
trap 'cleanup_cookie_home; exit 130' INT TERM HUP
with_cookie_home() {
    COOKIE_HOME="$(mktemp -d)"
    (umask 077; printf '%s' "$1" > "$COOKIE_HOME/.erlang.cookie")
    chmod 400 "$COOKIE_HOME/.erlang.cookie"
}
with_cookie_home "$LEASE_PLANE_NODE_COOKIE"

HOME="$COOKIE_HOME" HR_NODE="$TARGET_NODE" HR_MODE="$HR_MODE" HR_EBIN="$EBIN" elixir \
    --sname "hotreload$$" \
    -e "$CTRL" -- "${MODS[@]+"${MODS[@]}"}"
