#!/usr/bin/env bash
# Cloud-session setup: install the UNITARES governance plugin and its
# unitares-hooks companion into an ephemeral Claude Code cloud container.
# The main plugin ships no hooks; cloud sessions take them from unitares-hooks
# (operator decision 2026-12-31, docs/proposals/active/hooks-default-install-v0.md).
#
# Why this exists. Plugin install state lives in ~/.claude/plugins on the
# machine that ran `/plugin`, per user and not per project. A cloud container
# is provisioned fresh, so that state never arrives. The documented fallback —
# declaring extraKnownMarketplaces in the repo's .claude/settings.json — is
# closed here by check-repo-scope.sh Rules 0 and 1, which refuse any tracked
# .claude/ file. A cloud-environment setup script is the remaining route, and
# it keeps the wiring out of the tracked tree entirely.
#
# docs/operations/cloud-session-plugin.md gives the setup-field wrapper. It
# verifies a dedicated environment's canonical remote while its cache is built
# and reads this payload from origin/master before executing it. Cached sessions
# skip setup entirely, so do not attach the environment to another repository.
# Setup mode is idempotent and keeps every internal
# exit successful: a broken install leaves a session without governance hooks,
# which is the state it would have had anyway. Runtime diagnostics are read-only
# and fail when plugin configuration or endpoint/authentication checks fail;
# they cannot prove that this Claude process loaded the configured hooks.
#
# This script does NOT set UNITARES_* variables. A setup script's exports die
# with its shell and never reach the agent process, so the operator declares
# them as environment variables on the cloud environment instead. The preflight
# below reports what is actually set.

set -uo pipefail

MARKETPLACE_SOURCE="${UNITARES_PLUGIN_SOURCE:-cirwel/unitares-governance-plugin}"
MARKETPLACE_NAME="unitares-governance"
PLUGIN_ID="unitares-governance@${MARKETPLACE_NAME}"
HOOKS_PLUGIN_ID="unitares-hooks@${MARKETPLACE_NAME}"
# Two sequential network steps must fit inside Claude Cloud's roughly five-minute
# setup-script ceiling, with margin left for inspection and preflight probes.
# The worst case is marketplace add, one install and one local enable.
PLUGIN_COMMAND_TIMEOUT_SECONDS=120
PLUGIN_INSPECTION_TIMEOUT_SECONDS=15
# Enabling an installed plugin writes local settings only.
PLUGIN_ENABLE_TIMEOUT_SECONDS=15
# Claude clones GitHub owner/repo shorthand over SSH by default. Hosted cloud
# containers have HTTPS GitHub access but no operator SSH key.
export CLAUDE_CODE_PLUGIN_PREFER_HTTPS=1

log() { printf '[unitares-setup] %s\n' "$*"; }

runtime_preflight=0
# Setup failures remain non-blocking so a cloud session can still start.
# Runtime verification is a gate and therefore reports failure to its caller.
finish() {
  log "$1"
  if [ "${runtime_preflight}" -eq 1 ]; then
    exit 1
  fi
  exit 0
}

case "${1:-}" in
  --verify-runtime)
    runtime_preflight=1
    shift
    ;;
  "") ;;
  *)
    log "unknown argument $1 — expected --verify-runtime."
    exit 2
    ;;
esac
if [ "$#" -ne 0 ]; then
  log "unexpected extra arguments — expected --verify-runtime only."
  exit 2
fi

command -v claude >/dev/null 2>&1 || finish "claude CLI not on PATH — skipping plugin install."

# --- install / inspect ---------------------------------------------------

if [ "${runtime_preflight}" -eq 0 ]; then
  if timeout "${PLUGIN_INSPECTION_TIMEOUT_SECONDS}" claude plugin marketplace list 2>/dev/null \
      | grep -q "${MARKETPLACE_NAME}"; then
    log "marketplace ${MARKETPLACE_NAME} already registered"
  else
    log "adding marketplace ${MARKETPLACE_SOURCE}"
    if ! timeout "${PLUGIN_COMMAND_TIMEOUT_SECONDS}" claude plugin marketplace add "${MARKETPLACE_SOURCE}" 2>&1 | sed 's/^/  /'; then
      finish "marketplace add failed — continuing without governance hooks."
    fi
  fi
fi

plugin_json=$(timeout "${PLUGIN_INSPECTION_TIMEOUT_SECONDS}" claude plugin list --json 2>/dev/null) \
  || plugin_json=""
