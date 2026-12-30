"""Unit tests for multi-language Tree-sitter dependency extraction and resolution."""

from __future__ import annotations

from repolens_api.graph import (
    ParsedFileInput,
    build_snapshot_dependency_graph,
    parse_go_module_path,
)
from repolens_api.indexing import parse_source_bytes


def _parse_files(
    files: dict[str, tuple[str, str]],
) -> list[ParsedFileInput]:
    inputs: list[ParsedFileInput] = []
    for path, (lang, code) in files.items():
        raw = code.encode("utf-8")
        inputs.append(
            ParsedFileInput(
                file_path=path,
                language=lang,
                source_bytes=raw,
                parsed=parse_source_bytes(raw, language=lang),
            )
        )
    return inputs


def test_python_imports_calls_inheritance_external_and_ambiguous() -> None:
    files = {
        "pkg/__init__.py": ("python", ""),
        "pkg/base.py": (
            "python",
            "from typing import Protocol\n\n"
            "class StoreProtocol(Protocol):\n"
            "    def save(self, key: str) -> None:\n        pass\n\n"
            "class BaseService:\n"
            "    def helper(self) -> int:\n        return 1\n",
        ),
        "pkg/impl.py": (
            "python",
            "import os\n"
            "from .base import BaseService, StoreProtocol\n"
            "from . import missing_mod\n\n"
            "class ConcreteService(BaseService, StoreProtocol):\n"
            "    def run(self, svc) -> int:\n"
            "        os.getcwd()\n"
            "        self.work()\n"
            "        svc.save('k')\n"
            "        return 1\n\n"
            "    def work(self) -> None:\n        pass\n",
        ),
        "pkg/other.py": (
            "python",
            "class AltStore:\n    def save(self, key: str) -> None:\n        pass\n",
        ),
    }

    graph = build_snapshot_dependency_graph(parsed_files=_parse_files(files))

    # Deterministic node/edge construction on repeat runs
    graph2 = build_snapshot_dependency_graph(parsed_files=_parse_files(files))
    assert [n.node_key for n in graph.nodes] == [n.node_key for n in graph2.nodes]
    assert [e.edge_uid for e in graph.edges] == [e.edge_uid for e in graph2.edges]

    edges_by_type_target = {
        (e.edge_type, e.target_identifier, e.resolution_status): e for e in graph.edges
    }

    # External stdlib import
    assert ("imports", "os", "resolved_external") in edges_by_type_target
    assert edges_by_type_target[("imports", "os", "resolved_external")].target_kind == "external"

    # Relative internal import
    imp_base = edges_by_type_target[("imports", ".base.BaseService", "resolved_internal")]
    assert imp_base.target_file_path == "pkg/base.py"
    assert imp_base.source_start_line == 2

    # Missing relative import stays unresolved (never fabricated as external)
    imp_missing = edges_by_type_target[("imports", ".missing_mod", "unresolved")]
    assert imp_missing.target_kind == "unresolved"

    # Inheritance and Protocol implementation
    inh = edges_by_type_target[("inherits", "BaseService", "resolved_internal")]
    assert inh.source_symbol_qualified_name == "ConcreteService"
    assert inh.target_symbol_qualified_name == "BaseService"

    impl = edges_by_type_target[("implements", "StoreProtocol", "resolved_internal")]
    assert impl.target_symbol_qualified_name == "StoreProtocol"

    # Self method call
    self_call = edges_by_type_target[("calls", "self.work", "resolved_internal")]
    assert self_call.source_symbol_qualified_name == "ConcreteService.run"
    assert self_call.target_symbol_qualified_name == "ConcreteService.work"

    # Ambiguous untyped receiver call `svc.save()` matches both StoreProtocol.save and AltStore.save
    ambig_call = edges_by_type_target[("calls", "svc.save", "ambiguous")]
    assert ambig_call.target_kind == "unresolved"
    assert ambig_call.target_symbol_qualified_name is None
    assert ambig_call.confidence < 0.5


