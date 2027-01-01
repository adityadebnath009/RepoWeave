from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool
from pydantic import BaseModel, ValidationError

from repoweave.config import Settings
from repoweave.config import settings as default_settings
from repoweave.inference.factory import LLMError, build_chat_model
from repoweave.logging import get_logger, log_event

logger = get_logger("repoweave.inference.llm_client")


def _coerce_schema[T: BaseModel](result: object, schema: type[T]) -> T:
    if isinstance(result, schema):
        return result
    if isinstance(result, dict):
        return schema.model_validate(result)
    raise ValueError(f"Expected {schema.__name__} or dict, got {type(result).__name__}")


def _to_lc_messages(
    messages: Sequence[dict[str, Any]],
    system_prompt: str | None = None,
) -> list[BaseMessage]:
    lc_messages: list[BaseMessage] = []
    has_system = bool(messages and messages[0].get("role") == "system")
    if system_prompt and not has_system:
        lc_messages.append(SystemMessage(content=system_prompt))

    for msg in messages:
        role = msg.get("role", "user")
        content = str(msg.get("content", ""))
        if role == "system":
            lc_messages.append(SystemMessage(content=content))
        elif role == "assistant":
            lc_messages.append(AIMessage(content=content))
        else:
            lc_messages.append(HumanMessage(content=content))
    return lc_messages


