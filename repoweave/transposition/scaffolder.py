"""
scaffolder.py - Synthesis-Only Feature Scaffolder (Slim Phase 7C).

Turns an AdaptationPlan + FrameworkAgnosticIR + TargetConventionMap into
in-memory ScaffoldedFile objects (never writes directly to the target repo):
- REUSE  -> reference note only (0 LLM calls)
- EXTEND -> proposed copy-ready SEARCH/REPLACE block + integration steps
- CREATE / ADAPT -> full native Python module
- Repair mode -> regenerates ONLY files that failed verifier.py checks
"""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from repoweave.inference.llm_client import LLMClient
from repoweave.schemas.transposition import (
    AdaptationPlan,
    ComponentAction,
    ComponentMapping,
    FrameworkAgnosticIR,
    ScaffoldedFile,
    TargetConventionMap,
    TargetEvidenceManifest,
    TargetLayer,
    TargetRepositoryProfile,
    TranspositionState,
)

_CODE_FENCE_RE = re.compile(r"^\s*```(?:python|py)?\s*\n(.*?)\n\s*```\s*$", re.DOTALL | re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class _GeneratedModuleOutput(BaseModel):
    """Structured LLM output for CREATE and ADAPT full-module generation."""
    content: str = Field(description="Complete, valid, importable Python source code (no markdown fences).")
    instructions: str | None = Field(
        default=None,
        description="Brief optional notes on where/how to wire this module into the project.",
    )


class _GeneratedExtendOutput(BaseModel):
    """Structured LLM output for EXTEND proposed SEARCH/REPLACE edits."""
    search_replace_block: str = Field(
        description=(
            "Copy-ready edit block using exact markers:\n"
            "<<<<<<< SEARCH\n<existing anchor snippet>\n=======\n<updated snippet>\n>>>>>>> REPLACE"
        )
    )
    instructions: str = Field(description="Concise step-by-step instructions to apply this edit manually.")


def _strip_code_fences(text: str) -> str:
    """Strips accidental outer ```python fences returned by small local models."""
    match = _CODE_FENCE_RE.match(text)
    return match.group(1) if match else text.strip()


def _feature_slug(feature_name: str) -> str:
    slug = _SLUG_RE.sub("_", feature_name.lower()).strip("_")
    return slug or "feature"


def _allowed_deps_list(
    target_manifest: TargetEvidenceManifest | None,
    plan: AdaptationPlan,
) -> list[str]:
    deps = set(plan.new_dependencies)
    if target_manifest:
        deps.update(target_manifest.declared_dependencies)
    return sorted(deps)


def _format_conventions(conventions: TargetConventionMap) -> str:
    return json.dumps(
        {
            "architecture_style": conventions.architecture_style,
            "orm_style": conventions.orm_style,
            "schema_style": conventions.schema_style,
            "pk_strategy": conventions.pk_strategy,
            "base_entity_import": conventions.base_entity_import,
            "repo_naming_pattern": conventions.repo_naming_pattern,
            "service_naming_pattern": conventions.service_naming_pattern,
            "existing_entities": conventions.existing_entities,
            "existing_services": conventions.existing_services,
        },
        indent=2,
    )


def _format_repair_notes(item: ScaffoldedFile) -> str:
    problems: list[str] = []
    if not item.syntax_valid and item.syntax_error:
        problems.append(f"Syntax error: {item.syntax_error}")
    if item.unverified_imports:
        problems.append(
            f"Unverified external imports (not in allowed deps): {', '.join(item.unverified_imports)}"
        )
    return "\n".join(problems) or "Fix the issues reported by static verification."


class FeatureScaffolder:
    """
    Synthesizes native target Python files and proposed SEARCH/REPLACE blocks
    from an AdaptationPlan using the unified multi-provider LLMClient.
    """

    def __init__(self, llm_client: LLMClient | None = None) -> None:
        self.llm_client = llm_client or LLMClient(temperature=0.0)

    def scaffold(
        self,
        plan: AdaptationPlan,
        ir: FrameworkAgnosticIR,
        target_profile: TargetRepositoryProfile,
        target_manifest: TargetEvidenceManifest | None = None,
        previous_files: list[ScaffoldedFile] | None = None,
        audit_feedback: str | None = None,
        include_smoke_test: bool = True,
    ) -> list[ScaffoldedFile]:
        """
        Generates ScaffoldedFile items for every mapping in `plan`.
        When `previous_files` and `audit_feedback` are supplied (repair loop),
        only files that failed verification are regenerated.
        """
        conventions = target_profile.conventions
        allowed_deps = _allowed_deps_list(target_manifest, plan)
        prev_by_path = {f.file_path: f for f in (previous_files or [])}
        results: list[ScaffoldedFile] = []

        for mapping in plan.mappings:
            prev = prev_by_path.get(mapping.target_file_path)

            # Repair mode: keep already-passing files untouched
            if audit_feedback and prev and prev.syntax_valid and not prev.unverified_imports:
                results.append(prev)
                continue

            if mapping.action == ComponentAction.REUSE:
                results.append(
                    ScaffoldedFile(
                        file_path=mapping.target_file_path,
                        content="",
                        layer=mapping.target_layer,
                        description=mapping.description,
                        action=ComponentAction.REUSE,
                        instructions=(
                            f"Reuse existing `{mapping.target_symbol_name}` in "
                            f"`{mapping.target_file_path}` as-is. No changes needed."
                        ),
                    )
                )
            elif mapping.action == ComponentAction.EXTEND:
                results.append(
                    self._generate_extend(
                        mapping=mapping,
                        ir=ir,
                        conventions=conventions,
                        allowed_deps=allowed_deps,
                        failed_prev=prev if audit_feedback else None,
                    )
                )
            else:
                # CREATE or ADAPT
                results.append(
                    self._generate_module(
                        mapping=mapping,
                        ir=ir,
                        conventions=conventions,
                        allowed_deps=allowed_deps,
                        failed_prev=prev if audit_feedback else None,
                    )
                )

        if include_smoke_test:
            smoke_path = conventions.get_file_path(
                TargetLayer.TEST,
                f"test_{_feature_slug(plan.feature_name)}_smoke",
            )
            prev_smoke = prev_by_path.get(smoke_path)
            if audit_feedback and prev_smoke and prev_smoke.syntax_valid and not prev_smoke.unverified_imports:
                results.append(prev_smoke)
            else:
                results.append(
                    self._generate_smoke_test(
                        smoke_path=smoke_path,
                        plan=plan,
                        ir=ir,
                        conventions=conventions,
                        allowed_deps=allowed_deps,
                        generated_files=results,
                        failed_prev=prev_smoke if audit_feedback else None,
                    )
                )

        return results

    def _generate_module(
        self,
        mapping: ComponentMapping,
        ir: FrameworkAgnosticIR,
        conventions: TargetConventionMap,
        allowed_deps: list[str],
        failed_prev: ScaffoldedFile | None = None,
    ) -> ScaffoldedFile:
        system_msg = SystemMessage(
            content=(
                "You are a senior Python backend engineer. "
                "Generate clean, idiomatic, syntactically valid Python code that matches "
                "the target codebase conventions exactly. "
                "Use ONLY Python standard library modules, internal target modules, or "
                "packages listed in Allowed Dependencies. Do NOT wrap code in markdown fences."
            )
        )
        repair_section = ""
        if failed_prev:
            repair_section = (
                f"\n\n### PREVIOUS ATTEMPT FAILED VERIFICATION\n"
                f"{_format_repair_notes(failed_prev)}\n\n"
                f"Previous code:\n{failed_prev.content}\n\n"
                f"Fix all errors above and return the corrected full module."
            )

        user_msg = HumanMessage(
            content=(
                f"### TASK ({mapping.action.value.upper()})\n"
                f"- Target file: `{mapping.target_file_path}`\n"
                f"- Layer: `{mapping.target_layer.value}`\n"
                f"- Target symbol: `{mapping.target_symbol_name}`\n"
                f"- Description: {mapping.description}\n\n"
                f"### FEATURE IR\n{ir.model_dump_json(indent=2)}\n\n"
                f"### TARGET CONVENTIONS\n{_format_conventions(conventions)}\n\n"
                f"### ALLOWED EXTERNAL DEPENDENCIES\n{allowed_deps}"
                f"{repair_section}"
            )
        )

        output = self.llm_client.invoke_structured(
            messages=[system_msg, user_msg],
            schema=_GeneratedModuleOutput,
        )
        return ScaffoldedFile(
            file_path=mapping.target_file_path,
            content=_strip_code_fences(output.content),
            layer=mapping.target_layer,
            description=mapping.description,
            action=mapping.action,
            instructions=output.instructions,
        )

    def _generate_extend(
        self,
        mapping: ComponentMapping,
        ir: FrameworkAgnosticIR,
        conventions: TargetConventionMap,
        allowed_deps: list[str],
        failed_prev: ScaffoldedFile | None = None,
    ) -> ScaffoldedFile:
        system_msg = SystemMessage(
            content=(
                "You are a senior Python backend engineer. "
                "Produce a copy-ready proposed SEARCH/REPLACE edit block (for human review, "
                "never auto-applied) plus concise step-by-step instructions. "
                "Keep the REPLACE snippet syntactically valid Python and use ONLY stdlib, "
                "internal target modules, or Allowed Dependencies."
            )
        )
        repair_section = ""
        if failed_prev:
            repair_section = (
                f"\n\n### PREVIOUS EDIT FAILED VERIFICATION\n"
                f"{_format_repair_notes(failed_prev)}\n\n"
                f"Previous block:\n{failed_prev.search_replace_block or ''}\n\n"
                f"Fix all errors above and return the corrected SEARCH/REPLACE block."
            )

        user_msg = HumanMessage(
            content=(
                f"### TASK (EXTEND)\n"
                f"- Existing target file: `{mapping.target_file_path}`\n"
                f"- Layer: `{mapping.target_layer.value}`\n"
                f"- Target symbol: `{mapping.target_symbol_name}`\n"
                f"- Description: {mapping.description}\n\n"
                f"### FEATURE IR\n{ir.model_dump_json(indent=2)}\n\n"
                f"### TARGET CONVENTIONS\n{_format_conventions(conventions)}\n\n"
                f"### ALLOWED EXTERNAL DEPENDENCIES\n{allowed_deps}"
                f"{repair_section}"
            )
        )

        output = self.llm_client.invoke_structured(
            messages=[system_msg, user_msg],
            schema=_GeneratedExtendOutput,
        )
        return ScaffoldedFile(
            file_path=mapping.target_file_path,
            content="",
            layer=mapping.target_layer,
            description=mapping.description,
            action=ComponentAction.EXTEND,
            search_replace_block=output.search_replace_block.strip(),
            instructions=output.instructions.strip(),
        )

    def _generate_smoke_test(
        self,
        smoke_path: str,
        plan: AdaptationPlan,
        ir: FrameworkAgnosticIR,
        conventions: TargetConventionMap,
        allowed_deps: list[str],
        generated_files: list[ScaffoldedFile],
        failed_prev: ScaffoldedFile | None = None,
    ) -> ScaffoldedFile:
        system_msg = SystemMessage(
            content=(
                "You are a senior Python backend engineer. "
                "Write a minimal, self-contained pytest smoke test verifying clean imports, "
                "instantiation, and basic happy-path behavior for the transposed feature. "
                "Use ONLY stdlib, pytest, internal target modules, or Allowed Dependencies. "
                "Do NOT wrap code in markdown fences."
            )
        )
        manifest_summary = [
            f"- {f.action.value}: `{f.file_path}` ({f.description})"
            for f in generated_files
        ]
        repair_section = ""
        if failed_prev:
            repair_section = (
                f"\n\n### PREVIOUS SMOKE TEST FAILED VERIFICATION\n"
                f"{_format_repair_notes(failed_prev)}\n\n"
                f"Previous code:\n{failed_prev.content}\n\n"
                f"Fix all errors above."
            )

        user_msg = HumanMessage(
            content=(
                f"### TASK (SMOKE TEST)\n"
                f"- Test file: `{smoke_path}`\n"
                f"- Feature: `{plan.feature_name}`\n\n"
                f"### PLANNED COMPONENTS\n" + "\n".join(manifest_summary) + "\n\n"
                f"### FEATURE IR SUMMARY\n{ir.summary}\n\n"
                f"### TARGET CONVENTIONS\n{_format_conventions(conventions)}\n\n"
                f"### ALLOWED EXTERNAL DEPENDENCIES\n{allowed_deps}"
                f"{repair_section}"
            )
        )

        output = self.llm_client.invoke_structured(
            messages=[system_msg, user_msg],
            schema=_GeneratedModuleOutput,
        )
        return ScaffoldedFile(
            file_path=smoke_path,
            content=_strip_code_fences(output.content),
            layer=TargetLayer.TEST,
            description=f"Autonomous smoke test for transposed feature '{plan.feature_name}'.",
            action=ComponentAction.CREATE,
            instructions="Run locally after applying the generated modules: `pytest " + smoke_path + "`",
        )


def scaffold_node(state: TranspositionState) -> dict[str, Any]:
    """
    LangGraph node: Synthesizes (or selectively repairs) ScaffoldedFile objects
    and increments retry_count on repair iterations.
    """
    plan = state.get("plan")
    ir = state.get("ir")
    target_profile = state.get("target_profile")
    if not plan or not ir or not target_profile:
        raise ValueError("Cannot scaffold: 'plan', 'ir', or 'target_profile' is missing from TranspositionState.")

    audit_feedback = state.get("audit_feedback")
    retry_count = state.get("retry_count", 0)
    is_repair = bool(audit_feedback)

    scaffolder = FeatureScaffolder()
    files = scaffolder.scaffold(
        plan=plan,
        ir=ir,
        target_profile=target_profile,
        target_manifest=state.get("target_manifest"),
        previous_files=state.get("scaffolded_files"),
        audit_feedback=audit_feedback,
    )
    return {
        "scaffolded_files": files,
        "retry_count": retry_count + 1 if is_repair else retry_count,
    }