"""
call_graph.py - Builds the directed dependency graph and resolves symbol calls.
Implements the CallGraphResolver protocol using SymbolTable and a 4-stage waterfall.
"""
import builtins
import re
from collections import defaultdict
from pathlib import PurePosixPath

from repoweave.schemas.slice import CodeSymbol, FunctionCall, ImportStatement, SymbolKind
from repoweave.slicing.symbol_table import SymbolTable

_BUILTINS: frozenset[str] = frozenset(dir(builtins))

# Common container, IO, and lifecycle method names that must not match an
# unrelated receiver via the unique-import fallback (Pass 2b).
_GENERIC_METHOD_NAMES: frozenset[str] = frozenset(
    {
        "get", "set", "update", "items", "keys", "values", "pop", "popitem",
        "setdefault", "clear", "copy", "close", "aclose", "open", "read",
        "readline", "readlines", "write", "writelines", "flush", "seek",
        "tell", "append", "extend", "insert", "remove", "add", "discard",
        "count", "index", "sort", "reverse", "encode", "decode", "format",
        "split", "rsplit", "splitlines", "join", "strip", "lstrip", "rstrip",
        "lower", "upper", "title", "replace", "startswith", "endswith",
        "find", "rfind", "match", "search", "sub", "send", "recv", "next",
        "reset", "start", "stop", "run", "execute", "handle", "process",
        "parse", "load", "dump", "save", "delete", "create", "check", "init",
        "clone", "merge", "diff", "peek", "put", "fetch", "wait", "cancel",
    }
)


def _split_identifier_tokens(identifier: str) -> list[str]:
    """Splits snake_case, dotted, or CamelCase identifiers into lowercase word tokens."""
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", identifier)
    return [tok.lower() for tok in re.split(r"[_\.]+", normalized) if tok]


def _token_matches(rec_tok: str, cand_tok: str) -> bool:
    """Checks whether a receiver token matches a class/module token."""
    if rec_tok == cand_tok:
        return True
    if len(rec_tok) >= 3 and len(cand_tok) >= 3:
        if rec_tok.rstrip("s") == cand_tok.rstrip("s"):
            return True
        if cand_tok.startswith(rec_tok) or rec_tok.startswith(cand_tok):
            return True
        # Shared 5-char stem (e.g. 'escalate' <-> 'escalation', 'penalty' <-> 'penalties')
        if len(rec_tok) >= 5 and len(cand_tok) >= 5 and rec_tok[:5] == cand_tok[:5]:
            return True
        # Compound word containment (e.g. 'load' inside 'workload')
        if len(rec_tok) >= 4 and rec_tok in cand_tok:
            return True
    return False


def _receiver_matches_class(
    receiver: str,
    class_name: str,
    alias_map: dict[str, str],
    source_module: str = "",
) -> bool:
    """Checks high-confidence affinity between a call receiver and an imported class or its module."""
    if alias_map.get(receiver) == class_name:
        return True

    rec = receiver.lstrip("_").lower()
    if len(rec) < 2:
        return False

    cls_tokens = _split_identifier_tokens(class_name)
    mod_tokens = _split_identifier_tokens(source_module.lstrip(".")) if source_module else []
    rec_tokens = _split_identifier_tokens(rec)
    if not rec_tokens or (not cls_tokens and not mod_tokens):
        return False

    # Match exact initials for short acronyms (e.g. 'ws' -> WebSocketHub)
    if cls_tokens and len(rec) >= 2 and rec.isalpha():
        initials = "".join(tok[0] for tok in cls_tokens)
        if initials.startswith(rec) or rec == initials:
            return True

    candidate_tokens = cls_tokens + mod_tokens
    for rt in rec_tokens:
        if len(rt) < 2:
            continue
        if any(_token_matches(rt, ct) for ct in candidate_tokens):
            return True

    return False


