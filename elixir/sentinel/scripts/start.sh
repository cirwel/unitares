#!/usr/bin/env bash
# Launchd entrypoint for BEAM Sentinel.
#
# Sources operator secrets, enables the Wave 1 runtime children, then execs
# `mix run --no-halt` from the Sentinel app directory.
#
# Used by: scripts/ops/com.unitares.sentinel-beam.plist.template
# Manual invocation: `./elixir/sentinel/scripts/start.sh`

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
SENTINEL_DIR="$REPO_ROOT/elixir/sentinel"
# Credentials come from the service environment, or an explicitly selected file.
SECRETS_FILE="${UNITARES_SECRETS_ENV:-}"
if [[ -n "$SECRETS_FILE" && ( "$SECRETS_FILE" != /* || ! -f "$SECRETS_FILE" || ! -r "$SECRETS_FILE" ) ]]; then
    echo "error: UNITARES_SECRETS_ENV must name an absolute, readable regular file" >&2
    exit 1
fi

# The rendered LaunchAgent bearer is synchronized with governance and rotated
# alongside it. Preserve authoritative launchd bearers while sourcing the
# separate lease-plane/operator secrets file; an older secrets.env entry must
# not silently overwrite the launchd-provisioned governance or MCP bearer.
sentinel_launchd_http_token="${UNITARES_HTTP_API_TOKEN:-}"
sentinel_launchd_mcp_token="${UNITARES_MCP_BEARER_TOKEN:-}"

if [[ -f "$SECRETS_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$SECRETS_FILE"
fi
if [[ -n "$sentinel_launchd_http_token" ]]; then
    export UNITARES_HTTP_API_TOKEN="$sentinel_launchd_http_token"
fi
if [[ -n "$sentinel_launchd_mcp_token" ]]; then
    export UNITARES_MCP_BEARER_TOKEN="$sentinel_launchd_mcp_token"
fi
unset sentinel_launchd_http_token sentinel_launchd_mcp_token

# Homebrew Elixir lives at /opt/homebrew/bin on Apple Silicon. PATH inherited
# from launchd's user environment is sparse, so set it explicitly.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
export MIX_ENV="${MIX_ENV:-prod}"

# Bind BEAM Sentinel to Python Sentinel's state/identity surfaces. These are
# defaults only; launchd may pass explicit values for non-standard installs.
export UNITARES_SENTINEL_STATE_FILE="${UNITARES_SENTINEL_STATE_FILE:-$REPO_ROOT/.sentinel_state}"
export UNITARES_SENTINEL_SESSION_FILE="${UNITARES_SENTINEL_SESSION_FILE:-$HOME/.unitares/anchors/sentinel.json}"
export UNITARES_SENTINEL_LEGACY_SESSION_FILE="${UNITARES_SENTINEL_LEGACY_SESSION_FILE:-$REPO_ROOT/.sentinel_session}"

# Wave 1 production runtime: poll lease-plane events, ingest EISV over WS,
# emit findings, and post governance check-ins. Config defaults remain safe
# for tests and ad-hoc `mix run`; the launchd entrypoint opts in explicitly.
export UNITARES_SENTINEL_START_APPLICATION="${UNITARES_SENTINEL_START_APPLICATION:-true}"
export UNITARES_SENTINEL_START_POSTGREX="${UNITARES_SENTINEL_START_POSTGREX:-true}"
export UNITARES_SENTINEL_START_FINCH="${UNITARES_SENTINEL_START_FINCH:-true}"
export UNITARES_SENTINEL_START_FLEET_STATE="${UNITARES_SENTINEL_START_FLEET_STATE:-true}"
export UNITARES_SENTINEL_START_WEBSOCKET="${UNITARES_SENTINEL_START_WEBSOCKET:-true}"
export UNITARES_SENTINEL_START_FLEET_FINDING_EMITTER="${UNITARES_SENTINEL_START_FLEET_FINDING_EMITTER:-true}"
export UNITARES_SENTINEL_START_POLLER="${UNITARES_SENTINEL_START_POLLER:-true}"
export UNITARES_SENTINEL_START_AUDIT_VOLUME_WATCH="${UNITARES_SENTINEL_START_AUDIT_VOLUME_WATCH:-true}"
export UNITARES_SENTINEL_EMIT_FINDINGS="${UNITARES_SENTINEL_EMIT_FINDINGS:-true}"
export UNITARES_SENTINEL_EMIT_CHECKINS="${UNITARES_SENTINEL_EMIT_CHECKINS:-true}"
export UNITARES_SENTINEL_LEASE_ADVISORY_ENABLED="${UNITARES_SENTINEL_LEASE_ADVISORY_ENABLED:-true}"

cd "$SENTINEL_DIR"
exec mix run --no-halt
