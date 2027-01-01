"""
Offline unit and LangGraph workflow tests for:
- app/transposition/verifier.py  (Slim Phase 7D static verification)
- app/transposition/scaffolder.py (Slim Phase 7C synthesis + selective repair)
- app/transposition/pipeline.py   (Compiled StateGraph + Agent Loop #1)
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from repoweave.schemas.slice import CodeSymbol, SymbolKind, VerticalSlice
from repoweave.schemas.transposition import (
    AdaptationPlan,
    ComponentAction,
    ComponentMapping,
    DataContract,
    DataContractField,
    FrameworkAgnosticIR,
    ScaffoldedFile,
    TargetConventionMap,
    TargetEvidenceManifest,
    TargetLayer,
    TargetRepositoryProfile,
)
from repoweave.transposition import pipeline as pipeline_mod
from repoweave.transposition.profile_validator import ValidationReport
from repoweave.transposition.scaffolder import FeatureScaffolder
from repoweave.transposition.verifier import ScaffoldVerifier


# ─────────────────────────────────────────────────────────────────────────────
# Shared Fixtures & Fake LLMClient
# ─────────────────────────────────────────────────────────────────────────────


class FakeLLMClient:
    """Deterministic fake matching LLMClient.invoke_structured(messages, schema)."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def invoke_structured(
        self,
        messages: list[Any],
        schema: type[BaseModel],
        max_retries: int = 1,
    ) -> BaseModel:
        self.calls.append({"messages": messages, "schema": schema})
        return self._handler(messages, schema)


def _sample_ir() -> FrameworkAgnosticIR:
    return FrameworkAgnosticIR(
        feature_name="Retry Policy",
        summary="Retries transient failures with exponential backoff.",
        contracts=[
            DataContract(
                name="RetryConfig",
                fields=[DataContractField(name="max_attempts", field_type="int")],
            )
        ],
        source_provenance_files=["retry.py"],
    )


def _sample_manifest() -> TargetEvidenceManifest:
    return TargetEvidenceManifest(
        target_root="/tmp/fake_target",
        total_files_scanned=3,
        files_indexed_count=3,
        parse_error_count=0,
        declared_dependencies=["PyYAML>=6.0", "python-dotenv==1.0.0", "passlib[bcrypt]"],
        imports_by_file={"app/services/existing.py": ["yaml"]},
    )


def _sample_profile() -> TargetRepositoryProfile:
    return TargetRepositoryProfile(
        target_root="/tmp/fake_target",
        architectural_style="Clean Architecture",
        conventions=TargetConventionMap(
            existing_entities=["User"],
            existing_services=["UserService"],
        ),
    )


def _sample_slice() -> VerticalSlice:
    sym = CodeSymbol(
        symbol_id="retry.py:with_retry",
        name="with_retry",
        qualified_name="with_retry",
        kind=SymbolKind.FUNCTION,
        file_path="retry.py",
        line_start=1,
        line_end=3,
        source_code="def with_retry(fn):\n    return fn()\n",
    )
    return VerticalSlice(
        feature_name="Retry Policy",
        symbols=[sym],
        files_involved=["retry.py"],
        total_lines_of_code=2,
    )


def _sample_plan() -> AdaptationPlan:
    return AdaptationPlan(
        feature_name="Retry Policy",
        target_root="/tmp/fake_target",
        mappings=[
            ComponentMapping(
                source_id="user_model",
                target_layer=TargetLayer.ENTITY,
                action=ComponentAction.REUSE,
                target_file_path="app/entities/user.py",
                target_symbol_name="User",
                description="Reuse existing User entity.",
            ),
            ComponentMapping(
                source_id="retry_config",
                target_layer=TargetLayer.SCHEMA,
                action=ComponentAction.CREATE,
                target_file_path="app/schemas/retry.py",
                target_symbol_name="RetryConfig",
                description="Create Pydantic retry config schema.",
            ),
            ComponentMapping(
                source_id="retry_hook",
                target_layer=TargetLayer.SERVICE,
                action=ComponentAction.EXTEND,
                target_file_path="app/services/user_service.py",
                target_symbol_name="UserService",
                description="Extend UserService with retry helper.",
            ),
        ],
        new_dependencies=["SQLAlchemy>=2.0"],
        schema_diff_summary="No schema migration required.",
    )


