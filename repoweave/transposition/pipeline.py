"""
pipeline.py - Compiled LangGraph Transposition Pipeline.

Orchestrates the hybrid workflow:
- Deterministic phases: profile_target -> extract_ir -> plan_adaptation
- Agent Loop #1 (static self-repair): scaffold <-> verify (up to max_retries)
"""

from __future__ import annotations

import logging
import time
from typing import Any

from langgraph.graph import END, START, StateGraph

from repoweave.logging import get_logger, log_event
from repoweave.schemas.slice import VerticalSlice
from repoweave.schemas.transposition import TranspositionResult, TranspositionState
from repoweave.transposition import (
    ProfileValidator,
    TargetArchitect,
    TargetRepositoryIndexer,
    extract_ir_node,
    plan_adaptation_node,
    scaffold_node,
    verify_scaffold_node,
)

logger = get_logger("repoweave.transposition.pipeline")

MAX_REPAIR_RETRIES = 3


def profile_target_node(state: TranspositionState) -> dict[str, Any]:
    target_repo_path = state.get("target_repo_path")
    if not target_repo_path or not target_repo_path.strip():
        log_event(logger, "target_profile_error", level=logging.ERROR, error="Missing target_repo_path")
        raise ValueError("Target Repo Path is not available")

    log_event(logger, "target_profile_start", target_repo_path=target_repo_path)

    indexer = TargetRepositoryIndexer()
    architect = TargetArchitect()
    validator = ProfileValidator()

    index, manifest = indexer.index_repository(target_repo_path)

    raw_profile = architect.analyze_manifest(manifest=manifest)
    sanitized_profile, report = validator.validate_profile(raw_profile, index=index)

    conventions = indexer.discover_convention_map(index, manifest)
    sanitized_profile = sanitized_profile.model_copy(update={"conventions": conventions})

    log_level = logging.WARNING if report.rejected_components_count > 0 else logging.INFO
    log_event(
        logger,
        "target_profile_done",
        level=log_level,
        target_repo_path=target_repo_path,
        files_indexed=manifest.files_indexed_count,
        verified_components=report.verified_components_count,
        rejected_components=report.rejected_components_count,
        coverage_score=report.coverage_score,
    )

    return {
        "target_manifest": manifest,
        "target_profile": sanitized_profile,
        "conventions": conventions,
    }


def _route_after_verify(state: TranspositionState, max_retries: int = MAX_REPAIR_RETRIES) -> str:
    retry_count = state.get("retry_count", 0)
    if state.get("audit_passed"):
        log_event(logger, "verify_passed", retry_count=retry_count)
        return "done"
    if retry_count < max_retries:
        log_event(
            logger,
            "verify_retry",
            level=logging.WARNING,
            retry_count=retry_count,
            max_retries=max_retries,
        )
        return "repair"

    log_event(
        logger,
        "verify_retries_exhausted",
        level=logging.WARNING,
        retry_count=retry_count,
        max_retries=max_retries,
    )
    return "done"


def build_transposition_graph(max_retries: int = MAX_REPAIR_RETRIES):
    graph = StateGraph(TranspositionState)

    graph.add_node("profile_target", profile_target_node)
    graph.add_node("extract_ir", extract_ir_node)
    graph.add_node("plan_adaptation", plan_adaptation_node)
    graph.add_node("scaffold", scaffold_node)
    graph.add_node("verify", verify_scaffold_node)

    graph.add_edge(START, "profile_target")
    graph.add_edge("profile_target", "extract_ir")
    graph.add_edge("extract_ir", "plan_adaptation")
    graph.add_edge("plan_adaptation", "scaffold")
    graph.add_edge("scaffold", "verify")
    graph.add_conditional_edges(
        "verify",
        lambda state: _route_after_verify(state, max_retries),
        {
            "repair": "scaffold",
            "done": END,
        },
    )
    return graph.compile()


def run_transposition(
    vertical_slice: VerticalSlice,
    target_repo_path: str,
    max_retries: int = MAX_REPAIR_RETRIES,
) -> TranspositionResult:
    """
    Runs the full end-to-end LangGraph transposition pipeline and returns
    a TranspositionResult without modifying the target repository.
    """
    t0 = time.perf_counter()
    log_event(
        logger,
        "transposition_start",
        feature_name=vertical_slice.feature_name,
        target_repo_path=target_repo_path,
        max_retries=max_retries,
    )

    initial_state: TranspositionState = {
        "source_slice": vertical_slice,
        "target_repo_path": target_repo_path,
        "target_profile": None,
        "target_manifest": None,
        "ir": None,
        "conventions": None,
        "plan": None,
        "scaffolded_files": [],
        "audit_passed": False,
        "audit_feedback": None,
        "retry_count": 0,
    }

    compiled = build_transposition_graph(max_retries=max_retries)
    final_state = compiled.invoke(initial_state)

    plan = final_state.get("plan")
    ir = final_state.get("ir")
    if plan is None or ir is None:
        log_event(
            logger,
            "transposition_missing_state",
            level=logging.ERROR,
            feature_name=vertical_slice.feature_name,
            has_plan=plan is not None,
            has_ir=ir is not None,
        )
        raise RuntimeError(
            f"Transposition pipeline finished without required outputs (has_plan={plan is not None}, has_ir={ir is not None})."
        )

    audit_passed = bool(final_state.get("audit_passed", False))
    scaffolded_files = final_state.get("scaffolded_files", [])
    latency_ms = round((time.perf_counter() - t0) * 1000, 1)

    log_event(
        logger,
        "transposition_done",
        level=logging.INFO if audit_passed else logging.WARNING,
        feature_name=vertical_slice.feature_name,
        audit_passed=audit_passed,
        retry_count=final_state.get("retry_count", 0),
        scaffolded_file_count=len(scaffolded_files),
        latency_ms=latency_ms,
    )

    return TranspositionResult(
        feature_name=vertical_slice.feature_name,
        success=audit_passed,
        scaffolded_files=scaffolded_files,
        plan=plan,
        ir=ir,
        audit_passed=audit_passed,
        audit_feedback=final_state.get("audit_feedback"),
    )