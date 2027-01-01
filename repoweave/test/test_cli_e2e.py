"""
Offline end-to-end tests for Step 5:
- LLMClient.generate_with_tools (Agent Loop #2 bounded tool loop + fallbacks)
- ConversationService wiring (/deconstruct -> reload slice.json -> /transpose -> /export)
- app/cli.py interactive REPL commands (/help, /artifacts, /exit)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from repoweave.cli import run_repl
from repoweave.inference.llm_client import LLMClient
from repoweave.repositories.in_memory import InMemoryConversationRepository
from repoweave.schemas.chat import ChatRequest
from repoweave.schemas.slice import VerticalSlice
from repoweave.schemas.transposition import (
    AdaptationPlan,
    ComponentAction,
    ComponentMapping,
    FrameworkAgnosticIR,
    ScaffoldedFile,
    TargetLayer,
    TranspositionResult,
)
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
        if not text or max_tokens <= 0:
            return ""
        limit = max_tokens * 4
        return text[-limit:] if from_end else text[:limit]


class _NoToolsChatModel:
    def invoke(self, messages: list[Any]) -> AIMessage:
        return AIMessage(content="plain fallback reply")


class _ScriptedToolChatModel:
    """Returns a scripted sequence of AIMessages for bind_tools().invoke() and final invoke()."""

    def __init__(self, responses: list[AIMessage]) -> None:
        self._responses = list(responses)
        self.bound_tools: list[Any] = []
        self.invocations: list[list[Any]] = []

    def bind_tools(self, tools: list[Any]) -> _ScriptedToolChatModel:
        self.bound_tools = list(tools)
        return self

    def invoke(self, messages: list[Any]) -> AIMessage:
        self.invocations.append(list(messages))
        if not self._responses:
            return AIMessage(content="default final answer")
        return self._responses.pop(0)


class _StubToolInferenceClient:
    def __init__(self) -> None:
        self.model_name = "stub-local"
        self.tool_calls_seen: list[list[str]] = []

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        return "plain reply"

    def generate_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[Any],
        system_prompt: str | None = None,
        max_rounds: int = 3,
    ) -> str:
        self.tool_calls_seen.append([t.name for t in tools])
        return "tool-assisted reply"


def _make_source_repo(root: Path) -> Path:
    src = root / "source_repo"
    src.mkdir()
    (src / "retry_util.py").write_text(
        'def with_retry(fn):\n'
        '    """Retries a callable once on ValueError."""\n'
        '    try:\n'
        '        return fn()\n'
        '    except ValueError:\n'
        '        return fn()\n',
        encoding="utf-8",
    )
    return src


def _fake_transposition_runner(vslice: VerticalSlice, target_repo_path: str) -> TranspositionResult:
    plan = AdaptationPlan(
        feature_name=vslice.feature_name,
        target_root=target_repo_path,
        mappings=[
            ComponentMapping(
                source_id="retry_service",
                target_layer=TargetLayer.SERVICE,
                action=ComponentAction.CREATE,
                target_file_path="app/services/retry_service.py",
                target_symbol_name="RetryService",
                description="Create native retry service.",
            ),
            ComponentMapping(
                source_id="extend_hook",
                target_layer=TargetLayer.SERVICE,
                action=ComponentAction.EXTEND,
                target_file_path="app/services/existing.py",
                target_symbol_name="ExistingService",
                description="Extend existing service.",
            ),
        ],
        new_dependencies=[],
        schema_diff_summary="No DB schema changes required.",
    )
    ir = FrameworkAgnosticIR(
        feature_name=vslice.feature_name,
        summary="Retries a callable once on ValueError.",
        source_provenance_files=vslice.files_involved,
    )
    files = [
        ScaffoldedFile(
            file_path="app/services/retry_service.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.CREATE,
            description="Create native retry service.",
            content="class RetryService:\n    def run(self, fn):\n        return fn()\n",
            syntax_valid=True,
        ),
        ScaffoldedFile(
            file_path="app/services/existing.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.EXTEND,
            description="Extend existing service.",
            content="",
            search_replace_block="<<<<<<< SEARCH\npass\n=======\ndef retry_call(self, fn):\n    return fn()\n>>>>>>> REPLACE",
            instructions="Insert `retry_call` into `ExistingService`.",
            syntax_valid=True,
        ),
    ]
    return TranspositionResult(
        feature_name=vslice.feature_name,
        success=True,
        scaffolded_files=files,
        plan=plan,
        ir=ir,
        audit_passed=True,
    )


def _make_context_manager() -> ContextManager:
    return ContextManager(token_counter=_FakeTokenCounter())


# ─────────────────────────────────────────────────────────────────────────────
# 1. LLMClient.generate_with_tools Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_llm_client_generate_with_tools_executes_tool_and_answers() -> None:
    @tool
    def ping(value: str) -> str:
        """Echoes pong for the supplied value."""
        return f"pong:{value}"

    model = _ScriptedToolChatModel(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "ping", "args": {"value": "hi"}, "id": "call_1"}],
            ),
            AIMessage(content="Got pong:hi!"),
        ]
    )
    client = LLMClient(model=model)
    reply = client.generate_with_tools(
        messages=[{"role": "user", "content": "Call ping"}],
        tools=[ping],
        max_rounds=3,
    )

    assert reply == "Got pong:hi!"
    assert len(model.invocations) == 2
    assert any("pong:hi" in str(m.content) for m in model.invocations[1])


def test_llm_client_generate_with_tools_falls_back_without_bind_tools() -> None:
    @tool
    def dummy(x: str) -> str:
        """Dummy tool."""
        return x

    client = LLMClient(model=_NoToolsChatModel())
    reply = client.generate_with_tools(
        messages=[{"role": "user", "content": "hello"}],
        tools=[dummy],
    )
    assert reply == "plain fallback reply"


# ─────────────────────────────────────────────────────────────────────────────
# 2. ConversationService Full Offline E2E (with simulated CLI restart)
# ─────────────────────────────────────────────────────────────────────────────


def test_full_e2e_deconstruct_restart_transpose_export_and_tools(tmp_path: Path) -> None:
    source_repo = _make_source_repo(tmp_path)
    target_repo = tmp_path / "target_repo"
    target_repo.mkdir()
    sentinel = target_repo / "untouched.py"
    sentinel.write_text("# never modify\n", encoding="utf-8")

    artifacts_dir = tmp_path / "artifacts"
    export_dir = tmp_path / "repoweave_out"
    store = ArtifactStore(base_dir=artifacts_dir)

    # Session 1: /deconstruct saves blueprint.md + slice.json
    svc1 = ConversationService(
        conversation_repository=InMemoryConversationRepository(),
        inference_client=_StubToolInferenceClient(),
        context_manager=_make_context_manager(),
        compactor=object(),  # unused; avoids tiktoken download in offline sandbox
        artifact_store=store,
        transposition_runner=_fake_transposition_runner,
    )
    decon_resp = svc1.process_chat_request(
        ChatRequest(conversation_id="sess-1", message=f"/deconstruct {source_repo} with_retry")
    )
    assert decon_resp.extracted_slice is not None
    assert set(store.list_artifacts("sess-1").keys()) == {"blueprint", "slice"}

    # Session 2: Simulate CLI restart (fresh ConversationService + fresh in-memory cache!)
    tool_client = _StubToolInferenceClient()
    svc2 = ConversationService(
        conversation_repository=InMemoryConversationRepository(),
        inference_client=tool_client,
        context_manager=_make_context_manager(),
        compactor=object(),  # unused; avoids tiktoken download in offline sandbox
        artifact_store=store,
        transposition_runner=_fake_transposition_runner,
    )

    # /transpose reloads slice.json from disk and runs transposition + saves .md artifacts
    trans_resp = svc2.process_chat_request(
        ChatRequest(conversation_id="sess-1", message=f"/transpose {target_repo}")
    )
    assert "PASSED" in trans_resp.message
    assert "Proposed `SEARCH / REPLACE` Edits" in trans_resp.message
    assert set(store.list_artifacts("sess-1").keys()) == {
        "blueprint",
        "slice",
        "adaptation_plan",
        "transposition",
    }

    # Regular follow-up chat automatically binds read_artifact & search_codebase
    chat_resp = svc2.process_chat_request(
        ChatRequest(conversation_id="sess-1", message="How does with_retry handle errors?")
    )
    assert chat_resp.message == "tool-assisted reply"
    assert tool_client.tool_calls_seen == [["read_artifact", "search_codebase"]]

    # /export writes isolated bundle and leaves target_repo completely untouched
    export_resp = svc2.process_chat_request(
        ChatRequest(conversation_id="sess-1", message=f"/export {export_dir}")
    )
    assert "Exported 2 file(s)" in export_resp.message
    assert (export_dir / "APPLY_GUIDE.md").is_file()
    assert (export_dir / "app/services/retry_service.py").is_file()
    assert sentinel.read_text(encoding="utf-8") == "# never modify\n"


# ─────────────────────────────────────────────────────────────────────────────
# 3. CLI REPL Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_cli_repl_handles_help_artifacts_and_exit(tmp_path: Path) -> None:
    store = ArtifactStore(base_dir=tmp_path)
    store.save_artifact("demo-1", "blueprint", "# Demo Blueprint")

    svc = ConversationService(
        conversation_repository=InMemoryConversationRepository(),
        inference_client=_StubToolInferenceClient(),
        context_manager=_make_context_manager(),
        compactor=object(),  # unused; avoids tiktoken download in offline sandbox
        artifact_store=store,
    )

    commands = iter(["/help", "/artifacts", "/exit"])
    outputs: list[str] = []

    run_repl(
        service=svc,
        conversation_id="demo-1",
        input_fn=lambda _: next(commands),
        output_fn=outputs.append,
    )

    combined = "\n".join(outputs)
    assert "RepoWeave v1.0.0" in combined
    assert "/transpose" in combined
    assert "blueprint:" in combined
    assert "Goodbye." in combined