# ─────────────────────────────────────────────────────────────────────────────
# 1. ScaffoldVerifier Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_verifier_passes_valid_module_with_aliases_and_local_imports() -> None:
    files = [
        ScaffoldedFile(
            file_path="app/services/retry_service.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.CREATE,
            description="Valid retry service",
            content=(
                "import os\n"
                "import yaml\n"
                "from dotenv import load_dotenv\n"
                "from sqlalchemy.orm import Session\n"
                "from app.schemas.retry import RetryConfig\n"
                "\n"
                "def run(cfg: RetryConfig) -> bool:\n"
                "    return bool(cfg)\n"
            ),
        ),
        ScaffoldedFile(
            file_path="app/schemas/retry.py",
            layer=TargetLayer.SCHEMA,
            action=ComponentAction.CREATE,
            description="Valid schema",
            content="class RetryConfig:\n    max_attempts: int = 3\n",
        ),
    ]

    verified, passed, feedback = ScaffoldVerifier().verify_all(
        files, target_manifest=_sample_manifest(), plan=_sample_plan()
    )

    assert passed is True
    assert feedback is None
    assert all(f.syntax_valid and not f.unverified_imports for f in verified)


def test_verifier_catches_syntax_error_with_line_number() -> None:
    files = [
        ScaffoldedFile(
            file_path="app/services/bad.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.CREATE,
            description="Broken syntax",
            content="def broken(:\n    pass\n",
        )
    ]

    verified, passed, feedback = ScaffoldVerifier().verify_all(files)

    assert passed is False
    assert verified[0].syntax_valid is False
    assert "line 1" in (verified[0].syntax_error or "")
    assert feedback is not None and "app/services/bad.py" in feedback


def test_verifier_catches_semantic_compile_error() -> None:
    files = [
        ScaffoldedFile(
            file_path="app/services/top_return.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.CREATE,
            description="Top-level return",
            content="return 42\n",
        )
    ]

    verified, passed, _ = ScaffoldVerifier().verify_all(files)

    assert passed is False
    assert verified[0].syntax_valid is False
    assert "SyntaxError" in (verified[0].syntax_error or "")


def test_verifier_catches_empty_create_module() -> None:
    files = [
        ScaffoldedFile(
            file_path="app/services/empty.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.CREATE,
            description="Empty module",
            content="   \n",
        )
    ]

    verified, passed, feedback = ScaffoldVerifier().verify_all(files)

    assert passed is False
    assert verified[0].syntax_valid is False
    assert "Empty" in (feedback or "")


def test_verifier_flags_unverified_external_import() -> None:
    files = [
        ScaffoldedFile(
            file_path="app/services/hallucinated.py",
            layer=TargetLayer.SERVICE,
            action=ComponentAction.CREATE,
            description="Hallucinated lib",
            content="import nonexistent_magic_lib\n\nx = 1\n",
        )
    ]

    verified, passed, feedback = ScaffoldVerifier().verify_all(
        files, target_manifest=_sample_manifest(), plan=_sample_plan()
    )

    assert passed is False
    assert verified[0].syntax_valid is True
    assert verified[0].unverified_imports == ["nonexistent_magic_lib"]
    assert "nonexistent_magic_lib" in (feedback or "")


def test_verifier_skips_reuse_and_checks_dedented_extend_block() -> None:
    reuse_item = ScaffoldedFile(
        file_path="app/entities/user.py",
        layer=TargetLayer.ENTITY,
        action=ComponentAction.REUSE,
        description="Reuse user",
        content="",
        instructions="Reuse as-is.",
    )
    valid_extend = ScaffoldedFile(
        file_path="app/services/user_service.py",
        layer=TargetLayer.SERVICE,
        action=ComponentAction.EXTEND,
        description="Add indented method",
        content="",
        search_replace_block=(
            "<<<<<<< SEARCH\n"
            "    def get_user(self):\n"
            "        pass\n"
            "=======\n"
            "    def get_user_with_retry(self) -> None:\n"
            "        return None\n"
            ">>>>>>> REPLACE"
        ),
    )
    broken_extend = ScaffoldedFile(
        file_path="app/services/other_service.py",
        layer=TargetLayer.SERVICE,
        action=ComponentAction.EXTEND,
        description="Broken replace block",
        content="",
        search_replace_block=(
            "<<<<<<< SEARCH\n"
            "    def run(self):\n"
            "        pass\n"
            "=======\n"
            "    def run(self:\n"
            "        pass\n"
            ">>>>>>> REPLACE"
        ),
    )

    verified, passed, feedback = ScaffoldVerifier().verify_all(
        [reuse_item, valid_extend, broken_extend],
        target_manifest=_sample_manifest(),
    )

    assert passed is False
    assert verified[0].syntax_valid is True
    assert verified[1].syntax_valid is True
    assert verified[2].syntax_valid is False
    assert "other_service.py" in (feedback or "")


