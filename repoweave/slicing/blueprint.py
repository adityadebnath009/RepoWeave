"""
blueprint.py - Architectural blueprint generator.
Renders an extracted VerticalSlice into interactive Mermaid flowcharts
and comprehensive Markdown architectural specification documents.
"""
import hashlib
import re

from repoweave.schemas.slice import CodeSymbol, SymbolKind, VerticalSlice


def _sanitize_mermaid_id(symbol_id: str) -> str:
    """Sanitizes symbol ID to be a valid Mermaid node identifier."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", symbol_id)


def _build_mermaid_id_map(symbol_ids: list[str]) -> dict[str, str]:
    """
    Maps each unique symbol_id to a valid, collision-free Mermaid node ID.
    Keeps the clean sanitized ID when unique; appends a deterministic short hash
    suffix only when distinct symbol_ids sanitize to the same identifier.
    """
    sanitized_groups: dict[str, list[str]] = {}
    for sid in sorted(set(symbol_ids)):
        sanitized_groups.setdefault(_sanitize_mermaid_id(sid), []).append(sid)

    id_map: dict[str, str] = {}
    used_ids: set[str] = set()

    # Reserve non-colliding clean IDs first
    for base_id, group in sorted(sanitized_groups.items()):
        if len(group) == 1:
            id_map[group[0]] = base_id
            used_ids.add(base_id)

    # Disambiguate colliding groups with deterministic SHA-256 suffixes
    for base_id, group in sorted(sanitized_groups.items()):
        if len(group) <= 1:
            continue
        for sid in group:
            digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()
            suffix_len = 6
            candidate = f"{base_id}_{digest[:suffix_len]}"
            while candidate in used_ids:
                suffix_len += 2
                candidate = f"{base_id}_{digest[:suffix_len]}"
            id_map[sid] = candidate
            used_ids.add(candidate)

    return id_map


def _escape_mermaid_label(text: str) -> str:
    """Escapes characters that break quoted Mermaid labels while preserving generics like <T>."""
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace('"', "&quot;")


def _escape_md_table_cell(text: str) -> str:
    """Escapes pipes and collapses newlines for safe Markdown table cells."""
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _markdown_code_fence(code: str, lang: str = "python") -> list[str]:
    """Wraps source code in a backtick fence longer than any backtick run inside the code."""
    longest_run = max((len(m.group(0)) for m in re.finditer(r"`+", code)), default=0)
    fence = "`" * max(3, longest_run + 1)
    return [f"{fence}{lang}", code, fence]


class BlueprintGenerator:
    """
    Transforms extracted VerticalSlice models into developer-ready architectural blueprints,
    Mermaid call graphs, and structural documentation.
    """

    def generate_mermaid(self, vertical_slice: VerticalSlice) -> str:
        """
        Generates a valid Mermaid flowchart TD diagram from the slice call graph.
        """
        lines = ["flowchart TD"]

        # 1. Deduplicate and sort nodes deterministically by file, line start, and symbol ID
        symbol_map: dict[str, CodeSymbol] = {}
        for symbol in vertical_slice.symbols:
            symbol_map.setdefault(symbol.symbol_id, symbol)

        sorted_symbols = sorted(
            symbol_map.values(),
            key=lambda s: (s.file_path, s.line_start, s.symbol_id),
        )
        id_map = _build_mermaid_id_map(list(symbol_map.keys()))

        for symbol in sorted_symbols:
            node_id = id_map[symbol.symbol_id]
            label = _escape_mermaid_label(symbol.qualified_name)

            if symbol.kind == SymbolKind.ROUTE:
                # Stadium shape for HTTP Routes
                lines.append(f'    {node_id}(["🌐 Route: {label}"])')
            elif symbol.kind == SymbolKind.CLASS:
                # Hexagon / Distinct shape for Classes
                lines.append(f'    {node_id}{{"📦 Class: {label}"}}')
            elif symbol.kind == SymbolKind.METHOD:
                # Standard box for Methods
                lines.append(f'    {node_id}["⚙️ Method: {label}"]')
            else:
                # Standard box for standalone Functions
                lines.append(f'    {node_id}["⚡ Function: {label}"]')

        # 2. Define edges from call_graph
        valid_symbol_ids = set(symbol_map.keys())
        added_edges: set[tuple[str, str]] = set()

        for edge in vertical_slice.call_graph:
            caller_id = edge.caller_symbol_id
            callee_id = edge.resolved_symbol_id

            if callee_id and caller_id in valid_symbol_ids and callee_id in valid_symbol_ids:
                edge_tuple = (caller_id, callee_id)
                if edge_tuple not in added_edges:
                    caller_node = id_map[caller_id]
                    callee_node = id_map[callee_id]
                    lines.append(f"    {caller_node} --> {callee_node}")
                    added_edges.add(edge_tuple)

        # Style classes for clean readability
        lines.append("")
        lines.append("    classDef routeNode fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0369a1;")
        lines.append("    classDef classNode fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#92400e;")
        lines.append("    classDef default fill:#f8fafc,stroke:#64748b,stroke-width:1px,color:#334155;")

        for symbol in sorted_symbols:
            node_id = id_map[symbol.symbol_id]
            if symbol.kind == SymbolKind.ROUTE:
                lines.append(f"    class {node_id} routeNode;")
            elif symbol.kind == SymbolKind.CLASS:
                lines.append(f"    class {node_id} classNode;")

        return "\n".join(lines)

    def generate_markdown(self, vertical_slice: VerticalSlice) -> str:
        """
        Generates a full Markdown architectural blueprint document.
        """
        # Deduplicate symbols deterministically for clean rendering
        symbol_map: dict[str, CodeSymbol] = {}
        for symbol in vertical_slice.symbols:
            symbol_map.setdefault(symbol.symbol_id, symbol)
        sorted_symbols = sorted(
            symbol_map.values(),
            key=lambda s: (s.file_path, s.line_start, s.symbol_id),
        )

        lines = [
            f"# Feature Specification Blueprint: {vertical_slice.feature_name}",
            "",
            "> Architectural deconstruction and vertical slice extracted by **RepoWeave**.",
            "",
            "## 1. Executive Summary",
            "",
            f"- **Target Feature:** `{vertical_slice.feature_name}`",
            f"- **Total Extracted Symbols:** `{len(sorted_symbols)}`",
            f"- **Files Involved ({len(vertical_slice.files_involved)}):**",
        ]

        for file_path in vertical_slice.files_involved:
            lines.append(f"  - `{file_path}`")

        loc = (
            vertical_slice.total_lines_of_code
            if vertical_slice.total_lines_of_code is not None
            else vertical_slice.calculate_unique_source_lines()
        )
        lines.append(f"- **Covered Source Lines:** `{loc}` lines of production code")
        lines.append("")

        # 2. Entry Points
        if vertical_slice.entry_points:
            lines.append("## 2. Feature Entry Points")
            lines.append("")
            lines.append("| Entry Type | HTTP Method | Route / Coordinate | Source Location |")
            lines.append("| :--- | :--- | :--- | :--- |")
            for ep in vertical_slice.entry_points:
                entry_type = _escape_md_table_cell(ep.entry_type)
                method = _escape_md_table_cell(ep.http_method or "N/A")
                route = _escape_md_table_cell(ep.route_path or ep.symbol.qualified_name)
                loc_ref = f"`{_escape_md_table_cell(ep.symbol.file_path)}:{ep.symbol.line_start}`"
                lines.append(f"| `{entry_type}` | `{method}` | `{route}` | {loc_ref} |")
            lines.append("")

        # 3. Call Graph Architecture
        lines.append("## 3. Architecture & Dependency Flow")
        lines.append("")
        lines.append("```mermaid")
        lines.append(self.generate_mermaid(vertical_slice))
        lines.append("```")
        lines.append("")

        # 4. Symbol Catalog
        lines.append("## 4. Extracted Symbol Catalog")
        lines.append("")
        lines.append("| Symbol ID | Kind | Lines | Docstring |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for s in sorted_symbols:
            doc = (s.docstring or "").strip().split("\n")[0] if s.docstring else "-"
            doc = _escape_md_table_cell(doc)
            sym_id = _escape_md_table_cell(s.symbol_id)
            lines.append(f"| `{sym_id}` | `{s.kind.value}` | L{s.line_start}-L{s.line_end} | {doc} |")
        lines.append("")

        # 5. Clean Extracted Source Code
        lines.append("## 5. Extracted Source Code")
        lines.append("")
        symbols_by_file: dict[str, list[CodeSymbol]] = {}
        for s in sorted_symbols:
            symbols_by_file.setdefault(s.file_path, []).append(s)

        for file_path, syms in sorted(symbols_by_file.items()):
            lines.append(f"### File: `{file_path}`")
            lines.append("")
            for sym in syms:
                lines.append(f"#### `{sym.qualified_name}` (`{sym.kind.value}` - Lines {sym.line_start} to {sym.line_end})")
                lines.extend(_markdown_code_fence(sym.source_code, "python"))
                lines.append("")

        return "\n".join(lines)
