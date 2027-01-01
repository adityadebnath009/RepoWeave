"""
verifier.py - Deterministic Static Verifier (Slim Phase 7D).

Validates generated ScaffoldedFile objects without executing untrusted code
or mutating the target repository:
1. Syntax check via ast.parse() + compile()
2. External import check against declared and planned dependencies
3. Structured repair feedback + LangGraph node for Agent Loop #1
"""

from __future__ import annotations

import ast
import re
import sys
import textwrap
from pathlib import PurePosixPath
from typing import Any

from repoweave.schemas.transposition import (
    AdaptationPlan,
    ComponentAction,
    ScaffoldedFile,
    TargetEvidenceManifest,
    TranspositionState,
)

# Common import-name -> PyPI distribution-name mismatches (lowercase, '-' -> '_')
_IMPORT_TO_DIST_ALIASES: dict[str, str] = {
    "argon2": "argon2_cffi",
    "bs4": "beautifulsoup4",
    "crypto": "pycryptodome",
    "cv2": "opencv_python",
    "dateutil": "python_dateutil",
    "dotenv": "python_dotenv",
    "jose": "python_jose",
    "jwt": "pyjwt",
    "magic": "python_magic",
    "pil": "pillow",
    "psycopg2": "psycopg2_binary",
    "sklearn": "scikit_learn",
    "yaml": "pyyaml",
}

_DEP_NAME_PATTERN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_REPLACE_BLOCK_PATTERN = re.compile(
    r"<<<<<<<\s*SEARCH\s*\n.*?\n=======\s*\n(.*?)\n>>>>>>>\s*REPLACE",
    re.DOTALL,
)


def _normalize_pkg(name: str) -> str:
    """Strips extras/version specifiers and normalizes separators for comparison."""
    match = _DEP_NAME_PATTERN.match(name)
    base = match.group(1) if match else name
    return base.lower().replace("-", "_").replace(".", "_")


def _extract_replace_snippets(search_replace_block: str) -> list[str]:
    """Extracts REPLACE bodies from proposed SEARCH/REPLACE blocks."""
    return [m.group(1) for m in _REPLACE_BLOCK_PATTERN.finditer(search_replace_block)]


def _collect_local_roots(
    files: list[ScaffoldedFile],
    target_manifest: TargetEvidenceManifest | None,
) -> set[str]:
    """Collects top-level local package/module names so internal imports aren't flagged."""
    roots: set[str] = set()
    all_paths = [f.file_path for f in files]
    if target_manifest:
        all_paths.extend(target_manifest.imports_by_file.keys())

    for raw_path in all_paths:
        posix = PurePosixPath(raw_path.replace("\\", "/"))
        if not posix.parts:
            continue
        first = posix.parts[0]
        if first.endswith(".py"):
            roots.add(first[:-3])
        else:
            roots.add(first)
    return roots


def _collect_allowed_deps(
    target_manifest: TargetEvidenceManifest | None,
    plan: AdaptationPlan | None,
) -> set[str]:
    """Normalizes declared target dependencies + planned new dependencies."""
    allowed: set[str] = set()
    if target_manifest:
        for dep in target_manifest.declared_dependencies:
            allowed.add(_normalize_pkg(dep))
    if plan:
        for dep in plan.new_dependencies:
            allowed.add(_normalize_pkg(dep))
    return allowed


def _find_unverified_imports(
    tree: ast.AST,
    allowed_deps: set[str],
    local_roots: set[str],
) -> list[str]:
    """Returns sorted external top-level imports missing from allowed deps."""
    stdlib = sys.stdlib_module_names
    missing: set[str] = set()

    for node in ast.walk(tree):
        top_level: str | None = None
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.split(".")[0]
                _check_import(top_level, stdlib, local_roots, allowed_deps, missing)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0 or not node.module:
                continue  # Relative import is internal to the target repo
            top_level = node.module.split(".")[0]
            _check_import(top_level, stdlib, local_roots, allowed_deps, missing)

    return sorted(missing)


def _check_import(
    top_level: str,
    stdlib: frozenset[str],
    local_roots: set[str],
    allowed_deps: set[str],
    missing: set[str],
) -> None:
    if top_level in stdlib or top_level in local_roots:
        return
    normalized = _normalize_pkg(top_level)
    alias_norm = _IMPORT_TO_DIST_ALIASES.get(normalized)
    if normalized in allowed_deps or (alias_norm and alias_norm in allowed_deps):
        return
    missing.add(top_level)


