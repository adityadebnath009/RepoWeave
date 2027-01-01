"""
Offline tests for Step 4:
- app/services/artifact_store.py (ArtifactStore disk persistence & safety)
- app/services/chat_tools.py     (read_artifact & search_codebase read-only tools)
- app/transposition/exporter.py  (Markdown formatters, preview, safe /export bundle)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from repoweave.schemas.slice import CodeSymbol, SymbolKind, VerticalSlice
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
from repoweave.services.chat_tools import MAX_TOOL_CHARS, build_chat_tools
from repoweave.transposition.exporter import (
    export_bundle,
    format_adaptation_plan_md,
    format_transposition_md,
    render_terminal_preview,
)


def _sample_result(target_root: Path) -> TranspositionResult:
    plan = AdaptationPlan(
        feature_name="Retry Policy",
        target_root=str(target_root),
        mappings=[
            ComponentMapping(
                source_id="u",
                target_layer=TargetLayer.ENTITY,
                action=ComponentAction.REUSE,
                target_file_path="app/entities/user.py",
                target_symbol_name="User",
                description="Reuse existing User entity.",
            ),
            ComponentMapping(
                source_id="r",
                target_layer=TargetLayer.SERVICE,
                action=ComponentAction.CREATE,
                target_file_path="app/services/retry_service.py",
                target_symbol_name="RetryService",
                description="Create retry service.",
            ),
            ComponentMapping(
                source_id="s",
                target_layer=TargetLayer.SERVICE,
                action=ComponentAction.EXTEND,
                target_file_path="app/services/user_service.py",
                target_symbol_name="UserService",
                description="Add retry hook.",
            ),
        ],
        new_dependencies=["tenacity>=9.0"],
        schema_diff_summary="No DB migration needed.",
    )
    ir = FrameworkAgnosticIR(
        feature_name="Retry Policy",
        summary="Retries transient failures.",
        source_provenance_files=["retry.py"],
    )
    files = [
        ScaffoldedFile(
            file_path="app/entities/user.py",
            layer=TargetLayer.ENTITY,
            action=ComponentAction.REUSE,
            description="Reuse existing User entity.",
            content="",
            instructions="Reuse User as-is.",
        ),
        ScaffoldedFile(
            file_path="app/services/retry_service.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.CREATE,
            description="Create retry service.",
            content="class RetryService:\n    def run(self) -> bool:\n        return True\n",
            syntax_valid=True,
        ),
        ScaffoldedFile(
            file_path="app/services/user_service.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.EXTEND,
            description="Add retry hook.",
            content="",
            search_replace_block="<<<<<<< SEARCH\npass\n=======\ndef with_retry(self):\n    return True\n>>>>>>> REPLACE",
            instructions="Insert `with_retry` inside `UserService`.",
            syntax_valid=True,
        ),
    ]
    return TranspositionResult(
        feature_name="Retry Policy",
        success=True,
        scaffolded_files=files,
        plan=plan,
        ir=ir,
        audit_passed=True,
        artifact_paths={"blueprint": "/tmp/conv/blueprint.md"},
    )


def _sample_slice() -> VerticalSlice:
    sym = CodeSymbol(
        symbol_id="retry.py:with_retry",
        name="with_retry",
        qualified_name="with_retry",
        kind=SymbolKind.FUNCTION,
        file_path="retry.py",
        line_start=1,
        line_end=5,
        docstring="Retries transient failures.\nUses exponential backoff.",
        source_code="def with_retry(fn):\n    return fn()\n",
    )
    return VerticalSlice(
        feature_name="Retry Policy",
        symbols=[sym],
        files_involved=["retry.py"],
        total_lines_of_code=2,
    )


# ─────────────────────────────────────────────────────────────────────────────
# ArtifactStore Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_artifact_store_save_read_list(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    bp_path = store.save_artifact("conv-1", "blueprint", "# Blueprint")
    store.save_artifact("conv-1", "slice", '{"feature_name": "Retry"}')

    assert bp_path.is_file()
    assert store.read_artifact("conv-1", "blueprint") == "# Blueprint"
    assert store.read_artifact("conv-1", "adaptation_plan") is None
    assert set(store.list_artifacts("conv-1").keys()) == {"blueprint", "slice"}


@pytest.mark.parametrize("bad_conv_id", ["", "   ", "../evil", "a/b", "a\\b", "..", "bad id!"])
def test_artifact_store_rejects_unsafe_conversation_ids(tmp_path: Path, bad_conv_id: str) -> None:
    store = ArtifactStore(tmp_path)
    with pytest.raises(ValueError):
        store.save_artifact(bad_conv_id, "blueprint", "x")


def test_artifact_store_rejects_unknown_artifact(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    with pytest.raises(ValueError, match="Unknown artifact"):
        store.save_artifact("conv-1", "secrets", "nope")


# ─────────────────────────────────────────────────────────────────────────────
# Chat Tools (Agent Loop #2) Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_read_artifact_tool_filters_rejects_slice_and_truncates(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    store.save_artifact(
        "c1",
        "blueprint",
        "Header\nintro 1\nintro 2\nline A\nwith_retry hook\nline B\noutro 1\nFooter",
    )
    store.save_artifact("c1", "adaptation_plan", "X" * (MAX_TOOL_CHARS + 500))

    read_tool, _ = build_chat_tools("c1", store, lambda: _sample_slice())

    filtered = read_tool.invoke({"name": "blueprint", "query": "with_retry"})
    assert "with_retry hook" in filtered
    assert "Header" not in filtered

    blocked = read_tool.invoke({"name": "slice"})
    assert "Invalid artifact" in blocked

    missing = read_tool.invoke({"name": "transposition"})
    assert "not been generated" in missing

    clipped = read_tool.invoke({"name": "adaptation_plan"})
    assert "truncated" in clipped


def test_search_codebase_tool_handles_hits_misses_and_no_slice(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    _, search_tool = build_chat_tools("c1", store, lambda: _sample_slice())

    hit = search_tool.invoke({"query": "transient"})
    assert "retry.py:with_retry" in hit
    assert "Retries transient failures." in hit

    miss = search_tool.invoke({"query": "missing_symbol"})
    assert "No symbols matched" in miss

    _, empty_search = build_chat_tools("c1", store, lambda: None)
    assert "No active feature slice" in empty_search.invoke({"query": "anything"})


# ─────────────────────────────────────────────────────────────────────────────
# Exporter Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_formatters_and_terminal_preview(tmp_path: Path) -> None:
    result = _sample_result(tmp_path / "target_repo")

    plan_md = format_adaptation_plan_md(result.plan)
    assert "# Adaptation Plan: Retry Policy" in plan_md
    assert "tenacity>=9.0" in plan_md
    assert "`REUSE`" in plan_md and "`CREATE`" in plan_md and "`EXTEND`" in plan_md

    trans_md = format_transposition_md(result)
    assert "`PASSED`" in trans_md
    assert "pip install tenacity>=9.0" in trans_md
    assert "<<<<<<< SEARCH" in trans_md
    assert "class RetryService:" in trans_md

    preview = render_terminal_preview(result)
    assert "3/3 items clean" in preview
    assert "Proposed `SEARCH / REPLACE` Edits" in preview
    assert "`blueprint`" in preview
    assert "/export <dir>" in preview


def test_export_bundle_writes_isolated_files_and_leaves_target_untouched(tmp_path: Path) -> None:
    target_repo = tmp_path / "target_repo"
    target_repo.mkdir()
    sentinel = target_repo / "existing.py"
    sentinel.write_text("# untouched\n", encoding="utf-8")

    export_dir = tmp_path / "repoweave_out"
    result = _sample_result(target_repo)

    written = export_bundle(result, export_dir)
    written_rel = {p.relative_to(export_dir).as_posix() for p in written}

    assert written_rel == {"APPLY_GUIDE.md", "app/services/retry_service.py"}
    assert (export_dir / "APPLY_GUIDE.md").is_file()
    assert not (export_dir / "app/entities/user.py").exists()  # REUSE not written
    assert not (export_dir / "app/services/user_service.py").exists()  # EXTEND not written
    assert sentinel.read_text(encoding="utf-8") == "# untouched\n"


def test_export_bundle_blocks_writing_inside_target_repo_or_traversal(tmp_path: Path) -> None:
    target_repo = tmp_path / "target_repo"
    target_repo.mkdir()
    result = _sample_result(target_repo)

    with pytest.raises(ValueError, match="Refusing to export inside target repository"):
        export_bundle(result, target_repo / "out")

    evil_result = result.model_copy(
        update={
            "scaffolded_files": [
                ScaffoldedFile(
                    file_path="../escape.py",
                    layer=TargetLayer.SERVICE,
                    action=ComponentAction.CREATE,
                    description="Traversal attempt",
                    content="x = 1\n",
                )
            ]
        }
    )
    with pytest.raises(ValueError, match="Unsafe export file path"):
        export_bundle(evil_result, tmp_path / "safe_out")
