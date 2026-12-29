"""Tree-sitter multi-language AST parser with exact UTF-8 byte and line provenance."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

import tree_sitter as ts
import tree_sitter_go as ts_go
import tree_sitter_javascript as ts_js
import tree_sitter_python as ts_py
import tree_sitter_typescript as ts_ts

from repolens_api.indexing.languages import is_ast_supported


@dataclass(frozen=True, slots=True)
class ExtractedSymbol:
    """AST-extracted language declaration with exact byte and line provenance.

    `start_line` and `end_line` are 1-based inclusive.
    `start_byte` is 0-based inclusive UTF-8 byte offset; `end_byte` is 0-based exclusive.
    """

    name: str
    qualified_name: str
    symbol_type: str
    scope: str | None
    signature: str | None
    docstring: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    is_top_level: bool = True
    has_child_methods: bool = False
    body_start_byte: int | None = None
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ParsedAstResult:
    """Output of parsing a single source file."""

    language: str
    parse_status: str  # parsed_ast | partial_ast | parsed_fallback | failed
    parse_error: str | None
    symbols: list[ExtractedSymbol]
    imports: list[str]
    top_level_units: list[ExtractedSymbol]
    ast_tree: ts.Tree | None = None


@lru_cache(maxsize=8)
def _get_ts_language(language: str) -> ts.Language:
    if language == "python":
        return ts.Language(ts_py.language())
    if language == "javascript":
        return ts.Language(ts_js.language())
    if language == "typescript":
        return ts.Language(ts_ts.language_typescript())
    if language == "tsx":
        return ts.Language(ts_ts.language_tsx())
    if language == "go":
        return ts.Language(ts_go.language())
    raise ValueError(f"Unsupported AST language: {language}")


def compute_line_span(source_bytes: bytes, start_byte: int, end_byte: int) -> tuple[int, int]:
    """Compute 1-based inclusive (start_line, end_line) directly from UTF-8 byte offsets."""
    if not source_bytes:
        return 1, 1
    clamped_start = max(0, min(start_byte, len(source_bytes)))
    clamped_end = max(clamped_start, min(end_byte, len(source_bytes)))
    start_line = source_bytes[:clamped_start].count(b"\n") + 1
    if clamped_end == clamped_start:
        return start_line, start_line
    # If the slice ends right after a '\n', the last character belongs to the previous line.
    end_probe = (
        clamped_end - 1 if source_bytes[clamped_end - 1 : clamped_end] == b"\n" else clamped_end
    )
    end_line = source_bytes[:end_probe].count(b"\n") + 1
    return start_line, max(start_line, end_line)


def _node_text(source_bytes: bytes, node: ts.Node) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _clean_docstring(raw: str) -> str:
    text = raw.strip()
    for quote in ('"""', "'''"):
        if text.startswith(quote) and text.endswith(quote) and len(text) >= 6:
            return text[3:-3].strip()
    if text.startswith("/**") and text.endswith("*/"):
        lines = [line.strip().lstrip("*").strip() for line in text[3:-2].splitlines()]
        return "\n".join(line for line in lines if line).strip()
    if text.startswith("/*") and text.endswith("*/"):
        return text[2:-2].strip()
    if text.startswith("//"):
        lines = [line.strip().removeprefix("//").strip() for line in text.splitlines()]
        return "\n".join(lines).strip()
    return text


def _extract_leading_comment_docstring(
    source_bytes: bytes,
    target_node: ts.Node,
) -> str | None:
    """Collect adjacent leading comments (e.g. JSDoc or Go doc comments) preceding a node."""
    comments: list[str] = []
    sibling = target_node.prev_sibling
    expected_line = target_node.start_point.row
    while sibling is not None and sibling.type == "comment":
        sib_end_row = sibling.end_point.row
        if expected_line - sib_end_row > 1:
            break
        comments.append(_node_text(source_bytes, sibling))
        expected_line = sibling.start_point.row
        sibling = sibling.prev_sibling

    if not comments:
        return None
    comments.reverse()
    return _clean_docstring("\n".join(comments)) or None


def _normalize_signature(text: str) -> str:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    joined = " ".join(lines)
    return joined[:500]


