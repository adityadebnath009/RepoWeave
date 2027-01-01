import logging
import shlex
import uuid
from collections.abc import Callable
from typing import Any

from pathlib import Path

from repoweave.config import settings
from repoweave.inference.base import InferenceClient
from repoweave.repositories import ConversationRepository
from repoweave.repositories.interfaces import ProjectRepository
from repoweave.schemas import ChatRequest, ChatResponse
from repoweave.schemas.slice import VerticalSlice
from repoweave.schemas.summary import CompactionResult
from repoweave.schemas.transposition import TranspositionResult
from repoweave.services.artifact_store import READABLE_MD_ARTIFACTS, ArtifactStore
from repoweave.services.chat_tools import build_chat_tools
from repoweave.services.compactor import Compactor
from repoweave.services.context_manager import ContextManager
from repoweave.services.deconstructor_service import FeatureDeconstructorService
from repoweave.services.github_source import fetch_github_repo, parse_github_url
from repoweave.services.memory_extractor import MemoryExtractor
from repoweave.services.memory_service import MemoryService
from repoweave.transposition.exporter import (
    export_bundle,
    format_adaptation_plan_md,
    format_transposition_md,
    render_terminal_preview,
)
from repoweave.transposition.pipeline import run_transposition

logger = logging.getLogger(__name__)