def _check_python_source(
    source: str,
    file_path: str,
    allowed_deps: set[str],
    local_roots: set[str],
    *,
    dedent: bool = False,
) -> tuple[bool, str | None, list[str]]:
    """Parses and compiles a Python string, returning (syntax_valid, error, unverified_imports)."""
    candidate = textwrap.dedent(source) if dedent else source
    try:
        tree = ast.parse(candidate, filename=file_path)
        compile(tree, file_path, "exec")
    except SyntaxError as exc:
        line_info = f" (line {exc.lineno})" if exc.lineno is not None else ""
        return False, f"SyntaxError{line_info}: {exc.msg}", []

    unverified = _find_unverified_imports(tree, allowed_deps, local_roots)
    return True, None, unverified


class ScaffoldVerifier:
    """
    Deterministic static verifier for generated ScaffoldedFile items.
    Runs syntax compilation and AST import auditing without executing code.
    """

    def verify_all(
        self,
        scaffolded_files: list[ScaffoldedFile],
        target_manifest: TargetEvidenceManifest | None = None,
        plan: AdaptationPlan | None = None,
    ) -> tuple[list[ScaffoldedFile], bool, str | None]:
        """
        Verifies all scaffolded files and returns:
        - updated ScaffoldedFile copies with check results attached
        - audit_passed (True only when every item passes syntax + import checks)
        - audit_feedback (concise error summary for the self-repair LLM, or None)
        """
        allowed_deps = _collect_allowed_deps(target_manifest, plan)
        local_roots = _collect_local_roots(scaffolded_files, target_manifest)

        verified: list[ScaffoldedFile] = []
        issues: list[str] = []

        for item in scaffolded_files:
            if item.action == ComponentAction.REUSE:
                verified.append(
                    item.model_copy(
                        update={
                            "syntax_valid": True,
                            "syntax_error": None,
                            "unverified_imports": [],
                        }
                    )
                )
                continue

            if item.action == ComponentAction.EXTEND:
                snippets = _extract_replace_snippets(item.search_replace_block or "")
                if not snippets:
                    # Fallback: verify content only if the LLM provided standalone code
                    if item.content.strip():
                        valid, err, unverified = _check_python_source(
                            item.content, item.file_path, allowed_deps, local_roots, dedent=True
                        )
                    else:
                        valid, err, unverified = True, None, []
                else:
                    valid = True
                    err = None
                    missing_set: set[str] = set()
                    for idx, snippet in enumerate(snippets, start=1):
                        s_valid, s_err, s_unverified = _check_python_source(
                            snippet,
                            f"{item.file_path}#replace_{idx}",
                            allowed_deps,
                            local_roots,
                            dedent=True,
                        )
                        if not s_valid and valid:
                            valid = False
                            err = s_err
                        missing_set.update(s_unverified)
                    unverified = sorted(missing_set)
            else:
                # CREATE / ADAPT: verify full module source
                if not item.content.strip():
                    valid, err, unverified = False, "Empty generated module content.", []
                else:
                    valid, err, unverified = _check_python_source(
                        item.content, item.file_path, allowed_deps, local_roots
                    )

            verified.append(
                item.model_copy(
                    update={
                        "syntax_valid": valid,
                        "syntax_error": err,
                        "unverified_imports": unverified,
                    }
                )
            )

            if not valid:
                issues.append(f"- `{item.file_path}` ({item.action.value}): {err}")
            if unverified:
                joined = ", ".join(unverified)
                issues.append(
                    f"- `{item.file_path}` ({item.action.value}): "
                    f"unverified external imports [{joined}] (not in target or planned dependencies)."
                )

        if issues:
            return verified, False, "\n".join(issues)
        return verified, True, None


def verify_scaffold_node(state: TranspositionState) -> dict[str, Any]:
    """
    LangGraph node: Deterministically verifies scaffolded files and writes
    audit status + repair feedback back into TranspositionState.
    """
    verifier = ScaffoldVerifier()
    verified, passed, feedback = verifier.verify_all(
        scaffolded_files=state.get("scaffolded_files", []),
        target_manifest=state.get("target_manifest"),
        plan=state.get("plan"),
    )
    return {
        "scaffolded_files": verified,
        "audit_passed": passed,
        "audit_feedback": feedback,
    }