class LLMClient:
    """
    Unified, provider-agnostic LLM client.
    - generate(...) -> str                 (satisfies InferenceClient)
    - invoke_structured(..., schema) -> T  (bounded 1-retry Pydantic extraction)
    """

    def __init__(
        self,
        model: BaseChatModel | None = None,
        settings: Settings | None = None,
        temperature: float = 0.0,
    ) -> None:
        cfg = settings or default_settings
        self.model_name = cfg.model_name
        self.model = model or build_chat_model(cfg, temperature=temperature)

    def generate(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str | None = None,
    ) -> str:
        prompt = system_prompt or default_settings.system_prompt
        lc_messages = _to_lc_messages(messages, system_prompt=prompt)
        t0 = time.perf_counter()
        try:
            response = self.model.invoke(lc_messages)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            log_event(logger, "llm_generate_ok", model=self.model_name, latency_ms=latency_ms)
            return response.content if isinstance(response.content, str) else str(response.content)
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            log_event(logger, "llm_generate_error", level=logging.ERROR, model=self.model_name, latency_ms=latency_ms, error=str(exc))
            raise LLMError(f"LLM generation failed: {exc}") from exc

    def invoke_structured[T: BaseModel](
        self,
        messages: Sequence[BaseMessage],
        schema: type[T],
        max_retries: int = 1,
    ) -> T:
        structured = self.model.with_structured_output(schema)
        attempt_messages = list(messages)
        last_error: Exception | None = None
        t0 = time.perf_counter()

        for attempt in range(max_retries + 1):
            try:
                raw = structured.invoke(attempt_messages)
                parsed = _coerce_schema(raw, schema)
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                log_event(
                    logger,
                    "llm_structured_ok",
                    model=self.model_name,
                    schema=schema.__name__,
                    attempt=attempt + 1,
                    latency_ms=latency_ms,
                )
                return parsed
            except (ValidationError, ValueError, TypeError) as exc:
                last_error = exc
                log_event(
                    logger,
                    "llm_structured_validation_retry" if attempt < max_retries else "llm_structured_validation_failed",
                    level=logging.WARNING if attempt < max_retries else logging.ERROR,
                    model=self.model_name,
                    schema=schema.__name__,
                    attempt=attempt + 1,
                    error=str(exc),
                )
                if attempt < max_retries:
                    schema_json = json.dumps(schema.model_json_schema())
                    attempt_messages.append(
                        HumanMessage(
                            content=(
                                f"Your previous response did not match the required schema ({exc}). "
                                f"Return ONLY valid output matching this JSON schema:\n{schema_json}"
                            )
                        )
                    )
            except Exception as exc:
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                log_event(
                    logger,
                    "llm_structured_error",
                    level=logging.ERROR,
                    model=self.model_name,
                    schema=schema.__name__,
                    latency_ms=latency_ms,
                    error=str(exc),
                )
                raise LLMError(f"Structured LLM invocation failed: {exc}") from exc

        raise LLMError(
            f"LLM returned invalid {schema.__name__} after {max_retries + 1} attempts: {last_error}"
        ) from last_error

    def generate_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: Sequence[BaseTool],
        system_prompt: str | None = None,
        max_rounds: int = 3,
    ) -> str:
        """
        Bounded tool-calling loop (Agent Loop #2) with graceful plain-text fallback
        for models/providers that do not support tool calling reliably.
        """
        if not tools or not hasattr(self.model, "bind_tools"):
            return self.generate(messages=messages, system_prompt=system_prompt)

        prompt = system_prompt or default_settings.system_prompt
        lc_messages = _to_lc_messages(messages, system_prompt=prompt)
        tool_map = {t.name: t for t in tools}
        t0 = time.perf_counter()

        try:
            bound = self.model.bind_tools(list(tools))
        except (NotImplementedError, AttributeError, TypeError) as exc:
            log_event(
                logger,
                "llm_bind_tools_fallback",
                level=logging.WARNING,
                model=self.model_name,
                error=str(exc),
            )
            return self.generate(messages=messages, system_prompt=system_prompt)

        try:
            for round_idx in range(max_rounds):
                response = bound.invoke(lc_messages)
                tool_calls = getattr(response, "tool_calls", None) or []

                if not tool_calls:
                    latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                    log_event(
                        logger,
                        "llm_tool_generate_ok",
                        model=self.model_name,
                        rounds=round_idx + 1,
                        latency_ms=latency_ms,
                    )
                    return response.content if isinstance(response.content, str) else str(response.content)

                lc_messages.append(response)
                for call in tool_calls:
                    name = str(call.get("name", ""))
                    args = call.get("args", {}) or {}
                    call_id = str(call.get("id", f"{name}_{round_idx}"))
                    tool = tool_map.get(name)

                    if tool is None:
                        output = f"Unknown tool '{name}'. Available tools: {', '.join(tool_map)}."
                    else:
                        try:
                            output = str(tool.invoke(args))
                        except Exception as tool_exc:
                            output = f"Tool '{name}' failed: {tool_exc}"

                    log_event(
                        logger,
                        "llm_tool_executed",
                        model=self.model_name,
                        tool=name,
                        round=round_idx + 1,
                    )
                    lc_messages.append(ToolMessage(content=output, tool_call_id=call_id))

            # Final synthesis without tools once max_rounds is exhausted
            final_response = self.model.invoke(lc_messages)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            log_event(
                logger,
                "llm_tool_max_rounds_reached",
                level=logging.WARNING,
                model=self.model_name,
                max_rounds=max_rounds,
                latency_ms=latency_ms,
            )
            return final_response.content if isinstance(final_response.content, str) else str(final_response.content)
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            log_event(
                logger,
                "llm_tool_generate_error",
                level=logging.ERROR,
                model=self.model_name,
                latency_ms=latency_ms,
                error=str(exc),
            )
            raise LLMError(f"Tool-enabled LLM generation failed: {exc}") from exc

    def stream(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str | None = None,
    ) -> Iterator[str]:
        prompt = system_prompt or default_settings.system_prompt
        lc_messages = _to_lc_messages(messages, system_prompt=prompt)
        t0 = time.perf_counter()
        try:
            for chunk in self.model.stream(lc_messages):
                if chunk.content:
                    yield str(chunk.content)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            log_event(logger, "llm_stream_ok", model=self.model_name, latency_ms=latency_ms)
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            log_event(logger, "llm_stream_error", level=logging.ERROR, model=self.model_name, latency_ms=latency_ms, error=str(exc))
            raise LLMError(f"LLM streaming failed: {exc}") from exc
