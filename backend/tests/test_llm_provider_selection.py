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
