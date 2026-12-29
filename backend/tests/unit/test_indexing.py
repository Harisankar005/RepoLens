"""Unit tests for language detection, Tree-sitter AST parsing, and deterministic chunking."""

from __future__ import annotations

import pytest

from repolens_api.indexing import (
    ChunkConfig,
    chunk_parsed_file,
    detect_language,
    parse_source_bytes,
)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/app.py", "python"),
        ("types.pyi", "python"),
        ("web/index.js", "javascript"),
        ("web/app.jsx", "javascript"),
        ("src/client.ts", "typescript"),
        ("src/Button.tsx", "tsx"),
        ("cmd/server/main.go", "go"),
        ("README.md", "markdown"),
        ("Dockerfile", "dockerfile"),
        ("Makefile", "makefile"),
        ("config.yaml", "yaml"),
        ("unknown.xyz", "text"),
    ],
)
def test_detect_language(path: str, expected: str) -> None:
    assert detect_language(path) == expected


def test_python_ast_parsing_covers_nested_decorators_async_and_spans() -> None:
    source = (
        b"import os\n"
        b"from typing import Any\n\n"
        b"DEFAULT_LIMIT = 42\n\n"
        b"@dataclass\n"
        b"class Service:\n"
        b'    """Service docstring."""\n\n'
        b"    async def handle(\n"
        b"        self,\n"
        b"        payload: dict[str, Any],\n"
        b"    ) -> str:\n"
        b'        """Handle request."""\n'
        b"        def helper(x: int) -> int:\n"
        b"            return x + 1\n"
        b"        return str(helper(1))\n"
    )

    parsed = parse_source_bytes(source, language="python")
    assert parsed.parse_status == "parsed_ast"
    assert parsed.imports == ["import os", "from typing import Any"]

    by_qname = {s.qualified_name: s for s in parsed.symbols}
    assert "DEFAULT_LIMIT" in by_qname
    assert by_qname["DEFAULT_LIMIT"].symbol_type == "constant"

    assert "Service" in by_qname
    svc = by_qname["Service"]
    assert svc.symbol_type == "class"
    assert svc.docstring == "Service docstring."
    assert (
        source[svc.start_byte : svc.end_byte]
        .decode("utf-8")
        .startswith("@dataclass\nclass Service:")
    )

    assert "Service.handle" in by_qname
    handle = by_qname["Service.handle"]
    assert handle.symbol_type == "async_method"
    assert handle.scope == "Service"
    assert handle.docstring == "Handle request."
    assert "payload: dict[str, Any]" in (handle.signature or "")

    assert "Service.handle.helper" in by_qname
    helper = by_qname["Service.handle.helper"]
    assert helper.symbol_type == "function"
    assert helper.scope == "Service.handle"


def test_javascript_and_typescript_tsx_ast_parsing() -> None:
    js_src = (
        b'import { ping } from "./net";\n'
        b"/** Compute sum. */\n"
        b"export const add = async (a, b) => {\n"
        b"  return a + b;\n"
        b"};\n"
        b"class Worker {\n"
        b"  run() { return 1; }\n"
        b"}\n"
    )
    js_parsed = parse_source_bytes(js_src, language="javascript")
    assert js_parsed.parse_status == "parsed_ast"
    js_names = {s.qualified_name: s for s in js_parsed.symbols}
    assert js_names["add"].symbol_type == "async_function"
    assert js_names["add"].docstring == "Compute sum."
    assert js_names["Worker"].symbol_type == "class"
    assert js_names["Worker.run"].symbol_type == "method"

    tsx_src = (
        b"export interface ButtonProps {\n"
        b"  label: string;\n"
        b"}\n"
        b'export type Variant = "primary" | "ghost";\n'
        b"export function Button({ label }: ButtonProps) {\n"
        b"  return <button>{label}</button>;\n"
        b"}\n"
    )
    tsx_parsed = parse_source_bytes(tsx_src, language="tsx")
    assert tsx_parsed.parse_status == "parsed_ast"
    tsx_names = {s.qualified_name: s for s in tsx_parsed.symbols}
    assert tsx_names["ButtonProps"].symbol_type == "interface"
    assert tsx_names["Variant"].symbol_type == "type_alias"
    assert tsx_names["Button"].symbol_type == "function"


def test_go_ast_parsing_extracts_structs_interfaces_and_methods() -> None:
    go_src = (
        b"package server\n\n"
        b'import "context"\n\n'
        b"// Server handles RPC calls.\n"
        b"type Server struct {\n"
        b"    port int\n"
        b"}\n\n"
        b"type Runner interface {\n"
        b"    Run(ctx context.Context) error\n"
        b"}\n\n"
        b"// Start begins listening.\n"
        b"func (s *Server) Start(ctx context.Context) error {\n"
        b"    return nil\n"
        b"}\n\n"
        b"func NewServer(port int) *Server {\n"
        b"    return &Server{port: port}\n"
        b"}\n"
    )
    parsed = parse_source_bytes(go_src, language="go")
    assert parsed.parse_status == "parsed_ast"
    assert parsed.imports == ['import "context"']
    by_qname = {s.qualified_name: s for s in parsed.symbols}
    assert by_qname["Server"].symbol_type == "struct"
    assert by_qname["Server"].docstring == "Server handles RPC calls."
    assert by_qname["Runner"].symbol_type == "interface"
    assert by_qname["Server.Start"].symbol_type == "method"
    assert by_qname["Server.Start"].scope == "Server"
    assert by_qname["Server.Start"].docstring == "Start begins listening."
    assert by_qname["NewServer"].symbol_type == "function"


