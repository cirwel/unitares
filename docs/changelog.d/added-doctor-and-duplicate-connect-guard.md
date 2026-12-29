### Added
- `unitares doctor` (`--json`, `--no-probe`): read-only diagnostics (`unitares.doctor.v1`) reporting server health, deployment profile consistency across `UNITARES_SERVER_URL` / `LEASE_PLANE_BASE_URL` / client targets, live MCP initialize probe, `/usr/bin/python3` hook prerequisite, and five separate per-client layers (`registration`, `reachability`, `auth`, `trust`, `enforcement`).
- Duplicate-registration detection and safe, reversible manual-entry cleanup in `unitares connect` when both the governance plugin and a manual `unitares` entry are enabled on Claude Code or Codex.