def _module_matches_file(source_module: str, caller_file: str, target_file: str) -> bool:
    """Checks whether an import's source_module resolves to target_file (supports relative imports)."""
    if not source_module:
        return False

    caller_p = PurePosixPath(caller_file.replace("\\", "/"))
    target_p = PurePosixPath(target_file.replace("\\", "/"))

    if target_p.name == "__init__.py":
        target_mod = "" if target_p.parent == PurePosixPath(".") else target_p.parent.as_posix()
    else:
        target_mod = target_p.with_suffix("").as_posix()

    if not target_mod:
        return False

    if source_module.startswith("."):
        level = len(source_module) - len(source_module.lstrip("."))
        rel_mod = source_module[level:].replace(".", "/")
        base = caller_p.parent
        for _ in range(level - 1):
            if base == PurePosixPath("."):
                break
            base = base.parent
        if base == PurePosixPath("."):
            expected = rel_mod
        elif rel_mod:
            expected = f"{base.as_posix()}/{rel_mod}"
        else:
            expected = base.as_posix()
        return bool(expected) and (target_mod == expected or target_mod.endswith(f"/{expected}"))

    mod_path = source_module.replace(".", "/")
    return target_mod == mod_path or target_mod.endswith(f"/{mod_path}")


class CallGraphTracer:
    """
    Constructs a directed call graph across repository symbols.
    Resolves raw syntactic calls to canonical symbol_id coordinates.
    """

    def build_call_graph(
        self,
        symbols: list[CodeSymbol],
        imports_by_file: dict[str, list[ImportStatement]],
    ) -> tuple[list[FunctionCall], dict[str, set[str]]]:
        """
        Builds the resolved function call edges and forward adjacency graph.

        Returns:
            - list[FunctionCall]: Detailed call edges.
            - dict[str, set[str]]: Adjacency list (caller_symbol_id -> set of callee_symbol_ids).
        """
        table = SymbolTable(symbols)
        all_calls: list[FunctionCall] = []
        forward_graph: dict[str, set[str]] = defaultdict(set)

        for caller in symbols:
            # Pure variables don't initiate runtime call edges directly
            if caller.kind == SymbolKind.VARIABLE:
                continue

            file_imports = imports_by_file.get(caller.file_path, [])

            for raw_callee in caller.outgoing_calls:
                resolved_id = self._resolve_callee(
                    caller=caller,
                    raw_callee=raw_callee,
                    file_imports=file_imports,
                    table=table,
                )

                call_edge = FunctionCall(
                    caller_symbol_id=caller.symbol_id,
                    raw_callee=raw_callee,
                    resolved_symbol_id=resolved_id,
                    file_path=caller.file_path,
                    line_number=caller.line_start,
                )
                all_calls.append(call_edge)

                if resolved_id:
                    forward_graph[caller.symbol_id].add(resolved_id)

        return all_calls, dict(forward_graph)

    def _resolve_callee(
        self,
        caller: CodeSymbol,
        raw_callee: str,
        file_imports: list[ImportStatement],
        table: SymbolTable,
    ) -> str | None:
        """Resolves a raw callee string to a canonical symbol_id using the 4-stage waterfall."""
        clean_callee = raw_callee.replace("()", "")

        # -------------------------------------------------------------
        # STAGE 1: Local Scope (Same Class or Same File)
        # -------------------------------------------------------------
        # 1a. Call on 'self' within a class (walk up enclosing classes if nested)
        if clean_callee.startswith("self.") and "." in caller.qualified_name:
            method_name = clean_callee.split(".", 1)[1]
            parts = caller.qualified_name.split(".")[:-1]
            while parts:
                candidate_class = ".".join(parts)
                local_method = table.find_in_class(candidate_class, method_name)
                if local_method and local_method.file_path == caller.file_path:
                    return local_method.symbol_id
                parts.pop()

        # 1b. Direct call in the same file (e.g. validate_order)
        if "." not in clean_callee:
            local_sym = table.find_in_file(caller.file_path, clean_callee)
            if local_sym:
                return local_sym.symbol_id

        # 1c. Call on a class defined in the same file (e.g. Svc.run or OrderService.calculate)
        if "." in clean_callee and not clean_callee.startswith("self."):
            prefix, attr = clean_callee.split(".", 1)
            class_in_file = table.find_in_file(caller.file_path, prefix)
            if class_in_file and class_in_file.kind == SymbolKind.CLASS:
                method_in_class = table.lookup_by_id(f"{caller.file_path}:{prefix}.{attr}")
                if method_in_class:
                    return method_in_class.symbol_id

        # -------------------------------------------------------------
        # STAGE 2: Import-Aware Scope (from X import Y or import X)
        # -------------------------------------------------------------
        for imp in file_imports:
            # 2a. Direct imported module name (import setup_app -> setup_app())
            if not imp.is_from:
                if clean_callee == imp.source_module:
                    matching_syms = [
                        s
                        for s in table.find_by_name(clean_callee)
                        if _module_matches_file(imp.source_module, caller.file_path, s.file_path)
                    ]
                    if matching_syms:
                        return matching_syms[0].symbol_id
                # 2b. Module attribute call (import auth_module -> auth_module.verify())
                if clean_callee.startswith(f"{imp.source_module}."):
                    fn_name = clean_callee.split(".", 1)[1]
                    matching_syms = [
                        s
                        for s in table.find_by_name(fn_name)
                        if _module_matches_file(imp.source_module, caller.file_path, s.file_path)
                    ]
                    if matching_syms:
                        return matching_syms[0].symbol_id

            if imp.is_from:
                aliased_away = set(imp.alias_map.values()) - set(imp.alias_map.keys())
                for name in imp.imported_names:
                    # Skip original name when it was only bound under an alias
                    if name in aliased_away:
                        continue
                    # Direct function/class call: from auth import hash_pwd -> hash_pwd()
                    if clean_callee == name:
                        syms = [
                            s
                            for s in table.find_by_name(name)
                            if _module_matches_file(imp.source_module, caller.file_path, s.file_path)
                        ]
                        if syms:
                            return syms[0].symbol_id

        # Method call on imported class (e.g. self.discount.calculate() or DiscountEngine.calculate())
        if "." in clean_callee:
            parts = clean_callee.split(".")
            method_part = parts[-1]
            receiver = parts[-2] if len(parts) >= 2 else ""

            if receiver and receiver != "self":
                # Pass 2a: High-confidence affinity match (receiver aligns with imported class, module, or alias)
                for imp in file_imports:
                    if imp.is_from:
                        for name in imp.imported_names:
                            if _receiver_matches_class(receiver, name, imp.alias_map, imp.source_module):
                                class_method = table.find_in_class(name, method_part)
                                if class_method and _module_matches_file(
                                    imp.source_module, caller.file_path, class_method.file_path
                                ):
                                    return class_method.symbol_id

                # Pass 2b: Guarded fallback only for unique, non-generic, non-dunder methods
                if (
                    method_part not in _GENERIC_METHOD_NAMES
                    and not (method_part.startswith("__") and method_part.endswith("__"))
                ):
                    candidates: list[str] = []
                    for imp in file_imports:
                        if imp.is_from:
                            for name in imp.imported_names:
                                class_method = table.find_in_class(name, method_part)
                                if class_method and _module_matches_file(
                                    imp.source_module, caller.file_path, class_method.file_path
                                ):
                                    if class_method.symbol_id not in candidates:
                                        candidates.append(class_method.symbol_id)
                    if len(candidates) == 1:
                        return candidates[0]

        # -------------------------------------------------------------
        # STAGE 3: Aliases (import X as Y or from X import Y as Z)
        # -------------------------------------------------------------
        for imp in file_imports:
            for alias, original in imp.alias_map.items():
                if clean_callee == alias:
                    matching = [
                        s
                        for s in table.find_by_name(original)
                        if _module_matches_file(imp.source_module, caller.file_path, s.file_path)
                    ]
                    if matching:
                        return matching[0].symbol_id
                if clean_callee.startswith(f"{alias}."):
                    suffix = clean_callee.split(".", 1)[1]
                    matching = [
                        s
                        for s in table.find_by_name(suffix)
                        if _module_matches_file(imp.source_module, caller.file_path, s.file_path)
                    ]
                    if matching:
                        return matching[0].symbol_id

        # -------------------------------------------------------------
        # STAGE 4: Fallback to unique non-method symbol matching in the index
        # -------------------------------------------------------------
        if "." not in clean_callee and clean_callee not in _BUILTINS:
            # Never hijack an external/unresolved import or an aliased-away original name
            explicitly_imported: set[str] = set()
            for imp in file_imports:
                if imp.is_from:
                    explicitly_imported.update(imp.imported_names)
                    explicitly_imported.update(imp.alias_map.keys())
                else:
                    explicitly_imported.add(imp.source_module)
                    explicitly_imported.update(imp.alias_map.keys())
            if clean_callee in explicitly_imported:
                return None

            matches = [s for s in table.find_by_name(clean_callee) if s.kind != SymbolKind.METHOD]
            if len(matches) == 1:
                return matches[0].symbol_id

        return None