def test_unicode_crlf_empty_and_syntax_error_edge_cases() -> None:
    empty = parse_source_bytes(b"", language="python")
    assert empty.parse_status == "parsed_ast"
    assert empty.symbols == []
    assert (
        chunk_parsed_file(
            file_path="empty.py",
            source_bytes=b"",
            parsed=empty,
            commit_sha="0" * 40,
            config=ChunkConfig(),
        )
        == []
    )

    # Multi-byte UTF-8 characters + CRLF newlines
    unicode_crlf = (
        '# Café 🚀\r\ndef greet(name: str) -> str:\r\n    return f"Héllo {name} 🎉"\r\n'
    ).encode()
    parsed = parse_source_bytes(unicode_crlf, language="python")
    assert parsed.parse_status == "parsed_ast"
    fn = parsed.symbols[0]
    assert fn.start_line == 2
    assert fn.end_line == 3
    assert unicode_crlf[fn.start_byte : fn.end_byte].decode("utf-8") == (
        'def greet(name: str) -> str:\r\n    return f"Héllo {name} 🎉"'
    )

    # Syntax error in second function should still parse valid first function cleanly.
    broken = b"def valid_fn() -> int:\n    return 1\n\ndef broken_fn(:\n    return\n"
    broken_parsed = parse_source_bytes(broken, language="python")
    assert broken_parsed.parse_status == "partial_ast"
    assert any(s.name == "valid_fn" for s in broken_parsed.symbols)


def test_deterministic_chunking_preserves_ast_boundaries_and_splits_oversized() -> None:
    # Small functions stay intact; oversized class splits into header + methods;
    # oversized function splits deterministically along AST boundaries.
    big_body_lines = "\n".join([f"    step_{i} = {i}" for i in range(40)])
    source = (
        "import math\n\n"
        "def small_fn(x: int) -> int:\n"
        "    return x * 2\n\n"
        "class LargeRepo:\n"
        '    """A sufficiently detailed class docstring to exceed the test max_chars threshold."""\n'
        "    def m1(self, first_arg: str, second_arg: str) -> int:\n"
        '        """First method docstring."""\n'
        "        return len(first_arg) + len(second_arg)\n"
        "    def m2(self, alpha: int, beta: int) -> int:\n"
        '        """Second method docstring."""\n'
        "        return alpha + beta\n\n"
        "def huge_fn() -> int:\n"
        f"{big_body_lines}\n"
        "    return step_39\n"
    ).encode()

    cfg = ChunkConfig(
        max_chars=220, min_chars=40, overlap_chars=40, parser_config_version="test-v1"
    )
    parsed = parse_source_bytes(source, language="python")
    chunks_a = chunk_parsed_file(
        file_path="src/mod.py",
        source_bytes=source,
        parsed=parsed,
        commit_sha="a" * 40,
        config=cfg,
    )
    chunks_b = chunk_parsed_file(
        file_path="src/mod.py",
        source_bytes=source,
        parsed=parsed,
        commit_sha="a" * 40,
        config=cfg,
    )

    assert chunks_a == chunks_b
    assert len(chunks_a) >= 5

    # Verify non-overlapping AST spans and exact byte-slice equivalence
    prev_end = 0
    for idx, ch in enumerate(chunks_a):
        assert ch.chunk_index == idx
        assert ch.start_byte >= prev_end
        assert source[ch.start_byte : ch.end_byte].decode("utf-8") == ch.source_text
        assert ch.char_count == len(ch.source_text)
        prev_end = ch.end_byte

    assert any(c.qualified_name == "small_fn" and c.chunk_type == "function" for c in chunks_a)
    assert any(c.qualified_name == "LargeRepo.m1" and c.chunk_type == "method" for c in chunks_a)
    assert any(c.qualified_name == "huge_fn" and c.chunk_type == "oversized_part" for c in chunks_a)


def test_fallback_text_chunking_for_markdown() -> None:
    md = ("# Title\n\n" + "\n".join([f"- Line item {i}: details" for i in range(40)])).encode(
        "utf-8"
    )
    parsed = parse_source_bytes(md, language="markdown")
    assert parsed.parse_status == "parsed_fallback"
    chunks = chunk_parsed_file(
        file_path="README.md",
        source_bytes=md,
        parsed=parsed,
        commit_sha="b" * 40,
        config=ChunkConfig(max_chars=300, min_chars=50, overlap_chars=60),
    )
    assert len(chunks) >= 2
    for ch in chunks:
        assert ch.chunk_type == "fallback_text"
        assert md[ch.start_byte : ch.end_byte].decode("utf-8") == ch.source_text