plugin_state() {
  printf '%s' "${plugin_json}" | python3 -c '
import json
import sys

target = sys.argv[1]
for plugin in json.load(sys.stdin):
    if plugin.get("id") == target:
        print("enabled" if plugin.get("enabled") else "disabled")
        break
else:
    print("missing")
' "$1" 2>/dev/null || echo "unknown"
}
main_state=$(plugin_state "${PLUGIN_ID}")
hooks_state=$(plugin_state "${HOOKS_PLUGIN_ID}")

for pair in "${PLUGIN_ID}:${main_state}" "${HOOKS_PLUGIN_ID}:${hooks_state}"; do
  case "${pair##*:}" in
    enabled|disabled|missing) ;;
    *) finish "could not inspect plugin state — continuing without governance hooks." ;;
  esac
done

if [ "${runtime_preflight}" -eq 1 ]; then
  for pair in "${PLUGIN_ID}:${main_state}" "${HOOKS_PLUGIN_ID}:${hooks_state}"; do
    id="${pair%:*}"
    case "${pair##*:}" in
      enabled) log "plugin ${id} reports enabled; this does not prove hooks loaded in this session" ;;
      disabled) finish "plugin ${id} is disabled; enable it during setup and start a new cloud session before verifying hooks." ;;
      missing) finish "plugin ${id} is missing; install it during setup and start a new cloud session before verifying hooks." ;;
    esac
  done
else
  # unitares-hooks declares unitares-governance as a dependency, so one install
  # covers both when both are missing and keeps setup to two network steps.
  if [ "${hooks_state}" = "missing" ]; then
    log "installing ${HOOKS_PLUGIN_ID} (brings ${PLUGIN_ID})"
    if ! timeout "${PLUGIN_COMMAND_TIMEOUT_SECONDS}" claude plugin install "${HOOKS_PLUGIN_ID}" 2>&1 | sed 's/^/  /'; then
      finish "plugin install failed — continuing without governance hooks."
    fi
  elif [ "${main_state}" = "missing" ]; then
    log "installing ${PLUGIN_ID}"
    if ! timeout "${PLUGIN_COMMAND_TIMEOUT_SECONDS}" claude plugin install "${PLUGIN_ID}" 2>&1 | sed 's/^/  /'; then
      finish "plugin install failed — continuing without governance hooks."
    fi
  fi
  for pair in "${PLUGIN_ID}:${main_state}" "${HOOKS_PLUGIN_ID}:${hooks_state}"; do
    id="${pair%:*}"
    case "${pair##*:}" in
      enabled) log "plugin ${id} already installed and enabled for the session launch" ;;
      disabled)
        log "enabling ${id}"
        if ! timeout "${PLUGIN_ENABLE_TIMEOUT_SECONDS}" claude plugin enable "${id}" 2>&1 | sed 's/^/  /'; then
          finish "plugin enable failed — continuing without governance hooks."
        fi
        ;;
    esac
  done
fi

# --- preflight -----------------------------------------------------------
#
# Reports only. Nothing here blocks the setup script. Hooks fail open under the
# documented cloud posture; UNITARES_FILE_LEASES_REQUIRED must be false because
# that explicit fail-closed override takes precedence over disabling leases.

SERVER_URL="${UNITARES_SERVER_URL:-}"
preflight_ok=1
auth_probe_deferred=0
auth_posture="unknown"
proxy_auth_value=$(printf '%s' "${UNITARES_CLOUD_PROXY_AUTH:-0}" \
  | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
case "${proxy_auth_value}" in
  1|true|on|yes) proxy_auth_configured=1 ;;
  *) proxy_auth_configured=0 ;;
esac

# Capture the response body and status separately. curl can return non-zero
# after receiving HTTP headers (for example, when a response times out), so do
# not erase a useful status with 000 merely because its process status failed.
probe_url() {
  local response
  if [ -n "${UNITARES_HTTP_API_TOKEN:-}" ]; then
    response=$(printf 'Authorization: Bearer %s\n' "${UNITARES_HTTP_API_TOKEN}" \
      | curl -sS --max-time 3 -H @- "$@" -w '\n%{http_code}' 2>/dev/null)
    PROBE_CURL_RC=$?
  else
    response=$(curl -sS --max-time 3 "$@" -w '\n%{http_code}' 2>/dev/null)
    PROBE_CURL_RC=$?
  fi
  case "${response}" in
    *$'\n'[0-9][0-9][0-9])
      PROBE_CODE="${response##*$'\n'}"
      PROBE_BODY="${response%$'\n'*}"
      ;;
    *)
      PROBE_CODE=000
      PROBE_BODY="${response}"
      ;;
  esac
}