def test_typescript_and_javascript_dependencies() -> None:
    files = {
        "src/types.ts": (
            "typescript",
            "export interface Runner {\n  execute(): void;\n}\n"
            "export class BaseRunner {\n  prepare(): void {}\n}\n",
        ),
        "src/util.js": (
            "javascript",
            "export function formatOutput(v) {\n  return String(v);\n}\n",
        ),
        "src/app.ts": (
            "typescript",
            "import React from 'react';\n"
            "import { BaseRunner, Runner } from './types';\n"
            "import { formatOutput } from './util.js';\n"
            "import { ghost } from './nonexistent';\n\n"
            "export class AppRunner extends BaseRunner implements Runner {\n"
            "  execute(): void {\n"
            "    this.helper();\n"
            "    formatOutput('ok');\n"
            "  }\n"
            "  helper(): void {}\n"
            "}\n",
        ),
    }

    graph = build_snapshot_dependency_graph(parsed_files=_parse_files(files))

    assert any(
        e.edge_type == "imports" and e.target_identifier == "react" and e.target_kind == "external"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "imports"
        and e.target_file_path == "src/types.ts"
        and e.target_kind == "internal"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "imports"
        and e.target_file_path == "src/util.js"
        and e.target_kind == "internal"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "imports"
        and e.target_identifier == "./nonexistent"
        and e.target_kind == "unresolved"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "inherits"
        and e.source_symbol_qualified_name == "AppRunner"
        and e.target_symbol_qualified_name == "BaseRunner"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "implements"
        and e.source_symbol_qualified_name == "AppRunner"
        and e.target_symbol_qualified_name == "Runner"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "calls"
        and e.source_symbol_qualified_name == "AppRunner.execute"
        and e.target_symbol_qualified_name == "formatOutput"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "calls"
        and e.source_symbol_qualified_name == "AppRunner.execute"
        and e.target_symbol_qualified_name == "AppRunner.helper"
        for e in graph.edges
    )


def test_go_module_package_calls_embedding_and_interface_assertion() -> None:
    go_mod = b"module github.com/acme/demo\n\ngo 1.22\n"
    mod_path = parse_go_module_path(go_mod)
    assert mod_path == "github.com/acme/demo"

    files = {
        "pkg/core/core.go": (
            "go",
            "package core\n\ntype Engine interface {\n\tRun() error\n}\n\n"
            "type BaseEngine struct{}\n\n"
            'func NewName() string {\n\treturn "core"\n}\n',
        ),
        "cmd/server/main.go": (
            "go",
            'package server\n\nimport (\n\t"fmt"\n\t"github.com/acme/demo/pkg/core"\n)\n\n'
            "type Server struct {\n\t*core.BaseEngine\n}\n\n"
            "var _ core.Engine = (*Server)(nil)\n\n"
            'func (s *Server) Start() {\n\ts.Stop()\n\tcore.NewName()\n\tfmt.Println("hi")\n}\n\n'
            "func (s *Server) Stop() {}\n",
        ),
    }

    graph = build_snapshot_dependency_graph(
        parsed_files=_parse_files(files),
        go_module_path=mod_path,
    )

    assert any(
        e.edge_type == "imports" and e.target_identifier == "fmt" and e.target_kind == "external"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "imports"
        and e.target_identifier == "github.com/acme/demo/pkg/core"
        and e.target_file_path == "pkg/core/core.go"
        and e.target_kind == "internal"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "calls"
        and e.source_symbol_qualified_name == "Server.Start"
        and e.target_symbol_qualified_name == "Server.Stop"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "calls"
        and e.source_symbol_qualified_name == "Server.Start"
        and e.target_symbol_qualified_name == "NewName"
        and e.target_file_path == "pkg/core/core.go"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "inherits"
        and e.source_symbol_qualified_name == "Server"
        and e.target_identifier == "core.BaseEngine"
        and e.target_file_path == "pkg/core/core.go"
        and e.target_kind == "internal"
        for e in graph.edges
    )
    assert any(
        e.edge_type == "implements"
        and e.source_symbol_qualified_name == "Server"
        and e.target_identifier == "core.Engine"
        and e.target_file_path == "pkg/core/core.go"
        and e.target_kind == "internal"
        for e in graph.edges
    )