def _canonical_id(value: str) -> str:
    """Normalizes UUID or string IDs (e.g. 'default_user') to match repository UUID5 mapping."""
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, value))
class ConversationService:
    def __init__(
        self,
        conversation_repository: ConversationRepository,
        inference_client: InferenceClient,
        context_manager: ContextManager | None = None,
        compactor: Compactor | None = None,
        memory_service: MemoryService | None = None,
        memory_extractor: MemoryExtractor | None = None,
        project_repository: ProjectRepository | None = None,
        deconstructor_service: FeatureDeconstructorService | None = None,
        auto_compact_threshold: float | None = None,
        artifact_store: ArtifactStore | None = None,
        transposition_runner: Callable[[VerticalSlice, str], TranspositionResult] | None = None,
        enable_tools: bool = True,
        source_fetcher: Callable[[str], Path] | None = None,
    ):
        self.conversation_repository = conversation_repository
        self.inference_client = inference_client
        self.context_manager = context_manager or ContextManager()
        self.compactor = compactor or Compactor()
        self.memory_service = memory_service
        self.memory_extractor = memory_extractor
        self.project_repository  = project_repository
        self.deconstructor_service = deconstructor_service or FeatureDeconstructorService()
        self.auto_compact_threshold =(auto_compact_threshold 
                                      if auto_compact_threshold is not None else  settings.auto_compact_threshold)
        self.artifact_store = artifact_store or ArtifactStore()
        self.transposition_runner = transposition_runner or run_transposition
        self.enable_tools = enable_tools
        self.source_fetcher = source_fetcher or fetch_github_repo
        # In-memory session caches (backed by disk-offloaded ArtifactStore)
        self._active_slices: dict[str, tuple[VerticalSlice, str]] = {}
        self._active_transpositions: dict[str, TranspositionResult] = {}



    def process_chat_request(self, chat_request: ChatRequest) -> ChatResponse:
        user_id = chat_request.user_id or "default_user"
        project_id = chat_request.project_id

        # Validate project ownership if a project repository is configured
        if project_id and self.project_repository:
            project = self.project_repository.get_project(project_id)
            if project and _canonical_id(project.user_id) != _canonical_id(user_id):
                raise PermissionError(
                    f"Project '{project_id}' does not belong to User '{user_id}'."
                )

        conversation_id = self.conversation_repository.get_or_create_conversation(
            chat_request.conversation_id,
            user_id,
            project_id=project_id,
        )

        # ─── 0. INTERCEPT MANUAL /deconstruct, /transpose, /export SLASH COMMANDS ───
        trimmed_msg = chat_request.message.strip()
        lower_msg = trimmed_msg.lower()
        if lower_msg.startswith("/deconstruct"):
            return self._handle_deconstruct_command(
                conversation_id=conversation_id,
                user_id=user_id,
                command_text=trimmed_msg,
            )
        if lower_msg.startswith("/transpose"):
            return self._handle_transpose_command(
                conversation_id=conversation_id,
                command_text=trimmed_msg,
            )
        if lower_msg.startswith("/export"):
            return self._handle_export_command(
                conversation_id=conversation_id,
                command_text=trimmed_msg,
            )

        # ─── 0b. TRIGGER DECONSTRUCTION VIA REQUEST ATTRIBUTES ───
        if chat_request.repo_path:
            self._deconstruct_and_store(
                conversation_id=conversation_id,
                repo_path=chat_request.repo_path,
                feature_query=chat_request.feature_query or chat_request.message,
            )

        # ─── 1. INTERCEPT MANUAL /compact SLASH COMMAND ───
        if chat_request.message.strip().lower() == "/compact":
            return self._handle_compact_command(
                conversation_id=conversation_id,
                user_id=user_id,
                project_id=project_id
            )

        # ─── 2. APPEND THE NEW USER MESSAGE TO DB ───
        user_msg_record = self.conversation_repository.append_message(
            conversation_id=conversation_id,
            role="user",
            content=chat_request.message,
        )
        active_seq = user_msg_record["sequence_number"]
        history = self.conversation_repository.get_messages(conversation_id)

        # ─── 3. GET ACTIVE SUMMARY & WATERMARK ───
        latest_summary_record = self.conversation_repository.get_latest_summary(conversation_id)
        active_summary = (
            latest_summary_record["summary_content"]
            if latest_summary_record
            else None
        )
        last_covered_seq = (
            latest_summary_record["last_covered_sequence_number"]
            if latest_summary_record
            else 0
        )

        # ─── 4. WATERMARK FILTERING (ZERO DUPLICATION) ───
        uncovered_history = [
            m for m in history if m.get("sequence_number", 0) > last_covered_seq
        ]

        # ─── 5. RETRIEVE TIER 2 & TIER 3 MEMORIES ───
        user_profile_context = None
        if self.memory_service:
            user_profile_context = self.memory_service.get_user_profile_context(user_id=user_id)

        project_context = None
        if self.memory_service and project_id:
            project_context = self.memory_service.get_project_memory_context(project_id=project_id)

        # ─── 5b. RETRIEVE ACTIVE CODEBASE / VERTICAL SLICE CONTEXT ───
        active_slice_info = self._active_slices.get(conversation_id)
        if active_slice_info is None:
            reloaded = self._load_persisted_slice(conversation_id)
            if reloaded is not None:
                active_slice_info = reloaded
                self._active_slices[conversation_id] = reloaded
        codebase_context = active_slice_info[1] if active_slice_info else None
        extracted_slice = active_slice_info[0] if active_slice_info else None

        # ─── 6. BUILD INITIAL CONTEXT PACKAGE ───
        context_package = self.context_manager.build_context(
            conversation_id=conversation_id,
            user_id=user_id,
            history=uncovered_history,
            summary=active_summary,
            user_profile=user_profile_context,
            project_context=project_context,
            codebase_context=codebase_context, # This now injects the la real OS repo slice!
        )

        # ─── 7. AUTO-COMPACTION WATERMARK CHECK (80% CAPACITY) ───
        watermark_limit = context_package.max_input_budget * self.auto_compact_threshold
        is_above_watermark = context_package.estimated_input_tokens >= watermark_limit

        # We need at least 2 uncompacted PRIOR messages (excluding the active request)
        # to justify running compaction (Anti-Thrashing guard):
        prior_uncompacted = [
            m for m in history
            if m.get("sequence_number", 0) > last_covered_seq and m.get("sequence_number") != active_seq
        ]

        if (is_above_watermark or context_package.is_compacted) and len(prior_uncompacted) >= 2:
            logger.info(
                "Context reached watermark (%d/%d tokens). Running auto-compaction in background...",
                context_package.estimated_input_tokens,
                context_package.max_input_budget,
            )
            # Compact historical turns, keeping the active user message untouched
            compaction_result = self._execution_compaction(
                conversation_id=conversation_id,
                user_id=user_id,
                project_id=project_id,
                exclude_sequence_number=active_seq,
            )
            active_summary = compaction_result.summary_content

            # Refresh memories if updated
            if self.memory_service:
                user_profile_context = self.memory_service.get_user_profile_context(user_id=user_id)
                if project_id:
                    project_context = self.memory_service.get_project_memory_context(project_id=project_id)

            # Re-partition history: only messages after the new watermark
            # (Guarantees the active user request is preserved!)
            new_watermark = compaction_result.last_covered_sequence_number
            refreshed_uncovered = [
                m for m in history if m.get("sequence_number", 0) > new_watermark
            ]

            # Re-build the context package with the fresh summary and pruned history
            context_package = self.context_manager.build_context(
                conversation_id=conversation_id,
                user_id=user_id,
                history=refreshed_uncovered,
                summary=active_summary,
                user_profile=user_profile_context,
                project_context=project_context,
                codebase_context=codebase_context,
            )

        # ─── 8. GENERATE INFERENCE RESPONSE (WITH OPTIONAL READ-ONLY TOOLS) ───
        has_artifacts = any(
            name in READABLE_MD_ARTIFACTS
            for name in self.artifact_store.list_artifacts(conversation_id)
        )
        use_tools = (
            self.enable_tools
            and hasattr(self.inference_client, "generate_with_tools")
            and (extracted_slice is not None or has_artifacts)
        )
        if use_tools:
            tools = build_chat_tools(
                conversation_id=conversation_id,
                artifact_store=self.artifact_store,
                get_active_slice=lambda: self._get_active_slice(conversation_id),
            )
            assistant_reply = self.inference_client.generate_with_tools(
                messages=context_package.messages,
                tools=tools,
                max_rounds=3,
            )
        else:
            assistant_reply = self.inference_client.generate(messages=context_package.messages)
        self.conversation_repository.append_message(
            conversation_id=conversation_id,
            role="assistant",
            content=assistant_reply,
        )

        prompt_tokens = context_package.estimated_input_tokens
        completion_tokens = self.context_manager.token_counter.count_tokens(assistant_reply)

        return ChatResponse(
            conversation_id=conversation_id,
            message=assistant_reply,
            model=getattr(self.inference_client, "model_name", "qwen2.5:7b"),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            extracted_slice=extracted_slice,
        )

    def _handle_deconstruct_command(
        self,
        conversation_id: str,
        user_id: str,
        command_text: str,
    ) -> ChatResponse:
        """
        User-initiated /deconstruct slash command.
        Format: `/deconstruct <repo_path> [feature_query]`
        Example: `/deconstruct scratch/realworld_fastapi /login`
        """
        try:
            parts = shlex.split(command_text)
        except ValueError as exc:
            return ChatResponse(
                conversation_id=conversation_id,
                message=(
                    f"Invalid command syntax: {exc}\n"
                    "Usage: `/deconstruct <repo_path_or_github_url> [feature_query]`"
                ),
                model="deconstructor",
                prompt_tokens=0,
                completion_tokens=0,
            )

        if len(parts) < 2:
            help_msg = (
                "Usage: `/deconstruct <repo_path_or_github_url> [feature_query]`\n"
                "Example: `/deconstruct https://github.com/jd/tenacity retry`"
            )
            return ChatResponse(
                conversation_id=conversation_id,
                message=help_msg,
                model="deconstructor",
                prompt_tokens=0,
                completion_tokens=0,
            )

        repo_path = parts[1]
        feature_query = " ".join(parts[2:]) if len(parts) > 2 else "Core Feature"

        try:
            vslice, _ = self._deconstruct_and_store(
                conversation_id=conversation_id,
                repo_path=repo_path,
                feature_query=feature_query,
            )

            # Record slash command in database history
            self.conversation_repository.append_message(
                conversation_id=conversation_id,
                role="user",
                content=command_text,
            )

            ack_message = (
                f"✅ **Feature Deconstruction Successful!**\n\n"
                f"- **Feature:** `{vslice.feature_name}`\n"
                f"- **Extracted Symbols:** `{len(vslice.symbols)}`\n"
                f"- **Files Involved ({len(vslice.files_involved)}):** {', '.join(vslice.files_involved)}\n"
                f"- **Covered Lines:** `{vslice.total_lines_of_code}` LOC\n\n"
                f"The vertical slice and architectural blueprint are loaded into your session context. "
                f"You can now ask questions, explore the architecture, or request clean architecture transposition."
            )

            self.conversation_repository.append_message(
                conversation_id=conversation_id,
                role="assistant",
                content=ack_message,
            )

            return ChatResponse(
                conversation_id=conversation_id,
                message=ack_message,
                model="deconstructor",
                prompt_tokens=0,
                completion_tokens=0,
                extracted_slice=vslice,
            )
        except Exception as e:
            error_msg = f"❌ **Feature Deconstruction Failed:** {str(e)}"
            return ChatResponse(
                conversation_id=conversation_id,
                message=error_msg,
                model="deconstructor",
                prompt_tokens=0,
                completion_tokens=0,
            )

    def _deconstruct_and_store(
        self,
        conversation_id: str,
        repo_path: str,
        feature_query: str,
    ) -> tuple[VerticalSlice, str]:
        """
        Executes feature deconstruction and caches the resulting vertical slice
        and token-budget-safe formatted prompt context for the conversation.
        """
        resolved_repo_path = repo_path
        if parse_github_url(repo_path) is not None:
            resolved_repo_path = str(self.source_fetcher(repo_path))

        vslice, blueprint_md = self.deconstructor_service.deconstruct_feature(
            repo_path=resolved_repo_path,
            feature_name=feature_query,
            query=feature_query,
        )

        # Budget-safe context formatting
        # Allocate up to ~50% of the input budget for the codebase slice
        max_codebase_tokens = max(1000, settings.max_input_tokens // 2)
        full_context = (
            f"### [ACTIVE CODEBASE FEATURE SLICE: {vslice.feature_name}]\n"
            f"{vslice.to_context_summary()}\n\n"
            f"### [ARCHITECTURAL BLUEPRINT & EXTRACTED CODE]\n"
            f"{blueprint_md}"
        )

        tokens = self.context_manager.token_counter.count_tokens(full_context)
        if tokens <= max_codebase_tokens:
            formatted_context = full_context
        else:
            # Compact view for large slices: Summary + Mermaid Architecture + Entry point source
            mermaid = self.deconstructor_service.blueprint_generator.generate_mermaid(vslice)
            entry_points_code = "\n\n".join(
                f"### Entry Point: `{ep.symbol.qualified_name}`\n```python\n{ep.symbol.source_code}\n```"
                for ep in vslice.entry_points
            )
            formatted_context = (
                f"### [ACTIVE CODEBASE FEATURE SLICE: {vslice.feature_name}]\n"
                f"{vslice.to_context_summary()}\n\n"
                f"### [ARCHITECTURE & DEPENDENCY FLOW]\n"
                f"```mermaid\n{mermaid}\n```\n\n"
                f"{entry_points_code}\n\n"
                f"> [!NOTE] Complete slice details: {len(vslice.symbols)} symbols across {len(vslice.files_involved)} files "
                f"({vslice.total_lines_of_code} LOC). The architecture call graph above indexes all connected methods."
            )

        self._active_slices[conversation_id] = (vslice, formatted_context)
        try:
            bp_path = self.artifact_store.save_artifact(conversation_id, "blueprint", blueprint_md)
            self.artifact_store.save_artifact(
                conversation_id,
                "slice",
                vslice.model_dump_json(indent=2),
            )
            formatted_context = (
                f"{formatted_context}\n\n"
                f"> Disk artifact saved: `{bp_path}` "
                f"(use `read_artifact('blueprint', query=...)` or `search_codebase(query)` for details)."
            )
            self._active_slices[conversation_id] = (vslice, formatted_context)
        except OSError as exc:
            logger.warning("Failed to persist slice artifacts for '%s': %s", conversation_id, exc)
        return vslice, blueprint_md

    def _get_active_slice(self, conversation_id: str) -> VerticalSlice | None:
        info = self._active_slices.get(conversation_id)
        if info is not None:
            return info[0]
        reloaded = self._load_persisted_slice(conversation_id)
        if reloaded is not None:
            self._active_slices[conversation_id] = reloaded
            return reloaded[0]
        return None

    def _load_persisted_slice(self, conversation_id: str) -> tuple[VerticalSlice, str] | None:
        raw = self.artifact_store.read_artifact(conversation_id, "slice")
        if not raw:
            return None
        try:
            vslice = VerticalSlice.model_validate_json(raw)
        except Exception as exc:
            logger.warning("Failed to reload persisted slice for '%s': %s", conversation_id, exc)
            return None
        bp_path = self.artifact_store.get_artifact_path(conversation_id, "blueprint")
        compact_ctx = (
            f"### [ACTIVE CODEBASE FEATURE SLICE: {vslice.feature_name}]\n"
            f"{vslice.to_context_summary()}\n\n"
            f"> Reloaded from disk artifact: `{bp_path}` "
            f"(use `read_artifact('blueprint', query=...)` or `search_codebase(query)` for details)."
        )
        return vslice, compact_ctx

    def _handle_transpose_command(
        self,
        conversation_id: str,
        command_text: str,
    ) -> ChatResponse:
        """
        User-initiated /transpose slash command.
        Format: `/transpose <target_repo_path>`
        """
        try:
            parts = shlex.split(command_text)
        except ValueError as exc:
            return ChatResponse(
                conversation_id=conversation_id,
                message=f"Invalid command syntax: {exc}\nUsage: `/transpose <target_repo_path>`",
                model="transposer",
            )

        if len(parts) < 2:
            return ChatResponse(
                conversation_id=conversation_id,
                message="Usage: `/transpose <target_repo_path>`\nExample: `/transpose /path/to/my_backend`",
                model="transposer",
            )

        target_repo_path = parts[1]
        vslice = self._get_active_slice(conversation_id)
        if vslice is None:
            return ChatResponse(
                conversation_id=conversation_id,
                message="No active feature slice loaded yet. Run `/deconstruct <source_repo> <feature_query>` first.",
                model="transposer",
            )

        try:
            result = self.transposition_runner(vslice, target_repo_path)
            plan_md = format_adaptation_plan_md(result.plan)
            trans_md = format_transposition_md(result)

            artifact_paths = dict(self.artifact_store.list_artifacts(conversation_id))
            try:
                plan_path = self.artifact_store.save_artifact(conversation_id, "adaptation_plan", plan_md)
                trans_path = self.artifact_store.save_artifact(conversation_id, "transposition", trans_md)
                artifact_paths["adaptation_plan"] = str(plan_path)
                artifact_paths["transposition"] = str(trans_path)
            except OSError as exc:
                logger.warning("Failed to persist transposition artifacts for '%s': %s", conversation_id, exc)

            result = result.model_copy(update={"artifact_paths": artifact_paths})
            self._active_transpositions[conversation_id] = result

            preview_msg = render_terminal_preview(result)
            self.conversation_repository.append_message(
                conversation_id=conversation_id,
                role="user",
                content=command_text,
            )
            self.conversation_repository.append_message(
                conversation_id=conversation_id,
                role="assistant",
                content=preview_msg,
            )
            return ChatResponse(
                conversation_id=conversation_id,
                message=preview_msg,
                model="transposer",
                extracted_slice=vslice,
            )
        except Exception as exc:
            return ChatResponse(
                conversation_id=conversation_id,
                message=f"Transposition failed: {exc}",
                model="transposer",
            )

    def _handle_export_command(
        self,
        conversation_id: str,
        command_text: str,
    ) -> ChatResponse:
        """
        User-initiated /export slash command.
        Format: `/export <output_dir>`
        """
        try:
            parts = shlex.split(command_text)
        except ValueError as exc:
            return ChatResponse(
                conversation_id=conversation_id,
                message=f"Invalid command syntax: {exc}\nUsage: `/export <output_dir>`",
                model="exporter",
            )

        if len(parts) < 2:
            return ChatResponse(
                conversation_id=conversation_id,
                message="Usage: `/export <output_dir>`\nExample: `/export ./repoweave_out/retry_policy`",
                model="exporter",
            )

        result = self._active_transpositions.get(conversation_id)
        if result is None:
            return ChatResponse(
                conversation_id=conversation_id,
                message="No transposition result available yet. Run `/transpose <target_repo_path>` first.",
                model="exporter",
            )

        export_dir = parts[1]
        try:
            written = export_bundle(result, export_dir)
            lines = [
                f"Exported {len(written)} file(s) to `{export_dir}` (target repository untouched):",
                *[f"- `{p}`" for p in written],
            ]
            msg = "\n".join(lines)
            self.conversation_repository.append_message(
                conversation_id=conversation_id,
                role="user",
                content=command_text,
            )
            self.conversation_repository.append_message(
                conversation_id=conversation_id,
                role="assistant",
                content=msg,
            )
            return ChatResponse(
                conversation_id=conversation_id,
                message=msg,
                model="exporter",
            )
        except Exception as exc:
            return ChatResponse(
                conversation_id=conversation_id,
                message=f"Export failed: {exc}",
                model="exporter",
            )

    def _handle_compact_command(
        self,
        conversation_id: str,
        user_id: str,
        project_id: str | None = None,
    ) -> ChatResponse:
        """User-initiated /compact slash command."""
        result = self._execution_compaction(
            conversation_id=conversation_id,
            user_id=user_id,
            project_id=project_id,
            exclude_sequence_number=None,  # Compact everything
        )

        if result.version == 0:
            ack_message = "No conversation history available to compact."
        else:
            ack_message = (
                f"Conversation compacted successfully (version {result.version}).\n"
                f"Memories updated: {result.user_facts_saved} user facts, {result.project_facts_saved} project facts.\n\n"
                f"{result.summary_content}"
            )

        # Persist the assistant's compaction confirmation so subsequent turns maintain working memory context
        self.conversation_repository.append_message(
            conversation_id=conversation_id,
            role="assistant",
            content=ack_message,
        )

        return ChatResponse(
            conversation_id=conversation_id,
            message=ack_message,
            model="compactor",
            prompt_tokens=0,
            completion_tokens=0,
        )

    def _execution_compaction(
        self,
        conversation_id: str,
        user_id: str,
        project_id: str | None = None,
        exclude_sequence_number: int | None = None,
    ) -> CompactionResult:
        """
        Executes incremental history compaction and extracts durable memories.

        Guarantees:
        1. Delta-only: Only summarizes messages > last_covered_sequence_number.
        2. Active turn preservation: Excludes exclude_sequence_number explicitly
           so the active unanswered request remains in working memory.
        3. Contiguous progression: Advances watermark strictly without skipping gaps.
        4. Idempotent: If no new delta messages exist, returns existing summary safely.
        """
        history = self.conversation_repository.get_messages(conversation_id=conversation_id)
        if not history:
            return CompactionResult(
                summary_content="",
                version=0,
                last_covered_sequence_number=0,
            )

        # ─── 1. FETCH LATEST WATERMARK ───
        latest_summary_record = self.conversation_repository.get_latest_summary(
            conversation_id=conversation_id
        )
        existing_summary = (
            latest_summary_record["summary_content"]
            if latest_summary_record
            else None
        )
        last_covered_seq = (
            latest_summary_record["last_covered_sequence_number"]
            if latest_summary_record
            else 0
        )
        current_version = (
            latest_summary_record["version"]
            if latest_summary_record
            else 0
        )

        # ─── 2. SEPARATE COMPACTION CANDIDATES FROM ACTIVE REQUEST ───
        eligible_history = [
            m for m in history
            if exclude_sequence_number is None or m.get("sequence_number") != exclude_sequence_number
        ]

        # ─── 3. EXTRACT ONLY UNCOVERED DELTA MESSAGES ───
        delta_messages = [
            m for m in eligible_history if m.get("sequence_number", 0) > last_covered_seq
        ]

        if not delta_messages:
            return CompactionResult(
                summary_content=existing_summary or "",
                version=current_version,
                last_covered_sequence_number=last_covered_seq,
                user_facts_saved=0,
                project_facts_saved=0,
            )

        # ─── 4. STRICT CONTIGUOUS WATERMARK PROGRESSION (P0 — 3 fix) ───
        sorted_delta = sorted(delta_messages, key=lambda m: m.get("sequence_number", 0))

        contiguous_watermark = last_covered_seq
        contiguous_delta: list[dict[str, Any]] = []

        for msg in sorted_delta:
            seq = msg.get("sequence_number", 0)
            if seq == contiguous_watermark + 1:
                contiguous_watermark = seq
                contiguous_delta.append(msg)
            else:
                # Gap detected! Stop advancing so missing messages are not skipped!
                break

        if not contiguous_delta:
            return CompactionResult(
                summary_content=existing_summary or "",
                version=current_version,
                last_covered_sequence_number=last_covered_seq,
                user_facts_saved=0,
                project_facts_saved=0,
            )

        # ─── 5. INCREMENTAL COMPACTION VIA LLM ───
        summary_dto = self.compactor.compact_history(
            history=contiguous_delta,
            existing_summary=existing_summary,
        )
        summary_text = summary_dto.to_context_string()

        saved_summary = self.conversation_repository.save_summary(
            conversation_id=conversation_id,
            summary_content=summary_text,
            last_covered_sequence_number=contiguous_watermark,
        )

        # ─── 6. INCREMENTAL MEMORY EXTRACTION ───
        user_facts_saved = 0
        project_facts_saved = 0
        if self.memory_extractor and self.memory_service:
            existing_user_profile = self.memory_service.get_user_profile_context(user_id=user_id)
            existing_project_context = (
                self.memory_service.get_project_memory_context(project_id=project_id)
                if project_id
                else None
            )

            extracted_package = self.memory_extractor.extract_memories(
                history=contiguous_delta,  # <--- ONLY CONTIGUOUS DELTA MESSAGES!
                existing_user_profile=existing_user_profile,
                existing_project_context=existing_project_context,
            )
            user_facts_saved, project_facts_saved = self.memory_service.persist_extracted_memories(
                user_id=user_id,
                project_id=project_id,
                package=extracted_package,
            )

        return CompactionResult(
            summary_content=saved_summary["summary_content"],
            version=saved_summary["version"],
            last_covered_sequence_number=contiguous_watermark,
            user_facts_saved=user_facts_saved,
            project_facts_saved=project_facts_saved,
        )