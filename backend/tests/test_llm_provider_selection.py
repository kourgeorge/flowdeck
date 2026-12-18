"""System-started runs must use the same provider as user-started ones.

Event-monitor re-runs and the major-ticker sync used to hardcode "azure", so a server
configured with LLM_PROVIDER set to another provider ran user analyses fine while every
system@flowdeck.internal run failed on missing AZURE_OPENAI_* credentials.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from dotenv import dotenv_values

import sync_major_stocks
from ai_engine.llm_provider import configured_provider, get_config_from_env
from services import event_monitor_service as ems


class _RecordingAnalysisService:
    def __init__(self):
        self.calls = []

    def start_analysis(self, **kwargs):
        self.calls.append(kwargs)
        return (kwargs.get("analysis_run_id"), False)


def test_configured_provider_reads_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "  OpenAI\n")
    assert configured_provider() == "openai"


_PROVIDER_ENV = (
    "LLM_PROVIDER",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "CEREBRAS_API_KEY",
)


def _set_env(monkeypatch, **env):
    for name in _PROVIDER_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


def test_configured_provider_defaults_to_openai_when_unset_or_blank(monkeypatch):
    # Azure is only the default when its credentials are actually there.
    _set_env(monkeypatch)
    assert configured_provider() == "openai"
    monkeypatch.setenv("LLM_PROVIDER", "   ")
    assert configured_provider() == "openai"


@pytest.mark.parametrize(
    "env, expected",
    [
        ({"OPENAI_API_KEY": "sk-test"}, "openai"),
        ({"AZURE_OPENAI_ENDPOINT": "https://x.openai.azure.com", "AZURE_OPENAI_API_KEY": "k"}, "azure"),
        ({"LLM_PROVIDER": "cerebras", "AZURE_OPENAI_ENDPOINT": "https://x", "AZURE_OPENAI_API_KEY": "k"}, "cerebras"),
        ({"LLM_PROVIDER": "azure"}, "azure"),
    ],
)
def test_analyses_and_chat_resolve_the_same_provider(monkeypatch, env, expected):
    # Analyses go through configured_provider(), chat through get_config_from_env();
    # with only OPENAI_API_KEY set they once disagreed (azure vs openai).
    _set_env(monkeypatch, **env)
    assert configured_provider() == expected
    assert get_config_from_env()["llm_provider"] == expected


def test_env_example_sets_llm_provider_at_most_once():
    # dotenv keeps only the last value for a repeated key, so count active lines too:
    # two active LLM_PROVIDER lines once sent a copied file to Cerebras with a placeholder key.
    path = Path(__file__).resolve().parents[1] / ".env.example"
    values = dotenv_values(path)
    active = [
        line for line in path.read_text().splitlines()
        if line.strip().startswith("LLM_PROVIDER=")
    ]
    assert len(active) <= 1
    assert "LLM_PROVIDER" not in values or len(active) == 1


def test_event_monitor_rerun_uses_configured_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "cerebras")
    monkeypatch.setattr(ems.token_service, "record_analysis_run", lambda *a, **k: 42)
    service = _RecordingAnalysisService()

    ems._start_rerun(None, "AMZN", creator_id=1, analysis_date="2026-10-13", analysis_service=service)

    assert service.calls[0]["llm_provider"] == "cerebras"


def test_major_ticker_sync_uses_configured_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setattr(sync_major_stocks.token_service, "record_analysis_run", lambda *a, **k: 42)
    service = _RecordingAnalysisService()

    sync_major_stocks.run_analyses_for_tickers(
        ["BMNR"], "2026-10-13", service, db=None, creator_id=1, wait_for_completion=False
    )

    assert service.calls[0]["llm_provider"] == "openai"


def test_empty_llm_provider_with_only_openai_key_resolves_to_openai(monkeypatch):
    # docker/compose.yml passes LLM_PROVIDER through as "" when the user leaves it out.
    _set_env(monkeypatch, LLM_PROVIDER="", OPENAI_API_KEY="sk-test")
    assert configured_provider() == "openai"
    assert get_config_from_env()["llm_provider"] == "openai"


_MODEL_ENV = ("DEEP_THINK_MODEL", "QUICK_THINK_MODEL", "CHAT_MODEL")


def _set_provider_only(monkeypatch, provider, **env):
    _set_env(monkeypatch, LLM_PROVIDER=provider)
    for name in _MODEL_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    "provider, deep, quick",
    [
        ("azure", "gpt-4o", "gpt-4o-mini"),
        ("cerebras", "gpt-oss-120b", "gpt-oss-120b"),
        ("openai", "gpt-4o", "gpt-4o-mini"),
    ],
)
def test_model_defaults_per_provider(monkeypatch, provider, deep, quick):
    _set_provider_only(monkeypatch, provider)
    cfg = get_config_from_env()
    assert cfg["llm_provider"] == provider
    assert cfg["deep_think_llm"] == deep
    assert cfg["quick_think_llm"] == quick


@pytest.mark.parametrize("provider", ["azure", "cerebras", "openai"])
def test_model_env_and_overrides_per_provider(monkeypatch, provider):
    _set_provider_only(monkeypatch, provider, DEEP_THINK_MODEL="env-deep", QUICK_THINK_MODEL="env-quick")
    cfg = get_config_from_env()
    assert (cfg["deep_think_llm"], cfg["quick_think_llm"]) == ("env-deep", "env-quick")

    cfg = get_config_from_env({"deep_think_llm": "ovr-deep", "quick_think_llm": "ovr-quick"})
    assert (cfg["deep_think_llm"], cfg["quick_think_llm"]) == ("ovr-deep", "ovr-quick")


@pytest.mark.parametrize("provider", ["azure", "cerebras"])
def test_chat_model_not_set_for_azure_or_cerebras(monkeypatch, provider):
    # Chat for these providers falls back to the deep model inside _model_for_role.
    _set_provider_only(monkeypatch, provider, CHAT_MODEL="env-chat")
    assert "chat_model" not in get_config_from_env({"chat_model": "ovr-chat"})


def test_chat_model_for_openai_is_override_then_env_then_deep(monkeypatch):
    _set_provider_only(monkeypatch, "openai", DEEP_THINK_MODEL="env-deep")
    assert get_config_from_env()["chat_model"] == "env-deep"
    monkeypatch.setenv("CHAT_MODEL", "env-chat")
    assert get_config_from_env()["chat_model"] == "env-chat"
    assert get_config_from_env({"chat_model": "ovr-chat"})["chat_model"] == "ovr-chat"


def test_chat_model_also_set_for_other_providers(monkeypatch):
    # Every provider outside azure/cerebras (ollama, anthropic, ...) takes the openai branch.
    _set_provider_only(monkeypatch, "anthropic")
    cfg = get_config_from_env()
    assert cfg["llm_provider"] == "anthropic"
    assert (cfg["deep_think_llm"], cfg["quick_think_llm"], cfg["chat_model"]) == (
        "gpt-4o", "gpt-4o-mini", "gpt-4o",
    )


def test_raw_cli_provider_override_matches_configured_provider(monkeypatch):
    # The standalone runner and consistency script pass their raw --llm-provider
    # (default "") straight through; blank must fall back like configured_provider().
    _set_env(monkeypatch, LLM_PROVIDER="cerebras")
    assert get_config_from_env({"llm_provider": ""})["llm_provider"] == "cerebras"
    assert get_config_from_env({"llm_provider": "  OpenAI "})["llm_provider"] == "openai"


def test_docker_compose_does_not_default_llm_provider_to_azure():
    # compose.yml once set LLM_PROVIDER=${LLM_PROVIDER:-azure}, so OpenAI-only Docker
    # setups failed every analysis and chat turn on missing AZURE_OPENAI_* credentials.
    compose = Path(__file__).resolve().parents[2] / "docker" / "compose.yml"
    lines = [
        line.strip() for line in compose.read_text().splitlines()
        if "LLM_PROVIDER=" in line and not line.strip().startswith("#")
    ]
    assert lines, "compose.yml no longer passes LLM_PROVIDER through"
    for line in lines:
        assert "azure" not in line.lower(), line
