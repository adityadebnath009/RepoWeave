
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from repoweave.inference.llm_client import LLMClient
from repoweave.schemas.summary import CompactionSummary
from repoweave.services.token_counter import TokenCounter

COMPACTION_SYSTEM_PROMPT = """You are a technical context compactor for an AI software engineering assistant.
Your task is to analyze the conversation history and extract a dense, factual Operational Ledger.
Do NOT write a narrative or story. Preserve critical architecture decisions, file names, constraints, and progress.
"""


class Compactor:
    """
    Distills raw conversation turns into a structured CompactionSummary
    using the unified LLMClient with bounded structured output retries.
    """

    def __init__(
        self,
        llm_client: LLMClient | None = None,
        token_counter: TokenCounter | None = None,
    ) -> None:
        
        self.llm = llm_client or LLMClient(temperature=0.0)
        self.token_counter = token_counter or TokenCounter()

    def compact_history(
        self,
        history: list[dict[str, Any]],
        existing_summary: str | None = None,
        max_input_tokens: int = 4000,
    ) -> CompactionSummary:
        # 1. Measure overhead of system prompt and previous summary
        system_cost = self.token_counter.count_tokens(COMPACTION_SYSTEM_PROMPT)
        summary_header = f"PREVIOUS_SUMMARY:\n{existing_summary}\n\n" if existing_summary else ""
        summary_cost = self.token_counter.count_tokens(summary_header)

        # Usable token budget exclusively for delta messages
        usable_budget = max(500, max_input_tokens - system_cost - summary_cost - 100)

        # 2. Pack delta messages from newest to oldest within usable_budget
        bounded_lines: list[str] = []
        accumulated_tokens = 0

        for msg in reversed(history):
            role = str(msg.get("role", "")).upper()
            content = str(msg.get("content", ""))
            line = f"[{role}] : {content}"
            line_cost = self.token_counter.count_tokens(line) + 4

            if accumulated_tokens + line_cost <= usable_budget:
                bounded_lines.append(line)
                accumulated_tokens += line_cost
            else:
                bounded_lines.append("[... earlier delta messages truncated for compaction budget ...]")
                break

        bounded_lines.reverse()

        # 3. Assemble prompt payload
        formatted_dialogue = []
        if summary_header:
            formatted_dialogue.append(summary_header)

        formatted_dialogue.append("CONVERSATION TO COMPACT:")
        formatted_dialogue.extend(bounded_lines)
        user_content = "\n".join(formatted_dialogue)

        # 4. Invoke LLM with structured output (bounded 1 retry handled by LLMClient)
        messages = [
            SystemMessage(content=COMPACTION_SYSTEM_PROMPT),
            HumanMessage(content=user_content),
        ]
        result = self.llm.invoke_structured(messages, CompactionSummary)

        return result