# ─────────────────────────────────────────────────────────────────────────────
# 2. FeatureScaffolder Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_scaffolder_handles_reuse_create_extend_and_strips_fences() -> None:
    def handler(messages: list[Any], schema: type[BaseModel]) -> BaseModel:
        if schema.__name__ == "_GeneratedExtendOutput":
            return schema(
                search_replace_block=(
                    "<<<<<<< SEARCH\n"
                    "    pass\n"
                    "=======\n"
                    "    def retry_fetch(self) -> bool:\n"
                    "        return True\n"
                    ">>>>>>> REPLACE"
                ),
                instructions="Add `retry_fetch` inside `UserService`.",
            )
        return schema(
            content="```python\nclass RetryConfig:\n    max_attempts: int = 3\n```",
            instructions="Import RetryConfig where needed.",
        )

    fake = FakeLLMClient(handler)
    scaffolder = FeatureScaffolder(llm_client=fake)

    files = scaffolder.scaffold(
        plan=_sample_plan(),
        ir=_sample_ir(),
        target_profile=_sample_profile(),
        target_manifest=_sample_manifest(),
        include_smoke_test=True,
    )

    # REUSE skips LLM; CREATE + EXTEND + SMOKE = 3 LLM calls
    assert len(fake.calls) == 3
    by_path = {f.file_path: f for f in files}

    assert by_path["app/entities/user.py"].action == ComponentAction.REUSE
    assert by_path["app/entities/user.py"].content == ""
    assert "Reuse existing" in (by_path["app/entities/user.py"].instructions or "")

    assert by_path["app/schemas/retry.py"].content == "class RetryConfig:\n    max_attempts: int = 3"
    assert by_path["app/services/user_service.py"].action == ComponentAction.EXTEND
    assert "<<<<<<< SEARCH" in (by_path["app/services/user_service.py"].search_replace_block or "")
    assert "app/test/test_retry_policy_smoke.py" in by_path


def test_scaffolder_repair_mode_regenerates_only_failed_files() -> None:
    good_schema = ScaffoldedFile(
        file_path="app/schemas/retry.py",
        layer=TargetLayer.SCHEMA,
        action=ComponentAction.CREATE,
        description="Good schema",
        content="class RetryConfig:\n    max_attempts: int = 3\n",
        syntax_valid=True,
        unverified_imports=[],
    )
    bad_extend = ScaffoldedFile(
        file_path="app/services/user_service.py",
        layer=TargetLayer.SERVICE,
        action=ComponentAction.EXTEND,
        description="Bad extend",
        content="",
        search_replace_block="<<<<<<< SEARCH\npass\n=======\ndef broken(:\n>>>>>>> REPLACE",
        syntax_valid=False,
        syntax_error="SyntaxError (line 1): invalid syntax",
    )
    reuse_user = ScaffoldedFile(
        file_path="app/entities/user.py",
        layer=TargetLayer.ENTITY,
        action=ComponentAction.REUSE,
        description="Reuse user",
        content="",
        instructions="Reuse as-is.",
        syntax_valid=True,
    )
    good_smoke = ScaffoldedFile(
        file_path="app/test/test_retry_policy_smoke.py",
        layer=TargetLayer.TEST,
        action=ComponentAction.CREATE,
        description="Good smoke",
        content="def test_ok():\n    assert True\n",
        syntax_valid=True,
    )

    def handler(messages: list[Any], schema: type[BaseModel]) -> BaseModel:
        prompt_text = messages[-1].content
        assert "SyntaxError (line 1)" in prompt_text
        return schema(
            search_replace_block=(
                "<<<<<<< SEARCH\npass\n=======\ndef fixed(self) -> bool:\n    return True\n>>>>>>> REPLACE"
            ),
            instructions="Replace broken method with fixed version.",
        )

    fake = FakeLLMClient(handler)
    scaffolder = FeatureScaffolder(llm_client=fake)

    repaired = scaffolder.scaffold(
        plan=_sample_plan(),
        ir=_sample_ir(),
        target_profile=_sample_profile(),
        target_manifest=_sample_manifest(),
        previous_files=[reuse_user, good_schema, bad_extend, good_smoke],
        audit_feedback="- `app/services/user_service.py`: SyntaxError (line 1)",
        include_smoke_test=True,
    )

    # ONLY the failed EXTEND file should invoke the LLM
    assert len(fake.calls) == 1
    by_path = {f.file_path: f for f in repaired}
    assert by_path["app/schemas/retry.py"] == good_schema
    assert by_path["app/test/test_retry_policy_smoke.py"] == good_smoke
    assert "def fixed(self)" in (by_path["app/services/user_service.py"].search_replace_block or "")


# ─────────────────────────────────────────────────────────────────────────────
# 3. Pipeline (LangGraph StateGraph + Agent Loop #1) Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_profile_target_node_rejects_blank_path() -> None:
    with pytest.raises(ValueError, match="not available"):
        pipeline_mod.profile_target_node({"target_repo_path": "   "})