def _python_docstring(source_bytes: bytes, body_node: ts.Node | None) -> str | None:
    if body_node is None:
        return None
    for child in body_node.named_children:
        if child.type == "expression_statement" and child.named_children:
            inner = child.named_children[0]
            if inner.type == "string":
                return _clean_docstring(_node_text(source_bytes, inner)) or None
        break
    return None


def _extract_python_symbols(
    source_bytes: bytes,
    root: ts.Node,
) -> tuple[list[ExtractedSymbol], list[str], list[ExtractedSymbol]]:
    symbols: list[ExtractedSymbol] = []
    imports: list[str] = []
    top_level_units: list[ExtractedSymbol] = []

    def _visit_block(
        container: ts.Node,
        *,
        scope_parts: tuple[str, ...],
        in_class: bool,
        top_level: bool,
    ) -> None:
        for child in container.named_children:
            if child.type in {"import_statement", "import_from_statement"}:
                if top_level:
                    imports.append(_node_text(source_bytes, child).strip())
                continue

            if child.type == "expression_statement" and top_level and child.named_children:
                expr = child.named_children[0]
                if expr.type == "assignment":
                    left = expr.child_by_field_name("left")
                    if left is not None and left.type == "identifier":
                        name = _node_text(source_bytes, left)
                        start_line, end_line = compute_line_span(
                            source_bytes, child.start_byte, child.end_byte
                        )
                        sym_type = "constant" if name.isupper() else "variable"
                        symbols.append(
                            ExtractedSymbol(
                                name=name,
                                qualified_name=name,
                                symbol_type=sym_type,
                                scope=None,
                                signature=_normalize_signature(_node_text(source_bytes, expr)),
                                docstring=None,
                                start_line=start_line,
                                end_line=end_line,
                                start_byte=child.start_byte,
                                end_byte=child.end_byte,
                                is_top_level=True,
                            )
                        )
                continue

            outer_node = child
            decl_node = child
            decorators: list[str] = []
            if child.type == "decorated_definition":
                for sub in child.named_children:
                    if sub.type == "decorator":
                        decorators.append(_node_text(source_bytes, sub).strip())
                    elif sub.type in {"function_definition", "class_definition"}:
                        decl_node = sub

            if decl_node.type == "function_definition":
                name_node = decl_node.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                is_async = any(
                    not sub.is_named and _node_text(source_bytes, sub) == "async"
                    for sub in decl_node.children
                )
                if in_class:
                    sym_type = "async_method" if is_async else "method"
                else:
                    sym_type = "async_function" if is_async else "function"

                body_node = decl_node.child_by_field_name("body")
                sig_end = body_node.start_byte if body_node else decl_node.end_byte
                sig_raw = source_bytes[decl_node.start_byte : sig_end].decode(
                    "utf-8", errors="replace"
                )
                signature = _normalize_signature(sig_raw.rstrip().rstrip(":"))
                docstring = _python_docstring(source_bytes, body_node)
                qname = ".".join((*scope_parts, name))
                scope = ".".join(scope_parts) if scope_parts else None
                start_line, end_line = compute_line_span(
                    source_bytes, outer_node.start_byte, outer_node.end_byte
                )
                sym = ExtractedSymbol(
                    name=name,
                    qualified_name=qname,
                    symbol_type=sym_type,
                    scope=scope,
                    signature=signature,
                    docstring=docstring,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=outer_node.start_byte,
                    end_byte=outer_node.end_byte,
                    is_top_level=top_level,
                    body_start_byte=body_node.start_byte if body_node else None,
                    metadata={"decorators": decorators, "is_async": is_async},
                )
                symbols.append(sym)
                if top_level:
                    top_level_units.append(sym)
                if body_node is not None:
                    _visit_block(
                        body_node,
                        scope_parts=(*scope_parts, name),
                        in_class=False,
                        top_level=False,
                    )

            elif decl_node.type == "class_definition":
                name_node = decl_node.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                body_node = decl_node.child_by_field_name("body")
                sig_end = body_node.start_byte if body_node else decl_node.end_byte
                sig_raw = source_bytes[decl_node.start_byte : sig_end].decode(
                    "utf-8", errors="replace"
                )
                signature = _normalize_signature(sig_raw.rstrip().rstrip(":"))
                docstring = _python_docstring(source_bytes, body_node)
                qname = ".".join((*scope_parts, name))
                scope = ".".join(scope_parts) if scope_parts else None
                start_line, end_line = compute_line_span(
                    source_bytes, outer_node.start_byte, outer_node.end_byte
                )
                before_count = len(symbols)
                if body_node is not None:
                    _visit_block(
                        body_node,
                        scope_parts=(*scope_parts, name),
                        in_class=True,
                        top_level=False,
                    )
                has_methods = len(symbols) > before_count
                sym = ExtractedSymbol(
                    name=name,
                    qualified_name=qname,
                    symbol_type="class",
                    scope=scope,
                    signature=signature,
                    docstring=docstring,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=outer_node.start_byte,
                    end_byte=outer_node.end_byte,
                    is_top_level=top_level,
                    has_child_methods=has_methods,
                    body_start_byte=body_node.start_byte if body_node else None,
                    metadata={"decorators": decorators},
                )
                symbols.insert(before_count, sym)
                if top_level:
                    top_level_units.append(sym)

    _visit_block(root, scope_parts=(), in_class=False, top_level=True)
    return symbols, imports, top_level_units


