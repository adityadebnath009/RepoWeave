from __future__ import annotations

import logging

from langchain_core.language_models.chat_models import BaseChatModel

from repoweave.config import Settings
from repoweave.logging import get_logger, log_event

logger = get_logger("repoweave.inference.factory")


class LLMError(Exception):
    """Raised when LLM configuration or invocation fails."""


def build_chat_model(settings: Settings, temperature: float = 0.0) -> BaseChatModel:
    provider = settings.llm_provider.strip().lower()
    model = settings.model_name.strip()

    if not model:
        raise LLMError("The LLM Model is not provided")

    if provider == "ollama":
        from langchain_ollama import ChatOllama

        base_url = settings.ai_base_url.rstrip("/").removesuffix("/v1")
        log_event(logger, "chat_model_initialized", provider=provider, model=model)
        return ChatOllama(
            base_url=base_url,
            model=model,
            temperature=temperature,
        )

    if provider == "openai":
        if not settings.openai_api_key:
            raise LLMError("OpenAI API is not configured")
        try:
            from langchain_openai import ChatOpenAI
        except ModuleNotFoundError as exc:
            raise LLMError(
                "Missing package for 'openai'. Run: pip install langchain-openai  "
                "(or pip install 'repoweave-cli[openai]')"
            ) from exc

        log_event(logger, "chat_model_initialized", provider=provider, model=model)
        return ChatOpenAI(
            model=model,
            api_key=settings.openai_api_key,
            temperature=temperature,
            timeout=settings.llm_timeout_seconds,
        )

    if provider == "gemini":
        if not settings.gemini_api_key:
            raise LLMError("Google API is not configured")
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
        except ModuleNotFoundError as exc:
            raise LLMError(
                "Missing package for 'gemini'. Run: pip install langchain-google-genai  "
                "(or pip install 'repoweave-cli[gemini]')"
            ) from exc

        log_event(logger, "chat_model_initialized", provider=provider, model=model)
        return ChatGoogleGenerativeAI(
            model=model,
            google_api_key=settings.gemini_api_key.get_secret_value(),
            temperature=temperature,
            timeout=settings.llm_timeout_seconds,
        )

    if provider == "groq":
        if not settings.groq_api_key:
            raise LLMError("Groq API is not configured")
        try:
            from langchain_groq import ChatGroq
        except ModuleNotFoundError as exc:
            raise LLMError(
                "Missing package for 'groq'. Run: pip install langchain-groq  "
                "(or pip install 'repoweave-cli[groq]')"
            ) from exc

        log_event(logger, "chat_model_initialized", provider=provider, model=model)
        return ChatGroq(
            model=model,
            api_key=settings.groq_api_key,
            temperature=temperature,
            timeout=settings.llm_timeout_seconds,
        )

    log_event(logger, "unsupported_llm_provider", level=logging.ERROR, provider=provider)
    raise LLMError(f"Unsupported LLM provider: {provider!r}")


