"""Tree-sitter AST dependency hint extraction for Python, JS/TS/TSX, and Go."""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast

import tree_sitter as ts

from repolens_api.graph.models import EdgeType, RawDependencyHint
from repolens_api.indexing.parser import ExtractedSymbol, ParsedAstResult, compute_line_span

DEPENDENCY_EXTRACTOR_VERSION = "graph-hints-v2"

_PY_BUILTINS: frozenset[str] = frozenset(dir(builtins)) | {
    "self",
    "cls",
    "super",
}
_JS_BUILTINS: frozenset[str] = frozenset(
    {
        "Array",
        "Boolean",
        "Date",
        "Error",
        "Function",
        "JSON",
        "Map",
        "Math",
        "Number",
        "Object",
        "Promise",
        "RegExp",
        "Set",
        "String",
        "Symbol",
        "TypeError",
        "ValueError",
        "console",
        "decodeURIComponent",
        "encodeURIComponent",
        "fetch",
        "isFinite",
        "isNaN",
        "parseFloat",
        "parseInt",
        "setImmediate",
        "setInterval",
        "setTimeout",
        "clearInterval",
        "clearTimeout",
        "require",
        "super",
    }
)
_GO_BUILTINS: frozenset[str] = frozenset(
    {
        "append",
        "cap",
        "clear",
        "close",
        "complex",
        "copy",
        "delete",
        "imag",
        "len",
        "make",
        "max",
        "min",
        "new",
        "panic",
        "print",
        "println",
        "real",
        "recover",
    }
)


@dataclass(frozen=True, slots=True)
class ImportBinding:
    """Maps a local identifier in a file to its imported module and optional symbol."""

    local_name: str
    module_specifier: str
    imported_symbol: str | None
    is_namespace: bool
    is_relative: bool = False
    relative_level: int = 0