def _js_ts_is_async(source_bytes: bytes, node: ts.Node) -> bool:
    for child in node.children:
        if not child.is_named and _node_text(source_bytes, child) == "async":
            return True
    return False


def _extract_js_ts_symbols(
    source_bytes: bytes,
    root: ts.Node,
) -> tuple[list[ExtractedSymbol], list[str], list[ExtractedSymbol]]:
    symbols: list[ExtractedSymbol] = []
    imports: list[str] = []
    top_level_units: list[ExtractedSymbol] = []

    def _visit_statements(
        container: ts.Node,
        *,
        scope_parts: tuple[str, ...],
        in_class: bool,
        top_level: bool,
    ) -> None:
        for child in container.named_children:
            if child.type == "import_statement":
                if top_level:
                    imports.append(_node_text(source_bytes, child).strip())
                continue

            outer_node = child
            decl_node = child
            is_exported = False
            if child.type == "export_statement":
                is_exported = True
                decl_child = child.child_by_field_name("declaration")
                if decl_child is not None:
                    decl_node = decl_child
                elif child.named_children:
                    # Handle `export default function ...` or `export default class ...`
                    for sub in child.named_children:
                        if sub.type in {
                            "function_declaration",
                            "generator_function_declaration",
                            "class_declaration",
                            "abstract_class_declaration",
                            "interface_declaration",
                            "type_alias_declaration",
                            "enum_declaration",
                            "lexical_declaration",
                        }:
                            decl_node = sub
                            break

            if decl_node.type in {"function_declaration", "generator_function_declaration"}:
                name_node = decl_node.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                is_async = _js_ts_is_async(source_bytes, decl_node)
                sym_type = "async_function" if is_async else "function"
                body_node = decl_node.child_by_field_name("body")
                sig_end = body_node.start_byte if body_node else decl_node.end_byte
                signature = _normalize_signature(
                    source_bytes[decl_node.start_byte : sig_end].decode("utf-8", errors="replace")
                )
                docstring = _extract_leading_comment_docstring(source_bytes, outer_node)
                qname = ".".join((*scope_parts, name))
                scope = ".".join(scope_parts) if scope_parts else None
                start_line, end_line = compute_line_span(
                    source_bytes, outer_node.start_byte, outer_node.end_byte
                )
                sym = ExtractedSymbol(
                    name=name,
                    qualified_name=qname,
                    symbol_type=sym_type,
                    scope=scope,
                    signature=signature,
                    docstring=docstring,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=outer_node.start_byte,
                    end_byte=outer_node.end_byte,
                    is_top_level=top_level,
                    body_start_byte=body_node.start_byte if body_node else None,
                    metadata={"exported": is_exported, "is_async": is_async},
                )
                symbols.append(sym)
                if top_level:
                    top_level_units.append(sym)
                if body_node is not None:
                    _visit_statements(
                        body_node,
                        scope_parts=(*scope_parts, name),
                        in_class=False,
                        top_level=False,
                    )

            elif decl_node.type in {"class_declaration", "abstract_class_declaration"}:
                name_node = decl_node.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                body_node = decl_node.child_by_field_name("body")
                sig_end = body_node.start_byte if body_node else decl_node.end_byte
                signature = _normalize_signature(
                    source_bytes[decl_node.start_byte : sig_end].decode("utf-8", errors="replace")
                )
                docstring = _extract_leading_comment_docstring(source_bytes, outer_node)
                qname = ".".join((*scope_parts, name))
                scope = ".".join(scope_parts) if scope_parts else None
                start_line, end_line = compute_line_span(
                    source_bytes, outer_node.start_byte, outer_node.end_byte
                )
                before_count = len(symbols)
                if body_node is not None:
                    _visit_statements(
                        body_node,
                        scope_parts=(*scope_parts, name),
                        in_class=True,
                        top_level=False,
                    )
                has_methods = len(symbols) > before_count
                sym = ExtractedSymbol(
                    name=name,
                    qualified_name=qname,
                    symbol_type="class",
                    scope=scope,
                    signature=signature,
                    docstring=docstring,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=outer_node.start_byte,
                    end_byte=outer_node.end_byte,
                    is_top_level=top_level,
                    has_child_methods=has_methods,
                    body_start_byte=body_node.start_byte if body_node else None,
                    metadata={"exported": is_exported},
                )
                symbols.insert(before_count, sym)
                if top_level:
                    top_level_units.append(sym)

            elif decl_node.type == "method_definition" and in_class:
                name_node = decl_node.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                is_async = _js_ts_is_async(source_bytes, decl_node)
                sym_type = "async_method" if is_async else "method"
                body_node = decl_node.child_by_field_name("body")
                sig_end = body_node.start_byte if body_node else decl_node.end_byte
                signature = _normalize_signature(
                    source_bytes[decl_node.start_byte : sig_end].decode("utf-8", errors="replace")
                )
                docstring = _extract_leading_comment_docstring(source_bytes, outer_node)
                qname = ".".join((*scope_parts, name))
                scope = ".".join(scope_parts) if scope_parts else None
                start_line, end_line = compute_line_span(
                    source_bytes, outer_node.start_byte, outer_node.end_byte
                )
                sym = ExtractedSymbol(
                    name=name,
                    qualified_name=qname,
                    symbol_type=sym_type,
                    scope=scope,
                    signature=signature,
                    docstring=docstring,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=outer_node.start_byte,
                    end_byte=outer_node.end_byte,
                    is_top_level=False,
                    body_start_byte=body_node.start_byte if body_node else None,
                    metadata={"is_async": is_async},
                )
                symbols.append(sym)
                if body_node is not None:
                    _visit_statements(
                        body_node,
                        scope_parts=(*scope_parts, name),
                        in_class=False,
                        top_level=False,
                    )

            elif decl_node.type in {
                "interface_declaration",
                "type_alias_declaration",
                "enum_declaration",
            }:
                name_node = decl_node.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                type_map = {
                    "interface_declaration": "interface",
                    "type_alias_declaration": "type_alias",
                    "enum_declaration": "enum",
                }
                body_node = decl_node.child_by_field_name("body")
                sig_end = body_node.start_byte if body_node else decl_node.end_byte
                signature = _normalize_signature(
                    source_bytes[decl_node.start_byte : sig_end].decode("utf-8", errors="replace")
                )
                docstring = _extract_leading_comment_docstring(source_bytes, outer_node)
                qname = ".".join((*scope_parts, name))
                scope = ".".join(scope_parts) if scope_parts else None
                start_line, end_line = compute_line_span(
                    source_bytes, outer_node.start_byte, outer_node.end_byte
                )
                sym = ExtractedSymbol(
                    name=name,
                    qualified_name=qname,
                    symbol_type=type_map[decl_node.type],
                    scope=scope,
                    signature=signature,
                    docstring=docstring,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=outer_node.start_byte,
                    end_byte=outer_node.end_byte,
                    is_top_level=top_level,
                    metadata={"exported": is_exported},
                )
                symbols.append(sym)
                if top_level:
                    top_level_units.append(sym)

            elif decl_node.type in {"lexical_declaration", "variable_declaration"}:
                for declarator in decl_node.named_children:
                    if declarator.type != "variable_declarator":
                        continue
                    name_node = declarator.child_by_field_name("name")
                    value_node = declarator.child_by_field_name("value")
                    if name_node is None or value_node is None:
                        continue
                    if value_node.type in {"arrow_function", "function_expression"}:
                        name = _node_text(source_bytes, name_node)
                        is_async = _js_ts_is_async(source_bytes, value_node)
                        sym_type = "async_function" if is_async else "function"
                        body_node = value_node.child_by_field_name("body")
                        sig_end = body_node.start_byte if body_node else value_node.end_byte
                        signature = _normalize_signature(
                            source_bytes[decl_node.start_byte : sig_end].decode(
                                "utf-8", errors="replace"
                            )
                        )
                        docstring = _extract_leading_comment_docstring(source_bytes, outer_node)
                        qname = ".".join((*scope_parts, name))
                        scope = ".".join(scope_parts) if scope_parts else None
                        start_line, end_line = compute_line_span(
                            source_bytes, outer_node.start_byte, outer_node.end_byte
                        )
                        sym = ExtractedSymbol(
                            name=name,
                            qualified_name=qname,
                            symbol_type=sym_type,
                            scope=scope,
                            signature=signature,
                            docstring=docstring,
                            start_line=start_line,
                            end_line=end_line,
                            start_byte=outer_node.start_byte,
                            end_byte=outer_node.end_byte,
                            is_top_level=top_level,
                            body_start_byte=body_node.start_byte if body_node else None,
                            metadata={"exported": is_exported, "is_async": is_async},
                        )
                        symbols.append(sym)
                        if top_level:
                            top_level_units.append(sym)
                        if body_node is not None:
                            _visit_statements(
                                body_node,
                                scope_parts=(*scope_parts, name),
                                in_class=False,
                                top_level=False,
                            )

    _visit_statements(root, scope_parts=(), in_class=False, top_level=True)
    return symbols, imports, top_level_units