def test_duplicate_edges_are_collapsed_and_degrees_match() -> None:
    files = {
        "a.py": (
            "python",
            "from .b import ping\nfrom .b import ping\n\ndef caller():\n    ping()\n",
        ),
        "b.py": ("python", "def ping():\n    return 1\n"),
    }
    graph = build_snapshot_dependency_graph(parsed_files=_parse_files(files))

    # Each edge_uid is unique and node degrees equal exact incident edge counts
    uids = [e.edge_uid for e in graph.edges]
    assert len(uids) == len(set(uids))

    by_key = {n.node_key: n for n in graph.nodes}
    for n in graph.nodes:
        actual_out = sum(1 for e in graph.edges if e.source_node_key == n.node_key)
        actual_in = sum(1 for e in graph.edges if e.target_node_key == n.node_key)
        assert by_key[n.node_key].out_degree == actual_out
        assert by_key[n.node_key].in_degree == actual_in


def test_default_import_member_calls_and_const_symbol_promotion() -> None:
    files = {
        "src/helpers.ts": (
            "typescript",
            "export const normalizeText = (s: string) => s.trim();\n",
        ),
        "src/index.ts": (
            "typescript",
            "import lodash from 'lodash';\n"
            "import { normalizeText } from './helpers';\n\n"
            "export function run(v: string): string {\n"
            "  return lodash.trim(normalizeText(v));\n"
            "}\n",
        ),
    }
    graph = build_snapshot_dependency_graph(parsed_files=_parse_files(files))

    # External default import member access must resolve to lodash.trim, not lodash.default
    assert any(
        e.edge_type == "calls"
        and e.target_node_key == "external:typescript:lodash.trim"
        and e.target_kind == "external"
        for e in graph.edges
    )
    assert not any("lodash.default" in e.target_node_key for e in graph.edges)

    # Referenced const/variable symbol must be materialized as node_type='symbol', not 'unresolved'
    helper_node = next(
        (n for n in graph.nodes if n.node_key == "symbol:src/helpers.ts#normalizeText"),
        None,
    )
    assert helper_node is not None
    assert helper_node.node_type == "symbol"
    assert helper_node.is_external is False
    assert helper_node.is_unresolved is False
    assert helper_node.file_path == "src/helpers.ts"


def test_build_snapshot_dependency_graph_honors_abort_check() -> None:
    import pytest

    files = {
        "a.py": ("python", "def a():\n    return 1\n"),
        "b.py": ("python", "def b():\n    return 2\n"),
    }
    calls = 0

    def _abort_after_one() -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise TimeoutError("deadline expired")

    with pytest.raises(TimeoutError, match="deadline expired"):
        build_snapshot_dependency_graph(
            parsed_files=_parse_files(files),
            abort_check=_abort_after_one,
        )


def test_qualified_external_inherits_does_not_falsely_bind_same_package_symbol() -> None:
    """Go `http.ResponseWriter` must resolve to external net/http, never same-pkg ResponseWriter."""
    files = {
        "response_writer.go": (
            "go",
            'package web\n\nimport "net/http"\n\n'
            "type ResponseWriter interface {\n\tWriteHeader(int)\n}\n\n"
            "type customWriter struct {\n\thttp.ResponseWriter\n}\n",
        ),
        "typed.py": (
            "python",
            "import typing as t\n\nT = t.TypeVar('T')\n\nclass Box(t.Generic[T]):\n    pass\n",
        ),
    }
    graph = build_snapshot_dependency_graph(parsed_files=_parse_files(files))

    rw_edge = next(
        (
            e
            for e in graph.edges
            if e.edge_type == "inherits" and e.source_symbol_qualified_name == "customWriter"
        ),
        None,
    )
    assert rw_edge is not None
    assert rw_edge.target_kind == "external"
    assert rw_edge.target_node_key == "external:go:net/http.ResponseWriter"

    box_edge = next(
        (
            e
            for e in graph.edges
            if e.edge_type == "inherits" and e.source_symbol_qualified_name == "Box"
        ),
        None,
    )
    assert box_edge is not None
    assert box_edge.target_kind == "external"
    assert box_edge.target_node_key == "external:python:typing.Generic"