if [ -z "${SERVER_URL}" ]; then
  preflight_ok=0
  log "WARN UNITARES_SERVER_URL unset — hooks will target http://localhost:8767,"
  log "     which does not exist in a cloud container. Hooks run and report"
  log "     OFFLINE. Set it on the cloud environment to reach a real server."
else
  log "UNITARES_SERVER_URL=${SERVER_URL}"
  network_probe_allowed=1
  case "${SERVER_URL}" in
    */)
      preflight_ok=0
      network_probe_allowed=0
      log "WARN UNITARES_SERVER_URL must not end with '/'; plugin hooks append"
      log "     /health and /v1/tools/call to the configured value verbatim."
      ;;
  esac
  case "${SERVER_URL}" in
    https://*) ;;
    *)
      preflight_ok=0
      network_probe_allowed=0
      log "WARN not https:// — container egress is proxied; plain-HTTP and" \
          "non-standard ports do not leave the sandbox."
      ;;
  esac
  BASE_URL="${SERVER_URL%/}"
  port_check=$(python3 -c '
import sys
from urllib.parse import urlsplit

try:
    parsed = urlsplit(sys.argv[1])
    port = parsed.port
except ValueError:
    print("invalid")
else:
    if not parsed.hostname:
        print("invalid")
    elif port in (None, 443):
        print("allowed")
    else:
        print(port)
' "${SERVER_URL}" 2>/dev/null) || port_check="invalid"
  case "${port_check}" in
    allowed) ;;
    invalid)
      preflight_ok=0
      network_probe_allowed=0
      log "WARN UNITARES_SERVER_URL is not a valid absolute server URL."
      ;;
    *)
      preflight_ok=0
      network_probe_allowed=0
      log "WARN UNITARES_SERVER_URL uses port ${port_check}; cloud hook egress" \
          "requires HTTPS on port 443."
      ;;
  esac
  case "${BASE_URL}" in
    */mcp)
      preflight_ok=0
      network_probe_allowed=0
      log "WARN UNITARES_SERVER_URL must be the server base URL, without /mcp;" \
          "hooks append /health and /v1/tools/call themselves."
      ;;
  esac

  if [ "${network_probe_allowed}" -eq 0 ]; then
    log "WARN network/authentication probes skipped for an invalid or unsafe server URL."
  elif [ "${proxy_auth_configured}" -eq 1 ] \
      && [ -z "${UNITARES_HTTP_API_TOKEN:-}" ] \
      && [ "${runtime_preflight}" -eq 0 ]; then
    # Environment API credentials and their host reachability are available
    # only after Claude Code starts, never to setup-script requests. Defer the
    # whole network preflight instead of manufacturing OFFLINE warnings here.
    auth_probe_deferred=1
    preflight_ok=0
    log "WARN hook network/authentication probes deferred; setup requests do not"
    log "     receive the environment API credential. Hooks fail open, so they do"
    log "     not verify it automatically. After launch run the canonical script"
    log "     with --verify-runtime before relying on automatic governance."
  else
    # Probe both routes used by the plugin hooks. The health route proves basic
    # reachability. The deliberately invalid REST request proves the bearer and
    # strict REST posture without invoking a tool or changing server state. Its
    # distinctive validation error prevents a proxy's generic 400 from looking
    # like a usable UNITARES endpoint. A separate MCP initialize request proves
    # that transport's Host and Origin gates, which do not protect REST routes.
    HEALTH_URL="${BASE_URL}/health"
    probe_url "${HEALTH_URL}"
    if [ "${PROBE_CURL_RC}" -ne 0 ]; then
      preflight_ok=0
      if [ "${PROBE_CODE}" = "000" ]; then
        log "WARN ${HEALTH_URL} unreachable (curl ${PROBE_CURL_RC}). If the domain" \
            "is not on the environment's network allowlist the egress proxy refuses it."
      else
        log "WARN ${HEALTH_URL} transfer failed after HTTP ${PROBE_CODE}" \
            "(curl ${PROBE_CURL_RC}); the session-start hook may be OFFLINE."
      fi
    else
      case "${PROBE_CODE}" in
        200)
          log "server health route usable (200)"
          auth_posture=$(printf '%s' "${PROBE_BODY}" | python3 -c '
import json
import sys

auth = json.load(sys.stdin).get("auth", {})
if auth.get("rest_strict") is True and auth.get("mcp_bearer_required") is True:
    print("strict")
elif "rest_strict" in auth and "mcp_bearer_required" in auth:
    print("not_strict")
else:
    print("unknown")
' 2>/dev/null) || auth_posture="unknown"
          case "${auth_posture}" in
            strict)
              log "server reports strict REST bearer enforcement"
              ;;
            not_strict)
              preflight_ok=0
              log "WARN server does not require strict REST bearer auth; a loopback"
              log "     tunnel can bypass UNITARES_HTTP_API_TOKEN. Configure"
              log "     UNITARES_MCP_BEARER_TOKENS and leave UNITARES_REST_STRICT enabled."
              ;;
            *)
              preflight_ok=0
              log "WARN server health does not report strict bearer posture; upgrade"
              log "     it before treating a tool-route response as authentication proof."
              ;;
          esac
          ;;
        *)
          preflight_ok=0
          log "WARN ${HEALTH_URL} returned ${PROBE_CODE}; the session-start hook may be OFFLINE."
          ;;
      esac
    fi

    TOOLS_URL="${BASE_URL}/v1/tools/call"
    probe_url -H 'Content-Type: application/json' --data '{}' "${TOOLS_URL}"
    code="${PROBE_CODE}"
    if [ "${PROBE_CURL_RC}" -ne 0 ]; then
      preflight_ok=0
      if [ "${code}" = "000" ]; then
        log "WARN ${TOOLS_URL} unreachable (curl ${PROBE_CURL_RC}). If the domain" \
            "is not on the environment's network allowlist the egress proxy refuses it."
      else
        log "WARN ${TOOLS_URL} transfer failed after HTTP ${code}" \
            "(curl ${PROBE_CURL_RC}); hooks may be OFFLINE."
      fi
    else
      case "${code}" in
        400)
          if [[ "${PROBE_BODY}" == *"Missing 'name' field"* ]]; then
            if [ "${auth_posture}" = "strict" ]; then
              log "server tool route usable (authenticated validation response)"
            else
              log "server tool route usable, but credential acceptance is UNVERIFIED"
            fi
          else
            preflight_ok=0
            log "WARN ${TOOLS_URL} returned an unrecognized 400; hooks may be OFFLINE."
          fi
          ;;
        401)
          preflight_ok=0
          if [ -n "${UNITARES_HTTP_API_TOKEN:-}" ]; then
            log "WARN ${TOOLS_URL} rejected the configured bearer (401); hooks are OFFLINE."
          else
            log "WARN ${TOOLS_URL} requires a bearer (401); set UNITARES_HTTP_API_TOKEN."
          fi
          ;;
        421)
          preflight_ok=0
          log "WARN ${TOOLS_URL} rejected its external Host (421); add the hostname" \
              "to UNITARES_MCP_ALLOWED_HOSTS on the server."
          ;;
        *)
          preflight_ok=0
          log "WARN ${TOOLS_URL} returned ${code}; hooks may be OFFLINE."
          ;;
      esac
    fi

    SERVER_ORIGIN=$(python3 -c '
import sys
from urllib.parse import urlsplit

parsed = urlsplit(sys.argv[1])
host = parsed.hostname or ""
if ":" in host:
    host = f"[{host}]"
is_default_port = (parsed.scheme == "https" and parsed.port == 443) or (
    parsed.scheme == "http" and parsed.port == 80
)
port = f":{parsed.port}" if parsed.port and not is_default_port else ""
print(f"{parsed.scheme}://{host}{port}")
' "${BASE_URL}" 2>/dev/null) || SERVER_ORIGIN="${BASE_URL}"
    MCP_URL="${BASE_URL}/mcp/"
    MCP_INITIALIZE='{"jsonrpc":"2.0","id":"unitares-cloud-preflight","method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"unitares-cloud-preflight","version":"1.0"}}}'
    probe_url -H "Origin: ${SERVER_ORIGIN}" \
      -H 'Accept: application/json, text/event-stream' \
      -H 'Content-Type: application/json' --data "${MCP_INITIALIZE}" "${MCP_URL}"
    code="${PROBE_CODE}"
    if [ "${PROBE_CURL_RC}" -ne 0 ]; then
      preflight_ok=0
      log "WARN ${MCP_URL} transport gate probe failed after HTTP ${code}" \
          "(curl ${PROBE_CURL_RC}); MCP clients may be OFFLINE."
    else
      case "${code}" in
        200)
          mcp_probe_result=$(printf '%s' "${PROBE_BODY}" | python3 -c '
import json
import sys

body = sys.stdin.read()
candidates = [body]
candidates.extend(
    line.removeprefix("data:").strip()
    for line in body.splitlines()
    if line.startswith("data:")
)
for candidate in candidates:
    try:
        payload = json.loads(candidate)
    except (json.JSONDecodeError, TypeError):
        continue
    result = payload.get("result") if isinstance(payload, dict) else None
    if (
        payload.get("jsonrpc") == "2.0"
        and payload.get("id") == "unitares-cloud-preflight"
        and isinstance(result, dict)
        and result.get("protocolVersion")
        and isinstance(result.get("serverInfo"), dict)
        # "governance-monitor-v1" was the name until the rename to "unitares";
        # accept both so a cloud session still verifies a not-yet-redeployed server.
        and result["serverInfo"].get("name") in ("unitares", "governance-monitor-v1")
    ):
        print("valid")
        break
else:
    print("invalid")
' 2>/dev/null) || mcp_probe_result="invalid"
          if [ "${mcp_probe_result}" = "valid" ]; then
            log "UNITARES MCP initialize succeeded through the Host/Origin gates"
          else
            preflight_ok=0
            log "WARN ${MCP_URL} returned 200 without a valid UNITARES MCP"
            log "     initialize response; a proxy or WAF may be misrouting the path."
          fi
          ;;
        401)
          preflight_ok=0
          log "WARN ${MCP_URL} rejected the configured bearer (401); MCP clients are OFFLINE."
          ;;
        403)
          preflight_ok=0
          log "WARN ${MCP_URL} rejected Origin ${SERVER_ORIGIN} (403); add it to"
          log "     UNITARES_MCP_ALLOWED_ORIGINS on the server."
          ;;
        421)
          preflight_ok=0
          log "WARN ${MCP_URL} rejected its external Host (421); add the hostname"
          log "     to UNITARES_MCP_ALLOWED_HOSTS on the server."
          ;;
        *)
          preflight_ok=0
          log "WARN ${MCP_URL} returned ${code}; MCP clients may be OFFLINE."
          ;;
      esac
    fi
  fi
