"""
Offline tests for /provider configuration & hot-swap:
- app/services/provider_config.py
- app/cli.py /provider handler (no inline secrets, hidden getpass, Tab completion)
"""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

import pytest

from repoweave.cli import _complete_candidates, run_repl
from repoweave.config import Settings
from repoweave.inference.factory import LLMError
from repoweave.repositories.in_memory import InMemoryConversationRepository
from repoweave.services import provider_config
from repoweave.services.artifact_store import ArtifactStore
from repoweave.services.context_manager import ContextManager
from repoweave.services.conversation_service import ConversationService


class _FakeTokenCounter:
    MESSAGE_OVERHEAD_TOKENS = 4

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4) if text else 0

    def count_tokens_in_message(self, message: dict[str, Any]) -> int:
        return (
            self.count_tokens(str(message.get("role", "")))
            + self.count_tokens(str(message.get("content", "")))
            + self.MESSAGE_OVERHEAD_TOKENS
        )

    def count_tokens_in_messages(self, messages: list[dict[str, Any]]) -> int:
        return sum(self.count_tokens_in_message(m) for m in messages)

    def truncate_to_token_limit(self, text: str, max_tokens: int, from_end: bool = False) -> str:
        return text[: max_tokens * 4] if max_tokens > 0 else ""


class _FakeCompactor:
    def __init__(self) -> None:
        self.llm: Any = "old-llm"


class _FakeMemoryExtractor:
    def __init__(self) -> None:
        self.llm_client: Any = "old-extractor"


class _DummyInference:
    model_name = "old-model"

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        return "ok"


def _make_settings() -> Settings:
    return Settings(
        llm_provider="ollama",
        model_name="qwen2.5:7b",
        openai_api_key=None,
        gemini_api_key=None,
        groq_api_key=None,
    )


def test_save_and_load_provider_config_uses_0600_and_no_secret_logs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "config.json"
    secret = "sk-super-secret-value-123"
    saved_path = provider_config.save_provider_config(
        {"provider": "openai", "model": "gpt-4o-mini", "keys": {"openai": secret}},
        config_path=cfg_path,
    )

    assert saved_path == cfg_path
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert provider_config.load_provider_config(cfg_path)["provider"] == "openai"

    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_load_provider_config_handles_missing_and_corrupt_json(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert provider_config.load_provider_config(missing) == {}

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    assert provider_config.load_provider_config(corrupt) == {}

    non_dict = tmp_path / "list.json"
    non_dict.write_text('["a", "b"]', encoding="utf-8")
    assert provider_config.load_provider_config(non_dict) == {}


def test_apply_provider_settings_rolls_back_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_settings()

    with pytest.raises(ValueError, match="Unsupported provider"):
        provider_config.apply_provider_settings(cfg, "unknown_vendor")
    assert cfg.llm_provider == "ollama"

    def fail_missing_pkg(s: Settings, temperature: float = 0.0) -> Any:
        raise ModuleNotFoundError("No module named 'langchain_openai'")

    monkeypatch.setattr(provider_config, "build_chat_model", fail_missing_pkg)

    with pytest.raises(LLMError, match="pip install langchain-openai"):
        provider_config.apply_provider_settings(cfg, "openai", "gpt-4.1", api_key="sk-temp")

    # Full rollback verified (including provider's own key field)
    assert cfg.llm_provider == "ollama"
    assert cfg.model_name == "qwen2.5:7b"
    assert cfg.openai_api_key is None


def test_apply_provider_settings_and_hot_swap_updates_all_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_settings()
    fake_model = object()
    monkeypatch.setattr(provider_config, "build_chat_model", lambda s, temperature=0.0: fake_model)
    monkeypatch.setattr(
        provider_config,
        "LLMClient",
        lambda settings, temperature=0.0: {"provider": settings.llm_provider, "model": settings.model_name},
    )

    provider_config.apply_provider_settings(cfg, "OpenAI", "gpt-4.1", api_key="sk-test-key")
    assert cfg.llm_provider == "openai"
    assert cfg.model_name == "gpt-4.1"
    assert cfg.openai_api_key is not None

    status = provider_config.format_provider_status(cfg)
    assert "Active: openai / gpt-4.1" in status
    assert "openai=set" in status
    assert "sk-test-key" not in status

    svc = ConversationService(
        conversation_repository=InMemoryConversationRepository(),
        inference_client=_DummyInference(),
        context_manager=ContextManager(token_counter=_FakeTokenCounter()),
        compactor=_FakeCompactor(),
        memory_extractor=_FakeMemoryExtractor(),
    )
    provider_config.hot_swap_service_clients(svc, cfg)

    expected = {"provider": "openai", "model": "gpt-4.1"}
    assert svc.inference_client == expected
    assert svc.compactor.llm == expected
    assert svc.memory_extractor.llm_client == expected


def test_cli_provider_command_flows_and_tab_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.json"
    test_settings = _make_settings()

    import repoweave.cli as cli_mod

    monkeypatch.setattr(cli_mod, "settings", test_settings)
    monkeypatch.setattr(provider_config, "build_chat_model", lambda s, temperature=0.0: object())
    monkeypatch.setattr(
        provider_config,
        "LLMClient",
        lambda settings, temperature=0.0: _DummyInference(),
    )

    svc = ConversationService(
        conversation_repository=InMemoryConversationRepository(),
        inference_client=_DummyInference(),
        context_manager=ContextManager(token_counter=_FakeTokenCounter()),
        compactor=object(),
        artifact_store=ArtifactStore(base_dir=tmp_path / "artifacts"),
    )

    commands = iter(
        [
            "/provider",
            "/provider openai gpt-4o-mini sk-leaked-inline",
            "/provider openai gpt-4.1",
            "/provider reset",
            "/exit",
        ]
    )
    outputs: list[str] = []
    secret_prompts: list[str] = []

    def fake_secret_input(prompt: str) -> str:
        secret_prompts.append(prompt)
        return "sk-hidden-ok"

    run_repl(
        service=svc,
        conversation_id="prov-test",
        input_fn=lambda _: next(commands),
        output_fn=outputs.append,
        secret_input_fn=fake_secret_input,
        config_path=cfg_path,
    )

    joined = "\n".join(outputs)
    assert "Active: ollama / qwen2.5:7b" in joined
    assert "do NOT pass API keys inline" in joined
    assert len(secret_prompts) == 1
    assert "Connected: openai / gpt-4.1" in joined
    assert "sk-hidden-ok" not in joined
    assert "Cleared saved provider config" in joined
    assert not cfg_path.exists()

    # Tab completion checks
    assert _complete_candidates("/pro", "/pro", 0) == ["/provider"]
    assert _complete_candidates("g", "/provider g", 10) == ["gemini", "groq"]
    assert _complete_candidates("r", "/provider r", 10) == ["reset"]
