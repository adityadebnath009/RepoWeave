from collections.abc import Callable

from langchain_core.tools import BaseTool, tool

from repoweave.logging import get_logger, log_event
from repoweave.schemas.slice import VerticalSlice
from repoweave.services.artifact_store import READABLE_MD_ARTIFACTS, ArtifactStore

logger = get_logger("repoweave.services.chat_tools")

MAX_TOOL_CHARS = 3000
MAX_SEARCH_HITS = 8


def _truncate(text: str, max_chars: int = MAX_TOOL_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n... [truncated to {max_chars} chars]"


def _filter_by_query(content: str, query: str, context_lines: int = 2) -> str:
    needle = query.strip().lower()
    if not needle:
        return content

    lines = content.splitlines()
    keep: set[int] = set()
    for idx, line in enumerate(lines):
        if needle in line.lower():
            start = max(0, idx - context_lines)
            end = min(len(lines), idx + context_lines + 1)
            keep.update(range(start, end))

    if not keep:
        return f"No matches for '{query}'."

    snippets: list[str] = []
    prev_idx: int | None = None
    for idx in sorted(keep):
        if prev_idx is not None and idx > prev_idx + 1:
            snippets.append("...")
        snippets.append(lines[idx])
        prev_idx = idx
    return "\n".join(snippets)


def build_chat_tools(
    conversation_id: str,
    artifact_store: ArtifactStore,
    get_active_slice: Callable[[], VerticalSlice | None],
) -> list[BaseTool]:
    """Creates read-only, conversation-scoped tools for on-demand context lookup."""

    @tool
    def read_artifact(name: str, query: str | None = None) -> str:
        """Read a saved markdown artifact ('blueprint', 'adaptation_plan', or 'transposition'). Optionally filter by a search query."""
        if name not in READABLE_MD_ARTIFACTS:
            valid = ", ".join(READABLE_MD_ARTIFACTS)
            return f"Invalid artifact '{name}'. Valid options: {valid}."

        content = artifact_store.read_artifact(conversation_id=conversation_id, name=name)
        if content is None:
            return f"Artifact '{name}' has not been generated yet for this conversation."

        filtered = _filter_by_query(content, query) if query else content
        result = _truncate(filtered)
        log_event(
            logger,
            "tool_read_artifact",
            conversation_id=conversation_id,
            artifact=name,
            query=query,
            chars=len(result),
        )
        return result

    @tool
    def search_codebase(query: str) -> str:
        """Search symbols in the active extracted feature slice by name, file path, docstring, or source code."""
        vslice = get_active_slice()
        if vslice is None:
            return "No active feature slice loaded yet. Run /deconstruct first."

        needle = query.strip().lower()
        if not needle:
            return "Please provide a non-empty search query."

        matches = []
        for sym in vslice.symbols:
            haystack = "\n".join(
                [
                    sym.qualified_name,
                    sym.file_path,
                    sym.docstring or "",
                    sym.source_code,
                ]
            ).lower()
            if needle in haystack:
                matches.append(sym)

        if not matches:
            log_event(
                logger,
                "tool_search_codebase",
                conversation_id=conversation_id,
                query=query,
                hits=0,
            )
            return f"No symbols matched '{query}' in active slice '{vslice.feature_name}'."

        lines = [
            (f"Found {len(matches)} match(es) in '{vslice.feature_name}' "
            f"(showing up to {MAX_SEARCH_HITS}):")
        ]
        for sym in matches[:MAX_SEARCH_HITS]:
            first_doc = (sym.docstring or "").strip().splitlines()[0] if sym.docstring else "-"
            lines.append(
                f"- `{sym.symbol_id}` ({sym.kind.value}, L{sym.line_start}-L{sym.line_end}): {first_doc}"
            )

        result = _truncate("\n".join(lines))
        log_event(
            logger,
            "tool_search_codebase",
            conversation_id=conversation_id,
            query=query,
            hits=len(matches),
        )
        return result

    return [read_artifact, search_codebase]