@dataclass(frozen=True, slots=True)
class FileDependencyHints:
    """All AST dependency hints and local import bindings extracted from one file."""

    file_path: str
    language: str
    bindings: dict[str, ImportBinding] = field(default_factory=dict)
    hints: list[RawDependencyHint] = field(default_factory=list)
    go_receivers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize per-file AST hints to JSON-safe dictionary for incremental reuse."""
        return {
            "file_path": self.file_path,
            "language": self.language,
            "bindings": {
                k: {
                    "local_name": b.local_name,
                    "module_specifier": b.module_specifier,
                    "imported_symbol": b.imported_symbol,
                    "is_namespace": b.is_namespace,
                    "is_relative": b.is_relative,
                    "relative_level": b.relative_level,
                }
                for k, b in self.bindings.items()
            },
            "hints": [
                {
                    "edge_type": h.edge_type,
                    "source_file_path": h.source_file_path,
                    "source_language": h.source_language,
                    "source_symbol_qname": h.source_symbol_qname,
                    "target_identifier": h.target_identifier,
                    "module_specifier": h.module_specifier,
                    "member_name": h.member_name,
                    "source_start_line": h.source_start_line,
                    "source_end_line": h.source_end_line,
                    "evidence_excerpt": h.evidence_excerpt,
                    "metadata": dict(h.metadata),
                }
                for h in self.hints
            ],
            "go_receivers": dict(self.go_receivers),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FileDependencyHints:
        """Deserialize persisted per-file AST dependency hints."""
        raw_bindings = data.get("bindings") or {}
        bindings: dict[str, ImportBinding] = {}
        if isinstance(raw_bindings, Mapping):
            for k, b in raw_bindings.items():
                if not isinstance(b, Mapping):
                    continue
                bindings[str(k)] = ImportBinding(
                    local_name=str(b["local_name"]),
                    module_specifier=str(b["module_specifier"]),
                    imported_symbol=(
                        str(b["imported_symbol"]) if b.get("imported_symbol") is not None else None
                    ),
                    is_namespace=bool(b.get("is_namespace", False)),
                    is_relative=bool(b.get("is_relative", False)),
                    relative_level=int(b.get("relative_level", 0)),
                )
        raw_hints = data.get("hints") or []
        hints: list[RawDependencyHint] = []
        if isinstance(raw_hints, list):
            for h in raw_hints:
                if not isinstance(h, Mapping):
                    continue
                hints.append(
                    RawDependencyHint(
                        edge_type=cast(EdgeType, str(h["edge_type"])),
                        source_file_path=str(h["source_file_path"]),
                        source_language=str(h["source_language"]),
                        source_symbol_qname=(
                            str(h["source_symbol_qname"])
                            if h.get("source_symbol_qname") is not None
                            else None
                        ),
                        target_identifier=str(h["target_identifier"]),
                        module_specifier=(
                            str(h["module_specifier"])
                            if h.get("module_specifier") is not None
                            else None
                        ),
                        member_name=(
                            str(h["member_name"]) if h.get("member_name") is not None else None
                        ),
                        source_start_line=int(h.get("source_start_line", 1)),
                        source_end_line=int(h.get("source_end_line", 1)),
                        evidence_excerpt=(
                            str(h["evidence_excerpt"])
                            if h.get("evidence_excerpt") is not None
                            else None
                        ),
                        metadata=dict(h.get("metadata") or {}),
                    )
                )
        raw_recvs = data.get("go_receivers") or {}
        go_receivers = (
            {str(k): str(v) for k, v in raw_recvs.items()} if isinstance(raw_recvs, Mapping) else {}
        )
        return cls(
            file_path=str(data.get("file_path", "")),
            language=str(data.get("language", "")),
            bindings=bindings,
            hints=hints,
            go_receivers=go_receivers,
        )


def _node_text(source_bytes: bytes, node: ts.Node) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _excerpt(source_bytes: bytes, node: ts.Node, max_len: int = 240) -> str:
    text = (
        _node_text(source_bytes, node).strip().splitlines()[0]
        if node.end_byte > node.start_byte
        else ""
    )
    return text[:max_len]


def _find_enclosing_symbol(
    symbols: list[ExtractedSymbol],
    start_byte: int,
    end_byte: int,
) -> ExtractedSymbol | None:
    best: ExtractedSymbol | None = None
    best_span = 10**12
    for sym in symbols:
        if sym.symbol_type in {"variable", "constant"}:
            continue
        if sym.start_byte <= start_byte and end_byte <= sym.end_byte:
            span = sym.end_byte - sym.start_byte
            if span < best_span:
                best = sym
                best_span = span
    return best


def _extract_python_hints(
    file_path: str,
    source_bytes: bytes,
    parsed: ParsedAstResult,
) -> FileDependencyHints:
    if parsed.ast_tree is None:
        return FileDependencyHints(file_path=file_path, language="python")

    root = parsed.ast_tree.root_node
    bindings: dict[str, ImportBinding] = {}
    hints: list[RawDependencyHint] = []

    def _walk(node: ts.Node) -> None:
        if node.type == "import_statement":
            sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
            exc = _excerpt(source_bytes, node)
            for child in node.named_children:
                mod_name: str | None = None
                alias_name: str | None = None
                if child.type == "dotted_name":
                    mod_name = _node_text(source_bytes, child).strip()
                    alias_name = mod_name.split(".")[0]
                elif child.type == "aliased_import":
                    name_n = child.child_by_field_name("name")
                    alias_n = child.child_by_field_name("alias")
                    if name_n is not None:
                        mod_name = _node_text(source_bytes, name_n).strip()
                    if alias_n is not None:
                        alias_name = _node_text(source_bytes, alias_n).strip()
                    elif mod_name:
                        alias_name = mod_name.split(".")[0]
                if mod_name:
                    if alias_name:
                        bindings[alias_name] = ImportBinding(
                            local_name=alias_name,
                            module_specifier=mod_name,
                            imported_symbol=None,
                            is_namespace=True,
                        )
                    hints.append(
                        RawDependencyHint(
                            edge_type="imports",
                            source_file_path=file_path,
                            source_language="python",
                            source_symbol_qname=None,
                            target_identifier=mod_name,
                            module_specifier=mod_name,
                            member_name=None,
                            source_start_line=sl,
                            source_end_line=el,
                            evidence_excerpt=exc,
                        )
                    )
            return

        if node.type == "import_from_statement":
            sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
            exc = _excerpt(source_bytes, node)
            mod_node = node.child_by_field_name("module_name")
            raw_mod = _node_text(source_bytes, mod_node).strip() if mod_node is not None else ""
            dots = 0
            while raw_mod.startswith("."):
                dots += 1
                raw_mod = raw_mod[1:]
            mod_spec = ("." * dots) + raw_mod
            imported_items: list[tuple[str, str]] = []
            passed_import_kw = False
            for ch in node.children:
                if not ch.is_named and _node_text(source_bytes, ch) == "import":
                    passed_import_kw = True
                    continue
                if not passed_import_kw:
                    continue
                if ch.type == "dotted_name":
                    sym_n = _node_text(source_bytes, ch).strip()
                    imported_items.append((sym_n, sym_n))
                elif ch.type == "aliased_import":
                    n_node = ch.child_by_field_name("name")
                    a_node = ch.child_by_field_name("alias")
                    if n_node is not None:
                        orig = _node_text(source_bytes, n_node).strip()
                        alias = _node_text(source_bytes, a_node).strip() if a_node else orig
                        imported_items.append((orig, alias))

            if mod_spec:
                for orig, alias in imported_items or [("", "")]:
                    if orig:
                        bindings[alias] = ImportBinding(
                            local_name=alias,
                            module_specifier=mod_spec,
                            imported_symbol=orig,
                            is_namespace=False,
                            is_relative=dots > 0,
                            relative_level=dots,
                        )
                    target_id = (
                        (f"{mod_spec}{orig}" if mod_spec.endswith(".") else f"{mod_spec}.{orig}")
                        if orig
                        else mod_spec
                    )
                    hints.append(
                        RawDependencyHint(
                            edge_type="imports",
                            source_file_path=file_path,
                            source_language="python",
                            source_symbol_qname=None,
                            target_identifier=target_id,
                            module_specifier=mod_spec,
                            member_name=orig or None,
                            source_start_line=sl,
                            source_end_line=el,
                            evidence_excerpt=exc,
                            metadata={"relative_level": dots},
                        )
                    )
            return

        if node.type == "class_definition":
            name_node = node.child_by_field_name("name")
            super_node = node.child_by_field_name("superclasses")
            if name_node is not None and super_node is not None:
                enclosing = _find_enclosing_symbol(parsed.symbols, node.start_byte, node.end_byte)
                cls_qname = (
                    enclosing.qualified_name
                    if enclosing is not None
                    else _node_text(source_bytes, name_node).strip()
                )
                sl, el = compute_line_span(source_bytes, node.start_byte, super_node.end_byte)
                exc = _excerpt(source_bytes, node)
                for arg in super_node.named_children:
                    base_target = arg
                    if arg.type == "subscript":
                        val = arg.child_by_field_name("value")
                        if val is not None:
                            base_target = val
                    if base_target.type in {"identifier", "attribute"}:
                        base_name = _node_text(source_bytes, base_target).strip()
                        if base_name in {"object", "Exception"}:
                            continue
                        is_iface = (
                            base_name.endswith("Protocol")
                            or base_name
                            in {
                                "Protocol",
                                "ABC",
                            }
                            or base_name.endswith(".Protocol")
                            or base_name.endswith(".ABC")
                        )
                        base_mod = base_name.rsplit(".", 1)[0] if "." in base_name else None
                        hints.append(
                            RawDependencyHint(
                                edge_type="implements" if is_iface else "inherits",
                                source_file_path=file_path,
                                source_language="python",
                                source_symbol_qname=cls_qname,
                                target_identifier=base_name,
                                module_specifier=base_mod,
                                member_name=base_name.split(".")[-1],
                                source_start_line=sl,
                                source_end_line=el,
                                evidence_excerpt=exc,
                            )
                        )

        if node.type == "call":
            func_node = node.child_by_field_name("function")
            if func_node is not None:
                enclosing = _find_enclosing_symbol(parsed.symbols, node.start_byte, node.end_byte)
                src_qname = enclosing.qualified_name if enclosing is not None else None
                sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                exc = _excerpt(source_bytes, node)
                if func_node.type == "identifier":
                    fn_name = _node_text(source_bytes, func_node).strip()
                    if fn_name and fn_name not in _PY_BUILTINS:
                        hints.append(
                            RawDependencyHint(
                                edge_type="calls",
                                source_file_path=file_path,
                                source_language="python",
                                source_symbol_qname=src_qname,
                                target_identifier=fn_name,
                                module_specifier=None,
                                member_name=fn_name,
                                source_start_line=sl,
                                source_end_line=el,
                                evidence_excerpt=exc,
                            )
                        )
                elif func_node.type == "attribute":
                    obj_n = func_node.child_by_field_name("object")
                    attr_n = func_node.child_by_field_name("attribute")
                    if obj_n is not None and attr_n is not None:
                        obj_txt = _node_text(source_bytes, obj_n).strip()
                        attr_txt = _node_text(source_bytes, attr_n).strip()
                        if (
                            obj_txt
                            and attr_txt
                            and len(obj_txt) <= 120
                            and "\n" not in obj_txt
                            and "(" not in obj_txt
                            and not attr_txt.startswith("__")
                        ):
                            hints.append(
                                RawDependencyHint(
                                    edge_type="calls",
                                    source_file_path=file_path,
                                    source_language="python",
                                    source_symbol_qname=src_qname,
                                    target_identifier=f"{obj_txt}.{attr_txt}",
                                    module_specifier=obj_txt,
                                    member_name=attr_txt,
                                    source_start_line=sl,
                                    source_end_line=el,
                                    evidence_excerpt=exc,
                                )
                            )

        for ch in node.children:
            _walk(ch)

    _walk(root)
    return FileDependencyHints(
        file_path=file_path,
        language="python",
        bindings=bindings,
        hints=hints,
    )


def _strip_quotes(raw: str) -> str:
    txt = raw.strip()
    if len(txt) >= 2 and txt[0] in {"'", '"', "`"} and txt[-1] == txt[0]:
        return txt[1:-1]
    return txt


def _extract_js_ts_hints(
    file_path: str,
    source_bytes: bytes,
    parsed: ParsedAstResult,
) -> FileDependencyHints:
    if parsed.ast_tree is None:
        return FileDependencyHints(file_path=file_path, language=parsed.language)

    root = parsed.ast_tree.root_node
    bindings: dict[str, ImportBinding] = {}
    hints: list[RawDependencyHint] = []

    def _record_import_clause(clause: ts.Node, mod_spec: str) -> None:
        is_rel = mod_spec.startswith(".")
        for sub in clause.named_children:
            if sub.type == "identifier":
                local = _node_text(source_bytes, sub).strip()
                bindings[local] = ImportBinding(
                    local_name=local,
                    module_specifier=mod_spec,
                    imported_symbol="default",
                    is_namespace=False,
                    is_relative=is_rel,
                )
            elif sub.type == "namespace_import":
                for id_n in sub.named_children:
                    if id_n.type == "identifier":
                        local = _node_text(source_bytes, id_n).strip()
                        bindings[local] = ImportBinding(
                            local_name=local,
                            module_specifier=mod_spec,
                            imported_symbol=None,
                            is_namespace=True,
                            is_relative=is_rel,
                        )
            elif sub.type == "named_imports":
                for spec in sub.named_children:
                    if spec.type != "import_specifier":
                        continue
                    name_n = spec.child_by_field_name("name")
                    alias_n = spec.child_by_field_name("alias")
                    if name_n is not None:
                        orig = _node_text(source_bytes, name_n).strip()
                        local = _node_text(source_bytes, alias_n).strip() if alias_n else orig
                        bindings[local] = ImportBinding(
                            local_name=local,
                            module_specifier=mod_spec,
                            imported_symbol=orig,
                            is_namespace=False,
                            is_relative=is_rel,
                        )

    def _walk(node: ts.Node) -> None:
        if node.type == "import_statement":
            src_node = node.child_by_field_name("source")
            if src_node is not None:
                mod_spec = _strip_quotes(_node_text(source_bytes, src_node))
                if mod_spec:
                    sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                    exc = _excerpt(source_bytes, node)
                    for ch in node.named_children:
                        if ch.type == "import_clause":
                            _record_import_clause(ch, mod_spec)
                    hints.append(
                        RawDependencyHint(
                            edge_type="imports",
                            source_file_path=file_path,
                            source_language=parsed.language,
                            source_symbol_qname=None,
                            target_identifier=mod_spec,
                            module_specifier=mod_spec,
                            member_name=None,
                            source_start_line=sl,
                            source_end_line=el,
                            evidence_excerpt=exc,
                        )
                    )
            return

        if node.type == "export_statement":
            src_node = node.child_by_field_name("source")
            if src_node is not None:
                mod_spec = _strip_quotes(_node_text(source_bytes, src_node))
                if mod_spec:
                    sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                    hints.append(
                        RawDependencyHint(
                            edge_type="imports",
                            source_file_path=file_path,
                            source_language=parsed.language,
                            source_symbol_qname=None,
                            target_identifier=mod_spec,
                            module_specifier=mod_spec,
                            member_name=None,
                            source_start_line=sl,
                            source_end_line=el,
                            evidence_excerpt=_excerpt(source_bytes, node),
                            metadata={"reexport": True},
                        )
                    )

        if node.type in {
            "class_declaration",
            "abstract_class_declaration",
            "interface_declaration",
        }:
            name_n = node.child_by_field_name("name")
            if name_n is not None:
                enclosing = _find_enclosing_symbol(parsed.symbols, node.start_byte, node.end_byte)
                cls_qname = (
                    enclosing.qualified_name
                    if enclosing is not None
                    else _node_text(source_bytes, name_n).strip()
                )
                sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                exc = _excerpt(source_bytes, node)
                for ch in node.named_children:
                    if ch.type == "class_heritage":
                        for clause in ch.named_children:
                            if clause.type == "extends_clause":
                                for target in clause.named_children:
                                    t_txt = _node_text(source_bytes, target).strip().split("<")[0]
                                    if t_txt:
                                        base_mod = t_txt.rsplit(".", 1)[0] if "." in t_txt else None
                                        hints.append(
                                            RawDependencyHint(
                                                edge_type="inherits",
                                                source_file_path=file_path,
                                                source_language=parsed.language,
                                                source_symbol_qname=cls_qname,
                                                target_identifier=t_txt,
                                                module_specifier=base_mod,
                                                member_name=t_txt.split(".")[-1],
                                                source_start_line=sl,
                                                source_end_line=el,
                                                evidence_excerpt=exc,
                                            )
                                        )
                            elif clause.type == "implements_clause":
                                for target in clause.named_children:
                                    t_txt = _node_text(source_bytes, target).strip().split("<")[0]
                                    if t_txt:
                                        base_mod = t_txt.rsplit(".", 1)[0] if "." in t_txt else None
                                        hints.append(
                                            RawDependencyHint(
                                                edge_type="implements",
                                                source_file_path=file_path,
                                                source_language=parsed.language,
                                                source_symbol_qname=cls_qname,
                                                target_identifier=t_txt,
                                                module_specifier=base_mod,
                                                member_name=t_txt.split(".")[-1],
                                                source_start_line=sl,
                                                source_end_line=el,
                                                evidence_excerpt=exc,
                                            )
                                        )
                    elif ch.type == "extends_type_clause":
                        for target in ch.named_children:
                            t_txt = _node_text(source_bytes, target).strip().split("<")[0]
                            if t_txt:
                                base_mod = t_txt.rsplit(".", 1)[0] if "." in t_txt else None
                                hints.append(
                                    RawDependencyHint(
                                        edge_type="inherits",
                                        source_file_path=file_path,
                                        source_language=parsed.language,
                                        source_symbol_qname=cls_qname,
                                        target_identifier=t_txt,
                                        module_specifier=base_mod,
                                        member_name=t_txt.split(".")[-1],
                                        source_start_line=sl,
                                        source_end_line=el,
                                        evidence_excerpt=exc,
                                    )
                                )

        if node.type in {"call_expression", "new_expression"}:
            func_n = (
                node.child_by_field_name("function")
                if node.type == "call_expression"
                else node.child_by_field_name("constructor")
            )
            if func_n is not None:
                fn_txt = _node_text(source_bytes, func_n).strip()
                sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                exc = _excerpt(source_bytes, node)
                if fn_txt == "require":
                    args_n = node.child_by_field_name("arguments")
                    if args_n is not None and args_n.named_children:
                        first_arg = args_n.named_children[0]
                        if first_arg.type == "string":
                            mod_spec = _strip_quotes(_node_text(source_bytes, first_arg))
                            if mod_spec:
                                hints.append(
                                    RawDependencyHint(
                                        edge_type="imports",
                                        source_file_path=file_path,
                                        source_language=parsed.language,
                                        source_symbol_qname=None,
                                        target_identifier=mod_spec,
                                        module_specifier=mod_spec,
                                        member_name=None,
                                        source_start_line=sl,
                                        source_end_line=el,
                                        evidence_excerpt=exc,
                                        metadata={"commonjs_require": True},
                                    )
                                )
                elif func_n.type == "identifier":
                    if fn_txt and fn_txt not in _JS_BUILTINS:
                        enclosing = _find_enclosing_symbol(
                            parsed.symbols, node.start_byte, node.end_byte
                        )
                        hints.append(
                            RawDependencyHint(
                                edge_type="calls",
                                source_file_path=file_path,
                                source_language=parsed.language,
                                source_symbol_qname=enclosing.qualified_name if enclosing else None,
                                target_identifier=fn_txt,
                                module_specifier=None,
                                member_name=fn_txt,
                                source_start_line=sl,
                                source_end_line=el,
                                evidence_excerpt=exc,
                            )
                        )
                elif func_n.type == "member_expression":
                    obj_n = func_n.child_by_field_name("object")
                    prop_n = func_n.child_by_field_name("property")
                    if obj_n is not None and prop_n is not None:
                        obj_txt = _node_text(source_bytes, obj_n).strip()
                        prop_txt = _node_text(source_bytes, prop_n).strip()
                        if (
                            obj_txt
                            and prop_txt
                            and len(obj_txt) <= 120
                            and "\n" not in obj_txt
                            and "(" not in obj_txt
                            and obj_txt not in _JS_BUILTINS
                            and (
                                obj_txt in bindings
                                or prop_txt
                                not in {
                                    "map",
                                    "filter",
                                    "reduce",
                                    "forEach",
                                    "push",
                                    "join",
                                    "slice",
                                    "split",
                                    "toString",
                                }
                            )
                        ):
                            enclosing = _find_enclosing_symbol(
                                parsed.symbols, node.start_byte, node.end_byte
                            )
                            hints.append(
                                RawDependencyHint(
                                    edge_type="calls",
                                    source_file_path=file_path,
                                    source_language=parsed.language,
                                    source_symbol_qname=(
                                        enclosing.qualified_name if enclosing else None
                                    ),
                                    target_identifier=f"{obj_txt}.{prop_txt}",
                                    module_specifier=obj_txt,
                                    member_name=prop_txt,
                                    source_start_line=sl,
                                    source_end_line=el,
                                    evidence_excerpt=exc,
                                )
                            )

        for ch in node.children:
            _walk(ch)

    _walk(root)
    return FileDependencyHints(
        file_path=file_path,
        language=parsed.language,
        bindings=bindings,
        hints=hints,
    )


def _extract_go_hints(
    file_path: str,
    source_bytes: bytes,
    parsed: ParsedAstResult,
) -> FileDependencyHints:
    if parsed.ast_tree is None:
        return FileDependencyHints(file_path=file_path, language="go")

    root = parsed.ast_tree.root_node
    bindings: dict[str, ImportBinding] = {}
    hints: list[RawDependencyHint] = []
    go_receivers: dict[str, str] = {}

    def _walk(node: ts.Node) -> None:
        if node.type == "import_spec":
            path_n = node.child_by_field_name("path")
            name_n = node.child_by_field_name("name")
            if path_n is not None:
                mod_path = _strip_quotes(_node_text(source_bytes, path_n))
                if mod_path:
                    alias = (
                        _node_text(source_bytes, name_n).strip()
                        if name_n is not None
                        else mod_path.rsplit("/", 1)[-1]
                    )
                    if alias not in {"_", "."}:
                        bindings[alias] = ImportBinding(
                            local_name=alias,
                            module_specifier=mod_path,
                            imported_symbol=None,
                            is_namespace=True,
                        )
                    sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                    hints.append(
                        RawDependencyHint(
                            edge_type="imports",
                            source_file_path=file_path,
                            source_language="go",
                            source_symbol_qname=None,
                            target_identifier=mod_path,
                            module_specifier=mod_path,
                            member_name=None,
                            source_start_line=sl,
                            source_end_line=el,
                            evidence_excerpt=_excerpt(source_bytes, node),
                        )
                    )
            return

        if node.type == "method_declaration":
            recv_n = node.child_by_field_name("receiver")
            name_n = node.child_by_field_name("name")
            if recv_n is not None and name_n is not None:
                raw_recv = _node_text(source_bytes, recv_n).strip("() ").split()
                if len(raw_recv) >= 2:
                    recv_var = raw_recv[0]
                    recv_type = raw_recv[-1].lstrip("*")
                    m_name = _node_text(source_bytes, name_n).strip()
                    go_receivers[f"{recv_type}.{m_name}"] = recv_var

        if node.type == "type_spec":
            name_n = node.child_by_field_name("name")
            type_n = node.child_by_field_name("type")
            if name_n is not None and type_n is not None and type_n.type == "struct_type":
                struct_name = _node_text(source_bytes, name_n).strip()
                sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                exc = _excerpt(source_bytes, node)
                for field_list in type_n.named_children:
                    if field_list.type != "field_declaration_list":
                        continue
                    for fd in field_list.named_children:
                        if fd.type != "field_declaration":
                            continue
                        if fd.child_by_field_name("name") is None:
                            type_child = fd.child_by_field_name("type")
                            if type_child is not None:
                                emb = _node_text(source_bytes, type_child).strip().lstrip("*")
                                emb_base = emb.split("[", 1)[0].strip()
                                if emb_base:
                                    mod_spec = (
                                        emb_base.rsplit(".", 1)[0] if "." in emb_base else None
                                    )
                                    hints.append(
                                        RawDependencyHint(
                                            edge_type="inherits",
                                            source_file_path=file_path,
                                            source_language="go",
                                            source_symbol_qname=struct_name,
                                            target_identifier=emb_base,
                                            module_specifier=mod_spec,
                                            member_name=emb_base.split(".")[-1],
                                            source_start_line=sl,
                                            source_end_line=el,
                                            evidence_excerpt=exc,
                                            metadata={"go_struct_embedding": True},
                                        )
                                    )

        if node.type == "var_spec":
            # Explicit compile-time interface check: `var _ MyInterface = (*MyStruct)(nil)`
            name_n = node.child_by_field_name("name")
            type_n = node.child_by_field_name("type")
            val_n = node.child_by_field_name("value")
            if (
                name_n is not None
                and _node_text(source_bytes, name_n).strip() == "_"
                and type_n is not None
                and val_n is not None
            ):
                iface_name = _node_text(source_bytes, type_n).strip().split("[", 1)[0].strip()
                val_txt = _node_text(source_bytes, val_n).strip()
                impl_name = val_txt.split(")")[0].replace("(", "").lstrip("*& ").strip()
                if iface_name and impl_name:
                    sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                    mod_spec = iface_name.rsplit(".", 1)[0] if "." in iface_name else None
                    hints.append(
                        RawDependencyHint(
                            edge_type="implements",
                            source_file_path=file_path,
                            source_language="go",
                            source_symbol_qname=impl_name,
                            target_identifier=iface_name,
                            module_specifier=mod_spec,
                            member_name=iface_name.split(".")[-1],
                            source_start_line=sl,
                            source_end_line=el,
                            evidence_excerpt=_excerpt(source_bytes, node),
                            metadata={"go_interface_assertion": True},
                        )
                    )

        if node.type == "call_expression":
            func_n = node.child_by_field_name("function")
            if func_n is not None:
                enclosing = _find_enclosing_symbol(parsed.symbols, node.start_byte, node.end_byte)
                src_qname = enclosing.qualified_name if enclosing is not None else None
                sl, el = compute_line_span(source_bytes, node.start_byte, node.end_byte)
                exc = _excerpt(source_bytes, node)
                if func_n.type == "identifier":
                    fn_name = _node_text(source_bytes, func_n).strip()
                    if fn_name and fn_name not in _GO_BUILTINS:
                        hints.append(
                            RawDependencyHint(
                                edge_type="calls",
                                source_file_path=file_path,
                                source_language="go",
                                source_symbol_qname=src_qname,
                                target_identifier=fn_name,
                                module_specifier=None,
                                member_name=fn_name,
                                source_start_line=sl,
                                source_end_line=el,
                                evidence_excerpt=exc,
                            )
                        )
                elif func_n.type == "selector_expression":
                    op_n = func_n.child_by_field_name("operand")
                    fd_n = func_n.child_by_field_name("field")
                    if op_n is not None and fd_n is not None:
                        op_txt = _node_text(source_bytes, op_n).strip()
                        fd_txt = _node_text(source_bytes, fd_n).strip()
                        if (
                            op_txt
                            and fd_txt
                            and len(op_txt) <= 120
                            and "\n" not in op_txt
                            and "(" not in op_txt
                        ):
                            hints.append(
                                RawDependencyHint(
                                    edge_type="calls",
                                    source_file_path=file_path,
                                    source_language="go",
                                    source_symbol_qname=src_qname,
                                    target_identifier=f"{op_txt}.{fd_txt}",
                                    module_specifier=op_txt,
                                    member_name=fd_txt,
                                    source_start_line=sl,
                                    source_end_line=el,
                                    evidence_excerpt=exc,
                                )
                            )

        for ch in node.children:
            _walk(ch)

    _walk(root)
    return FileDependencyHints(
        file_path=file_path,
        language="go",
        bindings=bindings,
        hints=hints,
        go_receivers=go_receivers,
    )


def extract_file_dependency_hints(
    *,
    file_path: str,
    source_bytes: bytes,
    parsed: ParsedAstResult,
) -> FileDependencyHints:
    """Extract raw AST dependency hints and import bindings for a single parsed file."""
    if parsed.ast_tree is None:
        return FileDependencyHints(file_path=file_path, language=parsed.language)
    if parsed.language == "python":
        return _extract_python_hints(file_path, source_bytes, parsed)
    if parsed.language in {"javascript", "typescript", "tsx"}:
        return _extract_js_ts_hints(file_path, source_bytes, parsed)
    if parsed.language == "go":
        return _extract_go_hints(file_path, source_bytes, parsed)
    return FileDependencyHints(file_path=file_path, language=parsed.language)