def _extract_go_receiver_type(source_bytes: bytes, receiver_node: ts.Node | None) -> str | None:
    if receiver_node is None:
        return None
    raw = _node_text(source_bytes, receiver_node).strip()
    if raw.startswith("(") and raw.endswith(")"):
        inner = raw[1:-1].strip()
        parts = inner.split()
        type_part = parts[-1] if parts else inner
        return type_part.lstrip("*") or None
    return None


def _extract_go_symbols(
    source_bytes: bytes,
    root: ts.Node,
) -> tuple[list[ExtractedSymbol], list[str], list[ExtractedSymbol]]:
    symbols: list[ExtractedSymbol] = []
    imports: list[str] = []
    top_level_units: list[ExtractedSymbol] = []

    for child in root.named_children:
        if child.type == "import_declaration":
            imports.append(_node_text(source_bytes, child).strip())
            continue

        if child.type == "function_declaration":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            name = _node_text(source_bytes, name_node)
            body_node = child.child_by_field_name("body")
            sig_end = body_node.start_byte if body_node else child.end_byte
            signature = _normalize_signature(
                source_bytes[child.start_byte : sig_end].decode("utf-8", errors="replace")
            )
            docstring = _extract_leading_comment_docstring(source_bytes, child)
            start_line, end_line = compute_line_span(source_bytes, child.start_byte, child.end_byte)
            sym = ExtractedSymbol(
                name=name,
                qualified_name=name,
                symbol_type="function",
                scope=None,
                signature=signature,
                docstring=docstring,
                start_line=start_line,
                end_line=end_line,
                start_byte=child.start_byte,
                end_byte=child.end_byte,
                is_top_level=True,
                body_start_byte=body_node.start_byte if body_node else None,
            )
            symbols.append(sym)
            top_level_units.append(sym)

        elif child.type == "method_declaration":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            name = _node_text(source_bytes, name_node)
            receiver_node = child.child_by_field_name("receiver")
            receiver_type = _extract_go_receiver_type(source_bytes, receiver_node)
            qname = f"{receiver_type}.{name}" if receiver_type else name
            body_node = child.child_by_field_name("body")
            sig_end = body_node.start_byte if body_node else child.end_byte
            signature = _normalize_signature(
                source_bytes[child.start_byte : sig_end].decode("utf-8", errors="replace")
            )
            docstring = _extract_leading_comment_docstring(source_bytes, child)
            start_line, end_line = compute_line_span(source_bytes, child.start_byte, child.end_byte)
            sym = ExtractedSymbol(
                name=name,
                qualified_name=qname,
                symbol_type="method",
                scope=receiver_type,
                signature=signature,
                docstring=docstring,
                start_line=start_line,
                end_line=end_line,
                start_byte=child.start_byte,
                end_byte=child.end_byte,
                is_top_level=True,
                body_start_byte=body_node.start_byte if body_node else None,
            )
            symbols.append(sym)
            top_level_units.append(sym)

        elif child.type == "type_declaration":
            docstring = _extract_leading_comment_docstring(source_bytes, child)
            for spec in child.named_children:
                if spec.type != "type_spec":
                    continue
                name_node = spec.child_by_field_name("name")
                type_node = spec.child_by_field_name("type")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                sym_type = "type_alias"
                if type_node is not None:
                    if type_node.type == "struct_type":
                        sym_type = "struct"
                    elif type_node.type == "interface_type":
                        sym_type = "interface"
                start_line, end_line = compute_line_span(
                    source_bytes, child.start_byte, child.end_byte
                )
                sym = ExtractedSymbol(
                    name=name,
                    qualified_name=name,
                    symbol_type=sym_type,
                    scope=None,
                    signature=_normalize_signature(_node_text(source_bytes, spec).splitlines()[0]),
                    docstring=docstring,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=child.start_byte,
                    end_byte=child.end_byte,
                    is_top_level=True,
                )
                symbols.append(sym)
                top_level_units.append(sym)

        elif child.type in {"const_declaration", "var_declaration"}:
            sym_type = "constant" if child.type == "const_declaration" else "variable"
            spec_type = "const_spec" if child.type == "const_declaration" else "var_spec"
            for spec in child.named_children:
                if spec.type != spec_type:
                    continue
                name_node = spec.child_by_field_name("name")
                if name_node is None:
                    continue
                name = _node_text(source_bytes, name_node)
                start_line, end_line = compute_line_span(
                    source_bytes, spec.start_byte, spec.end_byte
                )
                symbols.append(
                    ExtractedSymbol(
                        name=name,
                        qualified_name=name,
                        symbol_type=sym_type,
                        scope=None,
                        signature=_normalize_signature(_node_text(source_bytes, spec)),
                        docstring=None,
                        start_line=start_line,
                        end_line=end_line,
                        start_byte=spec.start_byte,
                        end_byte=spec.end_byte,
                        is_top_level=True,
                    )
                )

    return symbols, imports, top_level_units


