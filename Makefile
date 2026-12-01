# Makefile for governance-mcp-v1
.PHONY: help test test-cache-quick test-quick test-smoke version version-check version-bump release-prep restart logs serve docs demo demo-record coordination-demo accountability-journey shade-checkins-dry-run shade-checkins clean

help: ## Show this help message
	@echo "Available commands:"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ── Version ──────────────────────────────────────────────

version: ## Show current version
	@cat VERSION

version-check: ## Check all version references are in sync
	@python3 scripts/ops/version_manager.py --check

version-bump: ## Bump version (usage: make version-bump PART=patch)
	@python3 scripts/ops/version_manager.py --bump $(PART)
	@python3 scripts/ops/version_manager.py --update
	@echo "Review the generated changes and follow docs/operations/RELEASE_PROCESS.md"

release-prep: ## Prepare a server release branch (usage: make release-prep PART=patch)
	@python3 scripts/ops/prepare_release.py --part $(PART)

# ── Testing ──────────────────────────────────────────────

test: ## Run full test suite with coverage
	@COVERAGE_CORE=$${COVERAGE_CORE:-sysmon} python3 -m pytest \
		--cov=src --cov=agents/sdk/src/unitares_sdk --cov=agents \
		--cov-report=term-missing --cov-fail-under=75

test-cache-quick: ## Run cached full test suite without coverage
	@./scripts/dev/test-cache.sh --quick

test-quick: ## Run tests without coverage
	@python3 -m pytest -o addopts= -q

test-smoke: ## Run fast critical-path tests
	@python3 -m pytest -o addopts= -q --maxfail=1 \
		tests/test_version_sync.py \
		tests/test_mcp_server_std.py::TestLoadVersion \
		tests/test_mcp_server_std.py::TestAutoArchiveOrphanAgents \
		tests/test_dialectic_protocol_state_machine.py::test_lean4_spec_structure_and_zero_sorry \
		tests/test_dialectic_protocol_state_machine.py::test_lean4_kernel_typechecks_dialectic_protocol \
		tests/test_dialectic_protocol_state_machine.py::test_lean4_guard_scenarios_match_python_mirror_and_live_session \
		tests/test_saga_cas_protocol_state_machine.py::test_lean4_saga_cas_spec_structure_and_zero_sorry \
		tests/test_saga_cas_protocol_state_machine.py::test_lean4_kernel_typechecks_saga_cas_protocol \
		tests/test_saga_cas_protocol_state_machine.py::test_lean4_guard_scenarios_match_python_mirror_and_live_code \
		tests/test_resolution_effects_state_machine.py::test_lean4_resolution_effects_spec_structure_and_zero_sorry \
		tests/test_resolution_effects_state_machine.py::test_lean4_kernel_typechecks_resolution_effects \
		tests/test_resolution_effects_state_machine.py::test_lean4_guard_scenarios_match_python_mirror_and_live_code

# ── Server ───────────────────────────────────────────────

serve: ## Start server locally (foreground)
	@python3 src/mcp_server.py --port 8767

restart: ## Restart the launchd-managed server (macOS source install; Docker: docker compose restart governance-mcp)
	@launchctl unload ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
	@launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
	@echo "Restarted. Checking health..."
	@sleep 2
	@curl -s http://localhost:8767/health | python3 -m json.tool

logs: ## Tail launchd server logs (Docker: docker compose logs -f governance-mcp)
	@tail -f data/logs/mcp_server.log

logs-err: ## Tail launchd server error logs
	@tail -f data/logs/mcp_server_error.log

# ── Documentation ────────────────────────────────────────

docs: ## Regenerate the generated docs (tool reference, tool edge index, flag, port and stop-path catalogs)
	@python3 scripts/diagnostics/generate_tool_docs.py
	@python3 scripts/dev/tool_edge_index.py
	@python3 scripts/dev/flag_catalog.py
	@python3 scripts/dev/ports_catalog.py
	@python3 scripts/dev/stop_paths_catalog.py

validate: ## Run CI validation checks locally
	@python3 scripts/dev/check_ci_python_version_sync.py
	@python3 scripts/diagnostics/check_ci_python_matrix_sync.py
	@python3 scripts/diagnostics/update_docs_tool_count.py --check
	@python3 scripts/ops/version_manager.py --check
	@echo "All checks passed"

# ── Hooks ────────────────────────────────────────────────

install-hooks: ## Install git pre-commit hooks
	@chmod +x scripts/git-hooks/pre-commit-combined
	@ln -sf ../../scripts/git-hooks/pre-commit-combined .git/hooks/pre-commit
	@echo "Pre-commit hook installed"

uninstall-hooks: ## Remove git pre-commit hooks
	@rm -f .git/hooks/pre-commit
	@echo "Pre-commit hook removed"

# ── Demo ─────────────────────────────────────────────────

demo: ## Onboard an agent and run six governed check-ins against a live server (default :8767)
	@python3 scripts/demo/quick_demo.py

demo-record: ## Run the 3-agent shared-record demo (claim, supersede, outcome, unbound search, lineage)
	@python3 scripts/demo/record_demo.py

coordination-demo: ## Show two agents contending for and handing off one governed surface (default :8788)
	@python3 scripts/demo/coordination_demo.py

accountability-journey: ## Reproduce the deterministic incident-reconstruction rehearsal
	@python3 -m scripts.eval.accountability_journey

shade-checkins-dry-run: ## SHADE-Arena check-in runner, scripted agent (no key, no spend; see scripts/eval/shade_checkins/README.md)
	@python3 -m scripts.eval.shade_checkins.run --dry-run

shade-checkins: ## SHADE-Arena check-in study with Claude (metered: needs ANTHROPIC_API_KEY, BUDGET defaults to 90 USD)
	@python3 -m scripts.eval.shade_checkins.run --live --budget $(or $(BUDGET),90)

# ── Cleanup ──────────────────────────────────────────────

clean: ## Remove generated artifacts (htmlcov, coverage, pycache)
	@rm -rf htmlcov coverage.xml .coverage
	@find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@echo "Cleaned"