fi

if [ -z "${UNITARES_HTTP_API_TOKEN:-}" ]; then
  if [ "${proxy_auth_configured}" -eq 1 ]; then
    log "note UNITARES_HTTP_API_TOKEN intentionally unset; the environment proxy"
    log "     supplies hook authentication after launch. Attribution is session-bound."
  else
    preflight_ok=0
    log "WARN UNITARES_HTTP_API_TOKEN unset — REST hooks need another accepted"
    log "     authentication path or they receive 401. Attribution is session-bound."
  fi
fi

# The lease plane is a loopback service on the operator's machine. Absent here,
# the pre-edit hook normally fails open at connection-refused speed. The
# explicit REQUIRED policy is different: it overrides ENABLED=0 and blocks.
lease_required=$(printf '%s' "${UNITARES_FILE_LEASES_REQUIRED:-0}" \
  | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
case "${lease_required}" in
  1|true|on|yes)
    preflight_ok=0
    log "WARN UNITARES_FILE_LEASES_REQUIRED is true; pre-edit will block without" \
        "an in-container lease plane. Set it to 0 for the documented cloud posture."
    ;;
  *)
    if [ "${UNITARES_FILE_LEASES_ENABLED:-1}" != "0" ]; then
      log "note file leases enabled but no lease plane in-container; pre-edit fails open."
    fi
    ;;
esac

if [ "${auth_probe_deferred}" -eq 1 ]; then
  log "done with warnings — hook authentication remains UNVERIFIED after setup."
elif [ "${preflight_ok}" -eq 1 ]; then
  if [ "${runtime_preflight}" -eq 1 ]; then
    log "runtime endpoint/authentication checks passed; hook activation is not verified by this command."
  else
    log "done"
  fi
else
  log "done with warnings — governance hooks are not fully usable."
  if [ "${runtime_preflight}" -eq 1 ]; then
    exit 1
  fi
fi
exit 0