def test_profile_target_node_attaches_conventions(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _sample_manifest()
    conventions = TargetConventionMap(existing_entities=["Order"])
    raw_profile = TargetRepositoryProfile(target_root="/tmp/fake_target")
    report = ValidationReport(
        is_valid=True,
        verified_components_count=2,
        rejected_components_count=1,
        hallucinated_files=["ghost.py"],
        hallucinated_symbols=[],
        coverage_score=0.8,
    )

    class StubIndexer:
        def index_repository(self, path: str):
            return object(), manifest

        def discover_convention_map(self, index: Any, m: Any):
            return conventions

    class StubArchitect:
        def analyze_manifest(self, manifest: TargetEvidenceManifest):
            return raw_profile

    class StubValidator:
        def validate_profile(self, profile: TargetRepositoryProfile, index: Any):
            return profile, report

    monkeypatch.setattr(pipeline_mod, "TargetRepositoryIndexer", StubIndexer)
    monkeypatch.setattr(pipeline_mod, "TargetArchitect", StubArchitect)
    monkeypatch.setattr(pipeline_mod, "ProfileValidator", StubValidator)

    out = pipeline_mod.profile_target_node({"target_repo_path": "/tmp/fake_target"})

    assert out["target_manifest"] == manifest
    assert out["conventions"] == conventions
    assert out["target_profile"].conventions == conventions


def test_pipeline_self_repair_loop_succeeds_after_one_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"scaffold": 0}

    def fake_profile_node(state: dict[str, Any]) -> dict[str, Any]:
        return {
            "target_manifest": _sample_manifest(),
            "target_profile": _sample_profile(),
            "conventions": _sample_profile().conventions,
        }

    def fake_ir_node(state: dict[str, Any]) -> dict[str, Any]:
        return {"ir": _sample_ir()}

    def fake_plan_node(state: dict[str, Any]) -> dict[str, Any]:
        return {"plan": _sample_plan()}

    def fake_scaffold_node(state: dict[str, Any]) -> dict[str, Any]:
        calls["scaffold"] += 1
        retry_count = state.get("retry_count", 0)
        is_repair = bool(state.get("audit_feedback"))
        content = "def ok():\n    return 1\n" if is_repair else "def broken(:\n    pass\n"
        return {
            "scaffolded_files": [
                ScaffoldedFile(
                    file_path="app/schemas/retry.py",
                    layer=TargetLayer.SCHEMA,
                    action=ComponentAction.CREATE,
                    description="Retry schema",
                    content=content,
                )
            ],
            "retry_count": retry_count + 1 if is_repair else retry_count,
        }

    monkeypatch.setattr(pipeline_mod, "profile_target_node", fake_profile_node)
    monkeypatch.setattr(pipeline_mod, "extract_ir_node", fake_ir_node)
    monkeypatch.setattr(pipeline_mod, "plan_adaptation_node", fake_plan_node)
    monkeypatch.setattr(pipeline_mod, "scaffold_node", fake_scaffold_node)

    result = pipeline_mod.run_transposition(_sample_slice(), "/tmp/fake_target", max_retries=3)

    assert calls["scaffold"] == 2
    assert result.audit_passed is True
    assert result.success is True
    assert result.audit_feedback is None
    assert result.scaffolded_files[0].syntax_valid is True


def test_pipeline_stops_cleanly_when_max_retries_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"scaffold": 0}

    monkeypatch.setattr(
        pipeline_mod,
        "profile_target_node",
        lambda state: {
            "target_manifest": _sample_manifest(),
            "target_profile": _sample_profile(),
            "conventions": _sample_profile().conventions,
        },
    )
    monkeypatch.setattr(pipeline_mod, "extract_ir_node", lambda state: {"ir": _sample_ir()})
    monkeypatch.setattr(pipeline_mod, "plan_adaptation_node", lambda state: {"plan": _sample_plan()})

    def always_broken(state: dict[str, Any]) -> dict[str, Any]:
        calls["scaffold"] += 1
        retry_count = state.get("retry_count", 0)
        is_repair = bool(state.get("audit_feedback"))
        return {
            "scaffolded_files": [
                ScaffoldedFile(
                    file_path="app/schemas/retry.py",
                    layer=TargetLayer.SCHEMA,
                    action=ComponentAction.CREATE,
                    description="Always broken",
                    content="def still_broken(:\n    pass\n",
                )
            ],
            "retry_count": retry_count + 1 if is_repair else retry_count,
        }

    monkeypatch.setattr(pipeline_mod, "scaffold_node", always_broken)

    result = pipeline_mod.run_transposition(_sample_slice(), "/tmp/fake_target", max_retries=2)

    # 1 initial pass + 2 repair retries = 3 calls total
    assert calls["scaffold"] == 3
    assert result.audit_passed is False
    assert result.success is False
    assert result.audit_feedback is not None and "SyntaxError" in result.audit_feedback
