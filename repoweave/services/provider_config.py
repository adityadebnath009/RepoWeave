"""
provider_config.py - Secure Multi-Provider Configuration & Hot-Swap Service.

Persists active provider, model, and API keys to ~/.repoweave/config.json with
owner-only (0o600) permissions using atomic writes. Never logs or prints secret values.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from repoweave.config import Settings
from repoweave.inference.factory import LLMError, build_chat_model
from repoweave.inference.llm_client import LLMClient
from repoweave.logging import get_logger, log_event

DEFAULT_CONFIG_PATH = Path.home() / ".repoweave" / "config.json"
logger = get_logger("repoweave.services.provider_config")


@dataclasses.dataclass(frozen=True)
class ProviderSpec:
    key_attr: str | None
    default_model: str
    install_package: str
    requires_key: bool


PROVIDERS: dict[str, ProviderSpec] = {
    "ollama": ProviderSpec(None, "qwen2.5:7b", "langchain-ollama", False),
    "openai": ProviderSpec("openai_api_key", "gpt-4o-mini", "langchain-openai", True),
    "gemini": ProviderSpec("gemini_api_key", "gemini-2.0-flash", "langchain-google-genai", True),
    "groq": ProviderSpec("groq_api_key", "llama-3.3-70b-versatile", "langchain-groq", True),
}


def load_provider_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Loads ~/.repoweave/config.json; returns {} when missing or corrupted."""
    if not config_path.is_file():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            log_event(
                logger,
                "provider_config_corrupt",
                level=logging.WARNING,
                path=str(config_path),
                error="Expected top-level JSON object",
            )
            return {}
        return data
    except (json.JSONDecodeError, OSError) as exc:
        log_event(
            logger,
            "provider_config_corrupt",
            level=logging.WARNING,
            path=str(config_path),
            error=str(exc),
        )
        return {}


def save_provider_config(data: dict[str, Any], config_path: Path = DEFAULT_CONFIG_PATH) -> Path:
    """
    Atomically writes provider configuration with owner-only (0o600) permissions.
    Never logs secret values.
    """
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_path.parent,
            prefix=".config_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(data, handle, indent=2)
        # Lock permissions before moving into place so the file is never world-readable
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, config_path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    log_event(
        logger,
        "provider_config_saved",
        provider=data.get("provider"),
        model=data.get("model"),
        path=str(config_path),
    )
    return config_path


def apply_provider_settings(
    settings_obj: Settings,
    provider: str,
    model_name: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> Settings:
    """
    Applies provider/model/key to `settings_obj` and validates via build_chat_model().
    Rolls back every modified field if validation fails.
    """
    normalized = provider.strip().lower()
    spec = PROVIDERS.get(normalized)
    if spec is None:
        valid = ", ".join(PROVIDERS)
        raise ValueError(f"Unsupported provider {provider!r}. Valid providers: {valid}")

    # Snapshot current values (including this provider's own key attribute) for rollback
    old_provider = settings_obj.llm_provider
    old_model = settings_obj.model_name
    old_base_url = settings_obj.ai_base_url
    old_key = getattr(settings_obj, spec.key_attr) if spec.key_attr else None

    def _rollback() -> None:
        settings_obj.llm_provider = old_provider
        settings_obj.model_name = old_model
        settings_obj.ai_base_url = old_base_url
        if spec.key_attr:
            setattr(settings_obj, spec.key_attr, old_key)

    settings_obj.llm_provider = normalized
    settings_obj.model_name = (model_name or "").strip() or spec.default_model
    if base_url and normalized == "ollama":
        settings_obj.ai_base_url = base_url.strip()
    if api_key and api_key.strip() and spec.key_attr:
        setattr(settings_obj, spec.key_attr, SecretStr(api_key.strip()))

    try:
        build_chat_model(settings_obj, temperature=0.0)
    except ModuleNotFoundError as exc:
        _rollback()
        raise LLMError(
            f"Missing package for '{normalized}'. "
            f"Run: pip install {spec.install_package}  (or pip install 'repoweave-cli[{normalized}]')"
        ) from exc
    except Exception:
        _rollback()
        raise

    return settings_obj


def hot_swap_service_clients(service: Any, settings_obj: Settings) -> None:
    """Rebuilds LLMClient and swaps chat, compactor, and memory extractor in place."""
    client = LLMClient(settings=settings_obj, temperature=0.0)
    service.inference_client = client
    if service.compactor is not None and hasattr(service.compactor, "llm"):
        service.compactor.llm = client
    if service.memory_extractor is not None and hasattr(service.memory_extractor, "llm_client"):
        service.memory_extractor.llm_client = client


def format_provider_status(settings_obj: Settings) -> str:
    """Returns active provider/model and key presence without exposing any secret text."""
    key_statuses: list[str] = []
    for name, spec in PROVIDERS.items():
        if not spec.requires_key or not spec.key_attr:
            continue
        is_set = bool(getattr(settings_obj, spec.key_attr, None))
        key_statuses.append(f"{name}={'set' if is_set else 'missing'}")

    return (
        f"Active: {settings_obj.llm_provider} / {settings_obj.model_name}\n"
        f"Configured keys: {', '.join(key_statuses)}"
    )


def reset_provider_config(config_path: Path = DEFAULT_CONFIG_PATH) -> bool:
    """Deletes the saved provider config file if present."""
    if not config_path.is_file():
        return False
    config_path.unlink()
    log_event(logger, "provider_config_reset", path=str(config_path))
    return True
