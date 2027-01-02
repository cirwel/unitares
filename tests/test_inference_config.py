"""inference-hosts-config-v0 step 1: vocabulary, fail-closed parser, registry family, doctor."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

from src import inference_config as ic

VALID = """
version: 1
hosts:
  antigravity:host-adapter: { enabled: true, family: google }
  external:acme/glm:
    kind: cli
    adapter: claude_code
    model: glm-5.3
    family: zhipu
    env: { ANTHROPIC_BASE_URL: "https://api.z.ai/api/anthropic" }
    secrets: { ANTHROPIC_API_KEY: ZAI_API_KEY }
    egress_class: public_only
    may_approve: false
  external:acme/vllm-lab:
    kind: openai_http
    base_url: "https://vllm.lab.internal/v1"
    model: qwen3-coder
    family: other:qwen
    api_key_env: VLLM_LAB_KEY
    egress_class: agent_work
jobs:
  consult.thorough: { mode: first_answer, prefer: [claude:host-adapter, codex:host-adapter, antigravity:host-adapter] }
  pr_review: { prefer: [codex:host-adapter, claude:host-adapter, antigravity:host-adapter, external:acme/glm] }
"""


def _write(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    p = tmp_path / "inference.yaml"
    p.write_text(text)
    p.chmod(mode)
    return p


@pytest.fixture(autouse=True)
def _fresh_cache():
    ic._cache.update(key=None, result=None)
    yield
    ic._cache.update(key=None, result=None)


def test_valid_file_parses_hosts_jobs_and_digest():
    cfg = ic.parse_text(VALID)
    assert cfg.hosts["external:acme/glm"].family == "zhipu"
    assert cfg.hosts["external:acme/glm"].egress_class == "public_only"
    assert cfg.hosts["codex:host-adapter"].family == "openai"  # builtin default kept
    assert cfg.jobs["pr_review"].mode == "collect_families"
    assert cfg.jobs["pr_review"].prefer[-1] == "external:acme/glm"
    assert cfg.digest.startswith("sha256:")


def test_defaults_without_a_file_name():
    result = ic.load({})
    assert result.state == "defaults"
    assert set(result.config.hosts) == set(ic.BUILTIN_DEFAULT_FAMILY)
    assert result.config.jobs == {}


@pytest.mark.parametrize("text,where,needle", [
    ("version: 1\nhosts: {}\nhosts: {}\n", "line 3", "duplicate key"),
    ("version: 2\n", "version", "must be 1"),
    ("version: 1\nrouters: {}\n", "file", "unknown field"),
    ("version: 1\nhosts:\n  codex:host-adapter: { family: martian }\n", "hosts.codex:host-adapter.family", "unknown family"),
    ("version: 1\nhosts:\n  codex:host-adapter: { argv: [x] }\n", "hosts.codex:host-adapter", "unknown field"),
    ("version: 1\nhosts:\n  acme/glm: { kind: cli }\n", "hosts.acme/glm", "external:<operator>/<name>"),
    ("version: 1\nhosts:\n  external:acme/x: { kind: shell }\n", "hosts.external:acme/x.kind", "must be one of"),
    ("version: 1\nhosts:\n  external:acme/x: { kind: openai_http, model: m, family: openai, egress_class: agent_work,"
     " base_url: 'https://h/v1', api_key_env: sk-live-abc123 }\n", "hosts.external:acme/x.api_key_env", "never a secret value"),
    ("version: 1\nhosts:\n  external:acme/x: { kind: cli, adapter: claude_code, model: m, family: zhipu,"
     " egress_class: public_only, secrets: { ANTHROPIC_API_KEY: 'a1b2-c3d4' } }\n",
     "hosts.external:acme/x.secrets.ANTHROPIC_API_KEY", "never a secret value"),
    ("version: 1\nhosts:\n  external:acme/x: { kind: cli, adapter: claude_code, model: m, family: zhipu }\n",
     "hosts.external:acme/x.egress_class", "required"),
    ("version: 1\njobs:\n  summarize: { prefer: [ollama:local] }\n", "jobs.summarize", "unknown job"),
    ("version: 1\njobs:\n  pr_review: { mode: first_answer, prefer: [codex:host-adapter] }\n", "jobs.pr_review.mode", "collect_families"),
    ("version: 1\njobs:\n  consult.thorough: { prefer: [codex:host-adapter, codex:host-adapter] }\n", "jobs.consult.thorough.prefer", "twice"),
    ("version: 1\njobs:\n  consult.thorough: { prefer: [external:acme/nope] }\n", "jobs.consult.thorough.prefer", "declared nowhere"),
    ("version: 1\njobs:\n  consult.thorough: { prefer: [codex:host-adapter], explicit_only: codex:host-adapter }\n",
     "jobs.consult.thorough.explicit_only", "list"),
    ("version: 1\njobs:\n  consult.thorough: { prefer: [codex:host-adapter], explicit_only: [claude:host-adapter] }\n",
     "jobs.consult.thorough.explicit_only", "prefer"),
    ("version: 1\njobs:\n  consult.thorough: { prefer: [codex:host-adapter], explicit_only: [codex:host-adapter, codex:host-adapter] }\n",
     "jobs.consult.thorough.explicit_only", "twice"),
    ("version: 1\njobs:\n  dialectic_reviewer: { prefer: [codex:host-adapter], explicit_only: [] }\n",
     "jobs.dialectic_reviewer", "unknown field"),
    ("version: 1\njobs:\n  dialectic_reviewer: { prefer: [codex:host-adapter, claude:host-adapter, antigravity:host-adapter,"
     " hf:router] }\n", "jobs.dialectic_reviewer.prefer", "at most 3"),
    ("version: 1\njobs:\n  consult.thorough: { prefer: [codex:host-adapter, claude:host-adapter, antigravity:host-adapter,"
     " hermes:host-adapter, muse:host-adapter, grok:host-adapter, opencode:host-adapter, hf:router] }\n", "jobs.consult.thorough.prefer", "at most 7"),
])
def test_each_error_names_where_it_failed(text, where, needle):
    with pytest.raises(ic.InferenceConfigError) as exc:
        ic.parse_text(text)
    assert exc.value.where == where, str(exc.value)
    assert needle in exc.value.problem


def test_consult_thorough_accepts_four_builtin_hosts():
    cfg = ic.parse_text(
        "version: 1\njobs:\n  consult.thorough:\n"
        "    prefer: [claude:host-adapter, codex:host-adapter, antigravity:host-adapter, hermes:host-adapter]\n"
    )
    assert len(cfg.jobs["consult.thorough"].prefer) == 4


def test_xai_is_a_known_family_for_the_grok_builtin():
    assert "xai" in ic.FAMILIES
    cfg = ic.parse_text(
        "version: 1\nhosts:\n  grok:host-adapter: { family: xai }\n"
        "jobs:\n  consult.thorough:\n"
        "    prefer: [grok:host-adapter]\n"
    )
    assert cfg.hosts["grok:host-adapter"].family == "xai"
    assert ic.host_family("grok:host-adapter", {}) == "xai"


def test_family_inference_uses_token_boundaries_for_xai_and_muse():
    assert ic._infer_family_from_model("grok-4.7") == "xai"
    assert ic._infer_family_from_model("xai/grok-4") == "xai"
    assert ic._infer_family_from_model("vertexai/deepseek-r1") == "deepseek"
    assert ic._infer_family_from_model("vertex-ai/deepseek-r1") == "deepseek"
    assert ic._infer_family_from_model("opencode/deepseek-v4.1-flash-free") == "deepseek"
    assert ic._infer_family_from_model("x-ai/grok-4") == "xai"
    assert ic._infer_family_from_model("muse-wonder-1.0") == "meta"
    assert ic._infer_family_from_model("amuse") == "unknown"
    assert ic._infer_family_from_model("museum") == "unknown"
    assert ic._infer_family_from_model("amuse-wonder") == "unknown"
    assert ic._infer_family_from_model("grok4") == "xai"
    assert ic._infer_family_from_model("x_ai/beta") == "xai"
    assert ic.infer_family_from_model("opus") == "anthropic"
    assert ic.infer_family_from_model("sonnet[1m]") == "anthropic"
    assert ic.infer_family_from_model("haiku") == "anthropic"
    assert ic.infer_family_from_model("fable") == "anthropic"
    assert ic.infer_family_from_model("o3") == "openai"
    assert ic.infer_family_from_model("o4-mini") == "openai"
    assert ic.infer_family_from_model("metal") == "unknown"


def test_grok_and_muse_default_family_follow_env_override_unless_declared(tmp_path):
    assert ic.host_family("grok:host-adapter", {}) == "xai"
    assert ic.host_family("muse:host-adapter", {}) == "meta"
    assert ic.host_family(
        "grok:host-adapter", {"UNITARES_GROK_MODEL": "anthropic/claude-opus-4-6"}
    ) == "anthropic"
    assert ic.host_family(
        "muse:host-adapter", {"UNITARES_MUSE_MODEL": "openai/gpt-5.4"}
    ) == "openai"
    assert ic.host_family(
        "hermes:host-adapter", {"UNITARES_HERMES_MODEL": "vertexai/deepseek-r1"}
    ) == "deepseek"
    assert ic.host_family("opencode:host-adapter", {}) == "deepseek"

    cfg_path = _write(tmp_path, "version: 1\nhosts:\n  grok:host-adapter: { family: other:acme }\n")
    assert ic.host_family(
        "grok:host-adapter",
        {ic.HOSTS_FILE_ENV: str(cfg_path), "UNITARES_GROK_MODEL": "anthropic/claude-opus-4-6"},
    ) == "other:acme"


def test_hermes_default_family_follows_env_override_unless_declared(tmp_path):
    assert ic.host_family("hermes:host-adapter", {}) == "zhipu"
    assert ic.host_family("hermes:host-adapter", {"UNITARES_HERMES_MODEL": "openai/gpt-5.4"}) == "openai"
    assert ic.host_family("hermes:host-adapter", {"UNITARES_HERMES_MODEL": "anthropic/claude-opus-4-6"}) == "anthropic"
    assert ic.host_family("hermes:host-adapter", {"UNITARES_HERMES_MODEL": "custom/acme-model"}) == "unknown"
    # Overriding only provider still sends the default z-ai/glm-5.3 model.
    assert ic.host_family("hermes:host-adapter", {"UNITARES_HERMES_PROVIDER": "openrouter"}) == "zhipu"

    cfg_path = _write(tmp_path, "version: 1\nhosts:\n  hermes:host-adapter: { family: other:acme }\n")
    assert ic.host_family(
        "hermes:host-adapter",
        {ic.HOSTS_FILE_ENV: str(cfg_path), "UNITARES_HERMES_MODEL": "openai/gpt-5.4"},
    ) == "other:acme"

    plain_path = _write(tmp_path, "version: 1\n")
    assert ic.host_family(
        "hermes:host-adapter",
        {ic.HOSTS_FILE_ENV: str(plain_path), "UNITARES_HERMES_MODEL": "openai/gpt-5.4"},
    ) == "openai"
    assert ic.host_family(
        "hermes:host-adapter",
        {ic.HOSTS_FILE_ENV: str(plain_path), "UNITARES_HERMES_MODEL": "z-ai/glm-5.3"},
    ) == "zhipu"


def test_collect_families_job_may_list_four():
    cfg = ic.parse_text(VALID)
    assert len(cfg.jobs["pr_review"].prefer) == 4


def test_loaded_file_and_error_states(tmp_path):
    good = _write(tmp_path, VALID)
    result = ic.load({ic.HOSTS_FILE_ENV: str(good)})
    assert result.state == "loaded" and result.config.source == str(good)
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nhosts: [\n")
    bad.chmod(0o600)
    result = ic.load({ic.HOSTS_FILE_ENV: str(bad)})
    assert result.state == "error" and result.config is None  # never falls back to defaults


def test_named_but_missing_file_is_an_error_not_defaults(tmp_path):
    result = ic.load({ic.HOSTS_FILE_ENV: str(tmp_path / "absent.yaml")})
    assert result.state == "error"
    assert "does not exist" in str(result.error)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_file_writable_by_others_is_refused(tmp_path):
    p = _write(tmp_path, VALID, mode=0o666)
    result = ic.load({ic.HOSTS_FILE_ENV: str(p)})
    assert result.state == "error" and "writable by group or others" in str(result.error)


def test_registry_reports_family_additively(monkeypatch):
    monkeypatch.delenv(ic.HOSTS_FILE_ENV, raising=False)
    from src.mcp_handlers.support import inference_registry as reg

    hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert hosts["claude:host-adapter"]["family"] == "anthropic"
    assert hosts["codex:host-adapter"]["family"] == "openai"
    assert hosts["antigravity:host-adapter"]["family"] == "google"
    assert hosts["ollama:local"]["family"] == "unknown"
    # Parity: every key the registry returned before step 1 is still there.
    before = {"host_id", "display_name", "provider_kind", "transport", "configured", "available",
              "privacy_class", "cost_class", "accountability_class", "capabilities", "models",
              "implementation_status", "notes", "accepts_host_id_from", "cooldown", "extension"}
    for host in hosts.values():
        assert before <= set(host)


def test_registry_family_follows_the_operator_file(monkeypatch, tmp_path):
    p = _write(tmp_path, "version: 1\nhosts:\n  ollama:local: { family: google }\n")
    monkeypatch.setenv(ic.HOSTS_FILE_ENV, str(p))
    from src.mcp_handlers.support import inference_registry as reg

    assert reg.get_inference_host("ollama:local")["family"] == "google"


def _doctor():
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("unitares_doctor_t", root / "scripts/dev/unitares_doctor.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["unitares_doctor_t"] = mod
    spec.loader.exec_module(mod)
    return mod, root


def test_doctor_check_skips_passes_and_fails(monkeypatch, tmp_path):
    doctor, root = _doctor()
    monkeypatch.delenv(ic.HOSTS_FILE_ENV, raising=False)
    assert doctor.check_inference_hosts_file(root).status == doctor.Status.SKIP
    monkeypatch.setenv(ic.HOSTS_FILE_ENV, str(_write(tmp_path, VALID)))
    ok = doctor.check_inference_hosts_file(root)
    assert ok.status == doctor.Status.PASS and "job pr_review" in ok.detail
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\njobs:\n  summarize: { prefer: [ollama:local] }\n")
    bad.chmod(0o600)
    monkeypatch.setenv(ic.HOSTS_FILE_ENV, str(bad))
    failed = doctor.check_inference_hosts_file(root)
    assert failed.status == doctor.Status.FAIL and "jobs.summarize" in failed.message


@pytest.mark.parametrize("text,where", [
    ("version: 1\nhosts:\n  [a, b]: {}\n", "line 3"),
    ("version: 1\njobs:\n  42: value\n", "line 3"),
])
def test_non_string_mapping_keys_fail_closed(text, where, tmp_path):
    with pytest.raises(ic.InferenceConfigError) as exc:
        ic.parse_text(text)
    assert exc.value.where == where and "must be a string" in exc.value.problem
    result = ic.load({ic.HOSTS_FILE_ENV: str(_write(tmp_path, text))})
    assert result.state == "error"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_chmod_fix_takes_effect_without_restart(tmp_path):
    p = _write(tmp_path, VALID, mode=0o666)
    env = {ic.HOSTS_FILE_ENV: str(p)}
    assert ic.load(env).state == "error"
    p.chmod(0o600)
    assert ic.load(env).state == "loaded"
    p.chmod(0o666)
    assert ic.load(env).state == "error"


def test_unexpected_parser_failure_is_an_error_result(monkeypatch, tmp_path):
    p = _write(tmp_path, VALID)
    monkeypatch.setattr(ic, "parse_text", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    result = ic.load({ic.HOSTS_FILE_ENV: str(p)})
    assert result.state == "error" and "RuntimeError" in str(result.error)


_CLI = ("version: 1\nhosts:\n  external:acme/x: {{ kind: cli, adapter: claude_code, model: m, family: zhipu,"
        " egress_class: public_only, env: {{ {env} }} }}\n")


@pytest.mark.parametrize("env", [
    "ANTHROPIC_API_KEY: plain-looking-value",          # credential variable name
    "SOME_SETTING: " + "sk-" + "live1234567890abcd",   # credential-shaped value
])
def test_credentials_in_env_are_refused(env):
    with pytest.raises(ic.InferenceConfigError) as exc:
        ic.parse_text(_CLI.format(env=env))
    assert "put it under secrets" in exc.value.problem


@pytest.mark.parametrize("url", [
    "https://host.invalid bad path", "https://host:99999/v1", "https:///v1", "ftp://host/v1",
    "https://user:pass@host/v1", "https://%/v1", "https://bad_host!/v1", "https://-lead.example/v1",
])
def test_malformed_base_urls_are_refused(url):
    text = ("version: 1\nhosts:\n  external:acme/x: { kind: openai_http, model: m, family: openai,"
            f" egress_class: agent_work, base_url: '{url}' }}\n")
    with pytest.raises(ic.InferenceConfigError) as exc:
        ic.parse_text(text)
    assert exc.value.where == "hosts.external:acme/x.base_url"


@pytest.mark.parametrize("raw", ["~no-such-user-xyz/inference.yaml", "/tmp/bad\x00name.yaml"])
def test_unusable_paths_return_an_error_result(raw):
    result = ic.load({ic.HOSTS_FILE_ENV: raw})
    assert result.state == "error"


@pytest.mark.parametrize("env", ["CLAUDE_CODE_MAX_OUTPUT_TOKENS: '8192'", "API_TIMEOUT_MS: '3000000'",
                                 "ANTHROPIC_BASE_URL: 'https://api.z.ai/api/anthropic'"])
def test_ordinary_settings_in_env_are_allowed(env):
    cfg = ic.parse_text(_CLI.format(env=env))
    assert "external:acme/x" in cfg.hosts


@pytest.mark.parametrize("env", ["ANTHROPIC_AUTH_TOKEN: x", "OPENAI_APIKEY: x", "GH_PAT: x"])
def test_credential_variable_names_are_refused(env):
    with pytest.raises(ic.InferenceConfigError):
        ic.parse_text(_CLI.format(env=env))


@pytest.mark.parametrize("url", ["https://vllm.lab.internal/v1", "http://10.0.0.5:8000/v1", "http://[::1]:11434/v1",
                                 "https://api.z.ai/api/anthropic"])
def test_valid_base_urls_load(url):
    text = ("version: 1\nhosts:\n  external:acme/x: { kind: openai_http, model: m, family: openai,"
            f" egress_class: agent_work, base_url: '{url}' }}\n")
    assert "external:acme/x" in ic.parse_text(text).hosts


def _described(text: str) -> str:
    return "\n".join(ic.describe(ic.LoadResult("loaded", ic.parse_text(text), path="hosts.yaml")))


def test_describe_does_not_say_routing_ignores_the_file():
    out = _described("version: 1\njobs:\n  consult.thorough: { prefer: ['codex:host-adapter'] }\n")
    assert "job consult.thorough" in out
    assert "note:" not in out


def test_describe_distinguishes_explicit_only_hosts_from_automatic_order():
    out = _described("version: 1\njobs:\n  consult.thorough:\n"
                     "    prefer: [claude:host-adapter, codex:host-adapter]\n"
                     "    explicit_only: [claude:host-adapter]\n")
    assert "job consult.thorough (first_answer): codex:host-adapter" in out
    assert "explicit only: claude:host-adapter" in out


def test_describe_names_settings_that_have_no_effect():
    out = _described(
        "version: 1\nhosts:\n"
        "  external:acme/x: { kind: openai_http, model: m, family: openai, egress_class: agent_work,"
        " base_url: 'https://acme.example/v1' }\n"
        "jobs:\n  pr_review: { prefer: ['claude:host-adapter'] }\n")
    assert "nothing reads the pr_review job yet" in out
    assert "declared (external:) hosts cannot be called yet" in out


@pytest.mark.parametrize("ambiguous", [
    "claude-gpt-5",
    "gemini-opus",
    "antigravity/claude-opus-5-6",
    "grok-deepseek-r1",
    "meta-glm-5",
])
def test_infer_family_from_model_fails_closed_on_ambiguous_multi_family_names(ambiguous):
    assert ic.infer_family_from_model(ambiguous) == "unknown"
