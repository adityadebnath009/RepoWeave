"""
test_blueprint.py - Targeted edge-case tests for app/slicing/blueprint.py.
Covers ID collision disambiguation, Mermaid label escaping, Markdown code-fence
safety, table pipe escaping, duplicate symbols, deterministic ordering, and branding.
"""
import re

from repoweave.schemas.slice import CodeSymbol, EntryPoint, FunctionCall, SymbolKind, VerticalSlice
from repoweave.slicing.blueprint import BlueprintGenerator, _build_mermaid_id_map


def _sym(
    file_path: str,
    qualified_name: str,
    kind: SymbolKind = SymbolKind.FUNCTION,
    line_start: int = 1,
    line_end: int = 5,
    source_code: str = "def f(): pass",
    docstring: str | None = None,
) -> CodeSymbol:
    name = qualified_name.split(".")[-1]
    return CodeSymbol(
        file_path=file_path,
        name=name,
        qualified_name=qualified_name,
        kind=kind,
        line_start=line_start,
        line_end=line_end,
        source_code=source_code,
        docstring=docstring,
    )


def test_mermaid_id_map_disambiguates_collisions_and_keeps_clean_ids():
    ids = [
        "app/a-b.py:foo",
        "app/a_b.py:foo",
        "app/unique.py:bar",
    ]
    id_map = _build_mermaid_id_map(ids)
    assert id_map["app/unique.py:bar"] == "app_unique_py_bar"
    assert id_map["app/a-b.py:foo"] != id_map["app/a_b.py:foo"]
    assert id_map["app/a-b.py:foo"].startswith("app_a_b_py_foo_")
    assert id_map["app/a_b.py:foo"].startswith("app_a_b_py_foo_")
    # Deterministic across repeated calls
    assert id_map == _build_mermaid_id_map(list(reversed(ids)))


def test_mermaid_colliding_nodes_and_edges_stay_distinct():
    s1 = _sym("app/a-b.py", "run", kind=SymbolKind.ROUTE)
    s2 = _sym("app/a_b.py", "run", kind=SymbolKind.FUNCTION)
    edge = FunctionCall(
        caller_symbol_id=s1.symbol_id,
        raw_callee="run()",
        resolved_symbol_id=s2.symbol_id,
        file_path=s1.file_path,
        line_number=2,
    )
    vslice = VerticalSlice(feature_name="Collision Test", symbols=[s1, s2], call_graph=[edge])
    mermaid = BlueprintGenerator().generate_mermaid(vslice)

    id_map = _build_mermaid_id_map([s1.symbol_id, s2.symbol_id])
    assert f'{id_map[s1.symbol_id]}(["🌐 Route: run"])' in mermaid
    assert f'{id_map[s2.symbol_id]}["⚡ Function: run"]' in mermaid
    assert f"{id_map[s1.symbol_id]} --> {id_map[s2.symbol_id]}" in mermaid
    assert f"class {id_map[s1.symbol_id]} routeNode;" in mermaid


def test_mermaid_escapes_quotes_and_newlines_preserving_generics():
    s1 = _sym("app/mod.py", 'Container<T> "quoted"\nline2')
    vslice = VerticalSlice(feature_name="Label Test", symbols=[s1])
    mermaid = BlueprintGenerator().generate_mermaid(vslice)

    assert 'Container<T> &quot;quoted&quot; line2' in mermaid
    # Only the outer quotes around the label should remain
    node_line = [ln for ln in mermaid.splitlines() if "app_mod_py_" in ln][0]
    assert node_line.count('"') == 2


def test_mermaid_deduplicates_duplicate_symbols_and_orders_classes_deterministically():
    s_route = _sym("z.py", "endpoint", kind=SymbolKind.ROUTE, line_start=1, line_end=2)
    s_class = _sym("a.py", "Model", kind=SymbolKind.CLASS, line_start=1, line_end=2)

    m1 = BlueprintGenerator().generate_mermaid(
        VerticalSlice(feature_name="Order", symbols=[s_route, s_class, s_route])
    )
    m2 = BlueprintGenerator().generate_mermaid(
        VerticalSlice(feature_name="Order", symbols=[s_class, s_route])
    )

    assert m1 == m2
    assert m1.count('z_py_endpoint(["🌐 Route: endpoint"])') == 1
    assert m1.count("class z_py_endpoint routeNode;") == 1
    assert m1.index("class a_py_Model classNode;") < m1.index("class z_py_endpoint routeNode;")


def test_markdown_branding_is_repoweave_and_deduplicates_symbol_count():
    s1 = _sym("a.py", "fn", line_start=1, line_end=3)
    vslice = VerticalSlice(feature_name="Auth", symbols=[s1, s1])
    md = BlueprintGenerator().generate_markdown(vslice)

    assert "**RepoWeave**" in md
    assert "FeatureForge" not in md
    assert "- **Total Extracted Symbols:** `1`" in md


def test_markdown_code_fence_handles_embedded_triple_backticks():
    code_with_fence = (
        'def docs():\n'
        '    """Example:\n'
        '    ```json\n'
        '    {"ok": true}\n'
        '    ```\n'
        '    """\n'
        '    return True'
    )
    s1 = _sym("a.py", "docs", line_start=1, line_end=7, source_code=code_with_fence)
    vslice = VerticalSlice(feature_name="Fences", symbols=[s1])
    md = BlueprintGenerator().generate_markdown(vslice)

    # Outer fence must be at least 4 backticks so inner ```json doesn't terminate it
    assert "````python\n" in md
    assert "\n````" in md
    assert re.search(r"````python\n.*```json.*````", md, re.DOTALL)


def test_markdown_escapes_pipes_in_entry_points_and_docstrings():
    s1 = _sym(
        "app/routes.py",
        "search|filter",
        kind=SymbolKind.ROUTE,
        line_start=1,
        line_end=3,
        docstring="Handles A | B\nSecond line",
    )
    ep = EntryPoint(
        symbol=s1,
        entry_type="http|route",
        route_path="/search|v2",
        http_method="GET|POST",
    )
    vslice = VerticalSlice(feature_name="Search", symbols=[s1], entry_points=[ep])
    md = BlueprintGenerator().generate_markdown(vslice)

    assert "| `http\\|route` | `GET\\|POST` | `/search\\|v2` | `app/routes.py:1` |" in md
    assert "| `app/routes.py:search\\|filter` | `route` | L1-L3 | Handles A \\| B |" in md


def test_markdown_preserves_explicit_zero_loc():
    vslice = VerticalSlice(feature_name="Empty", symbols=[], total_lines_of_code=0)
    md = BlueprintGenerator().generate_markdown(vslice)
    assert "- **Covered Source Lines:** `0` lines of production code" in md


def test_mermaid_empty_slice():
    vslice = VerticalSlice(feature_name="Empty", symbols=[], call_graph=[])
    mermaid = BlueprintGenerator().generate_mermaid(vslice)
    assert mermaid.startswith("flowchart TD")
    assert "-->" not in mermaid
    assert "classDef routeNode" in mermaid