def parse_source_bytes(source_bytes: bytes, *, language: str) -> ParsedAstResult:
    """Parse source_bytes with Tree-sitter for supported languages, or signal fallback."""
    if not is_ast_supported(language):
        return ParsedAstResult(
            language=language,
            parse_status="parsed_fallback",
            parse_error=None,
            symbols=[],
            imports=[],
            top_level_units=[],
            ast_tree=None,
        )

    ts_lang = _get_ts_language(language)
    parser = ts.Parser(ts_lang)
    tree = parser.parse(source_bytes)
    root = tree.root_node

    if language == "python":
        symbols, imports, top_level_units = _extract_python_symbols(source_bytes, root)
    elif language in {"javascript", "typescript", "tsx"}:
        symbols, imports, top_level_units = _extract_js_ts_symbols(source_bytes, root)
    elif language == "go":
        symbols, imports, top_level_units = _extract_go_symbols(source_bytes, root)
    else:
        return ParsedAstResult(
            language=language,
            parse_status="parsed_fallback",
            parse_error=None,
            symbols=[],
            imports=[],
            top_level_units=[],
            ast_tree=None,
        )

    has_error = bool(root.has_error)
    parse_status = "partial_ast" if has_error else "parsed_ast"
    parse_error = (
        "Tree-sitter reported syntax errors; extracted valid AST regions." if has_error else None
    )

    return ParsedAstResult(
        language=language,
        parse_status=parse_status,
        parse_error=parse_error,
        symbols=symbols,
        imports=imports,
        top_level_units=top_level_units,
        ast_tree=tree,
    )
