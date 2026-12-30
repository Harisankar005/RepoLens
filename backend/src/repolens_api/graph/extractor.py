"""Snapshot-wide dependency resolution and deterministic graph construction."""

from __future__ import annotations

import hashlib
import posixpath
import re
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from repolens_api.graph.ast_hints import FileDependencyHints, extract_file_dependency_hints
from repolens_api.graph.models import (
    GraphEdgePersistInput,
    GraphNodePersistInput,
    RawDependencyHint,
    ResolutionStatus,
    SnapshotGraphExtractionResult,
    TargetKind,
)
from repolens_api.graph.scc import compute_sccs
from repolens_api.indexing.parser import ExtractedSymbol, ParsedAstResult

_GO_MODULE_RE = re.compile(r"^\s*module\s+(\S+)", re.MULTILINE)
_STDLIB_MODULES: frozenset[str] = frozenset(getattr(sys, "stdlib_module_names", ()))


@dataclass(frozen=True, slots=True)
class ParsedFileInput:
    """Per-file AST output and raw bytes passed into snapshot graph extraction."""

    file_path: str
    language: str
    source_bytes: bytes
    parsed: ParsedAstResult


def parse_go_module_path(go_mod_bytes: bytes | None) -> str | None:
    """Extract the `module ...` path from a repository's go.mod if present."""
    if not go_mod_bytes:
        return None
    text = go_mod_bytes.decode("utf-8", errors="replace")
    match = _GO_MODULE_RE.search(text)
    return match.group(1).strip() if match else None


def _bounded_key(prefix: str, value: str, max_len: int = 600) -> str:
    candidate = f"{prefix}:{value}"
    if len(candidate) <= max_len:
        return candidate
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    keep = max(32, max_len - len(prefix) - len(digest) - 2)
    return f"{prefix}:{value[:keep]}#{digest}"


def file_node_key(file_path: str) -> str:
    """Deterministic key for an internal source file node."""
    return _bounded_key("file", file_path)


def symbol_node_key(file_path: str, qualified_name: str) -> str:
    """Deterministic key for an internal symbol node."""
    return _bounded_key("symbol", f"{file_path}#{qualified_name}")


def external_node_key(language: str, target_identifier: str) -> str:
    """Deterministic key for an external dependency node."""
    return _bounded_key(f"external:{language}", target_identifier)


def unresolved_node_key(language: str, target_identifier: str) -> str:
    """Deterministic key for an unresolved or ambiguous dependency target."""
    return _bounded_key(f"unresolved:{language}", target_identifier)


def _edge_uid(
    *,
    source_node_key: str,
    target_node_key: str,
    edge_type: str,
    source_start_line: int | None,
    target_identifier: str,
) -> str:
    raw = (
        f"{source_node_key}|{target_node_key}|{edge_type}|"
        f"{source_start_line or 0}|{target_identifier}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


class _SnapshotResolver:
    """Resolves per-file AST dependency hints against all indexed files and symbols."""

    def __init__(
        self,
        *,
        parsed_files: list[ParsedFileInput],
        go_module_path: str | None = None,
    ) -> None:
        self.go_module_path = go_module_path
        self.files_by_path: dict[str, ParsedFileInput] = {f.file_path: f for f in parsed_files}
        self.all_paths: set[str] = set(self.files_by_path.keys())

        # Symbols lookup: (file_path, qname) -> ExtractedSymbol, (file_path, name) -> list
        self.symbol_by_file_qname: dict[tuple[str, str], ExtractedSymbol] = {}
        self.symbols_by_file_name: dict[tuple[str, str], list[ExtractedSymbol]] = defaultdict(list)
        self.symbols_by_qname: dict[str, list[tuple[str, ExtractedSymbol]]] = defaultdict(list)
        self.symbols_by_name: dict[str, list[tuple[str, ExtractedSymbol]]] = defaultdict(list)

        # Language-specific directory / module maps
        self.py_modules: dict[str, set[str]] = defaultdict(set)
        self.py_top_packages: set[str] = set()
        self.go_dir_files: dict[str, list[str]] = defaultdict(list)
        self.py_protocol_symbols: set[tuple[str, str]] = set()

        for pf in parsed_files:
            for sym in pf.parsed.symbols:
                self.symbol_by_file_qname[(pf.file_path, sym.qualified_name)] = sym
                self.symbols_by_file_name[(pf.file_path, sym.name)].append(sym)
                self.symbols_by_qname[sym.qualified_name].append((pf.file_path, sym))
                self.symbols_by_name[sym.name].append((pf.file_path, sym))
                if (
                    pf.language == "python"
                    and sym.symbol_type == "class"
                    and sym.signature
                    and (
                        "(Protocol" in sym.signature
                        or ".Protocol" in sym.signature
                        or "(ABC" in sym.signature
                        or ".ABC" in sym.signature
                        or ", Protocol" in sym.signature
                    )
                ):
                    self.py_protocol_symbols.add((pf.file_path, sym.qualified_name))

            if pf.language == "python" and pf.file_path.endswith(".py"):
                self._index_python_module(pf.file_path)
            elif pf.language == "go" and pf.file_path.endswith(".go"):
                pkg_dir = posixpath.dirname(pf.file_path)
                self.go_dir_files[pkg_dir].append(pf.file_path)

        for pkg_dir in self.go_dir_files:
            self.go_dir_files[pkg_dir].sort(key=lambda p: (p.endswith("_test.go"), p))

    def _index_python_module(self, file_path: str) -> None:
        no_ext = file_path[:-3]
        if no_ext.endswith("/__init__"):
            mod_full = no_ext[:-9].replace("/", ".")
        elif no_ext == "__init__":
            mod_full = ""
        else:
            mod_full = no_ext.replace("/", ".")

        if mod_full:
            self.py_modules[mod_full].add(file_path)
            self.py_top_packages.add(mod_full.split(".")[0])

        # Also index common src/ or backend/src/ stripped module names
        parts = no_ext.split("/")
        for idx, part in enumerate(parts):
            if part in {"src", "lib"} and idx + 1 < len(parts):
                sub_parts = parts[idx + 1 :]
                if sub_parts[-1] == "__init__":
                    sub_parts = sub_parts[:-1]
                if sub_parts:
                    sub_mod = ".".join(sub_parts)
                    self.py_modules[sub_mod].add(file_path)
                    self.py_top_packages.add(sub_parts[0])

    def _resolve_python_module(
        self,
        *,
        source_file: str,
        module_spec: str,
        member_name: str | None = None,
    ) -> tuple[str | None, TargetKind, ResolutionStatus, float, dict[str, Any]]:
        if module_spec.startswith("."):
            dots = 0
            rest = module_spec
            while rest.startswith("."):
                dots += 1
                rest = rest[1:]
            base_dir = posixpath.dirname(source_file)
            for _ in range(max(0, dots - 1)):
                base_dir = posixpath.dirname(base_dir)
            rel_parts = [p for p in rest.split(".") if p]
            candidates_rel: list[str] = []
            if rel_parts:
                rel_base = posixpath.join(base_dir, *rel_parts) if base_dir else "/".join(rel_parts)
                candidates_rel.extend([f"{rel_base}.py", f"{rel_base}/__init__.py"])
            else:
                if member_name:
                    sub_path = posixpath.join(base_dir, member_name) if base_dir else member_name
                    candidates_rel.extend([f"{sub_path}.py", f"{sub_path}/__init__.py"])
                init_path = posixpath.join(base_dir, "__init__.py") if base_dir else "__init__.py"
                norm_init = posixpath.normpath(init_path).lstrip("./")
                if not member_name or (norm_init, member_name) in self.symbols_by_file_name:
                    candidates_rel.append(init_path)

            for cand in candidates_rel:
                norm = posixpath.normpath(cand).lstrip("./")
                if norm in self.all_paths:
                    return norm, "internal", "resolved_internal", 1.0, {}
            return (
                None,
                "unresolved",
                "unresolved",
                0.0,
                {"reason": "missing_relative_python_module"},
            )

        # Absolute Python import
        matches = sorted(self.py_modules.get(module_spec, ()))
        if not matches and member_name:
            matches = sorted(self.py_modules.get(f"{module_spec}.{member_name}", ()))
        if len(matches) == 1:
            return matches[0], "internal", "resolved_internal", 1.0, {}
        if len(matches) > 1:
            return (
                None,
                "unresolved",
                "ambiguous",
                0.3,
                {"reason": "ambiguous_python_module", "candidates": matches[:5]},
            )

        top_pkg = module_spec.split(".")[0]
        if top_pkg in self.py_top_packages and top_pkg not in _STDLIB_MODULES:
            return (
                None,
                "unresolved",
                "unresolved",
                0.0,
                {"reason": "missing_internal_python_module"},
            )
        return None, "external", "resolved_external", 0.95, {}

    def _resolve_js_ts_module(
        self,
        *,
        source_file: str,
        module_spec: str,
    ) -> tuple[str | None, TargetKind, ResolutionStatus, float, dict[str, Any]]:
        if module_spec.startswith("."):
            base_dir = posixpath.dirname(source_file)
            joined = posixpath.normpath(
                posixpath.join(base_dir, module_spec) if base_dir else module_spec
            )
            if joined.startswith("../"):
                return None, "unresolved", "unresolved", 0.0, {"reason": "escapes_repo_root"}
            candidates = [joined]
            for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
                candidates.append(f"{joined}{ext}")
            for ext in ("/index.ts", "/index.tsx", "/index.js", "/index.jsx"):
                candidates.append(f"{joined}{ext}")
            # TypeScript ESM imports often write `./foo.js` pointing to `foo.ts` / `foo.tsx`
            for js_ext in (".js", ".jsx", ".mjs", ".cjs"):
                if joined.endswith(js_ext):
                    stem = joined[: -len(js_ext)]
                    candidates.extend([f"{stem}.ts", f"{stem}.tsx"])

            for cand in candidates:
                norm = cand.lstrip("./")
                if norm in self.all_paths:
                    return norm, "internal", "resolved_internal", 1.0, {}
            return (
                None,
                "unresolved",
                "unresolved",
                0.0,
                {"reason": "missing_relative_js_ts_module"},
            )

        # Common alias prefix `@/` or `~/`
        if module_spec.startswith("@/") or module_spec.startswith("~/"):
            stripped = module_spec[2:]
            alias_matches = sorted(
                p
                for p in self.all_paths
                if p.endswith(f"/{stripped}.ts")
                or p.endswith(f"/{stripped}.tsx")
                or p.endswith(f"/{stripped}.js")
                or p == f"src/{stripped}.ts"
                or p == f"src/{stripped}.tsx"
            )
            if len(alias_matches) == 1:
                return alias_matches[0], "internal", "resolved_internal", 0.85, {"via": "alias"}
            if len(alias_matches) > 1:
                return (
                    None,
                    "unresolved",
                    "ambiguous",
                    0.3,
                    {"reason": "ambiguous_alias", "candidates": alias_matches[:5]},
                )

        return None, "external", "resolved_external", 0.95, {}

    def _resolve_go_module(
        self,
        *,
        module_spec: str,
    ) -> tuple[str | None, list[str], TargetKind, ResolutionStatus, float, dict[str, Any]]:
        if self.go_module_path and (
            module_spec == self.go_module_path or module_spec.startswith(f"{self.go_module_path}/")
        ):
            rel_dir = (
                ""
                if module_spec == self.go_module_path
                else module_spec[len(self.go_module_path) + 1 :]
            )
            pkg_files = self.go_dir_files.get(rel_dir, [])
            if pkg_files:
                return pkg_files[0], pkg_files, "internal", "resolved_internal", 1.0, {}
            return None, [], "unresolved", "unresolved", 0.0, {"reason": "missing_go_internal_pkg"}

        return None, [], "external", "resolved_external", 0.95, {}

    def _resolve_symbol_in_file(
        self,
        file_path: str,
        symbol_name: str,
    ) -> ExtractedSymbol | None:
        exact = self.symbol_by_file_qname.get((file_path, symbol_name))
        if exact is not None:
            return exact
        by_name = self.symbols_by_file_name.get((file_path, symbol_name), [])
        if len(by_name) == 1:
            return by_name[0]
        top_matches = [s for s in by_name if s.is_top_level]
        if len(top_matches) == 1:
            return top_matches[0]
        return None

    def resolve_hint(
        self,
        hint: RawDependencyHint,
        file_hints: FileDependencyHints,
    ) -> tuple[
        str,
        str | None,
        str | None,
        TargetKind,
        ResolutionStatus,
        float,
        dict[str, Any],
    ]:
        """Resolve a single AST hint to (target_node_key, target_file, target_sym_qname, ...)."""
        lang = hint.source_language
        src_file = hint.source_file_path

        if hint.edge_type == "imports":
            mod_spec = hint.module_specifier or hint.target_identifier
            if lang == "python":
                t_file, t_kind, r_status, conf, meta = self._resolve_python_module(
                    source_file=src_file,
                    module_spec=mod_spec,
                    member_name=hint.member_name,
                )
            elif lang in {"javascript", "typescript", "tsx"}:
                t_file, t_kind, r_status, conf, meta = self._resolve_js_ts_module(
                    source_file=src_file,
                    module_spec=mod_spec,
                )
            elif lang == "go":
                t_file, _pkg_files, t_kind, r_status, conf, meta = self._resolve_go_module(
                    module_spec=mod_spec
                )
            else:
                t_file, t_kind, r_status, conf, meta = (
                    None,
                    "unresolved",
                    "unresolved",
                    0.0,
                    {"reason": "unsupported_language"},
                )

            if t_kind == "internal" and t_file is not None:
                # File-level import edges target the imported file node for clean file-level
                # dependency/cycle/impact analysis, while still recording imported member metadata.
                imported_sym_qname: str | None = None
                if hint.member_name:
                    sym = self._resolve_symbol_in_file(t_file, hint.member_name)
                    if sym is not None:
                        imported_sym_qname = sym.qualified_name
                return (
                    file_node_key(t_file),
                    t_file,
                    imported_sym_qname,
                    "internal",
                    "resolved_internal",
                    conf,
                    meta,
                )
            if t_kind == "external":
                ext_id = mod_spec
                return external_node_key(lang, ext_id), None, None, "external", r_status, conf, meta
            return (
                unresolved_node_key(lang, hint.target_identifier),
                None,
                None,
                "unresolved",
                r_status,
                conf,
                meta,
            )

        # inherits / implements / calls
        member = hint.member_name or hint.target_identifier
        mod_obj = hint.module_specifier

        # 1. Self / this / Go receiver calls within enclosing class or resolved base class
        if mod_obj in {"self", "cls", "this"} and hint.source_symbol_qname:
            enclosing_cls = hint.source_symbol_qname.split(".")[0]
            cand_qname = f"{enclosing_cls}.{member}"
            sym = self.symbol_by_file_qname.get((src_file, cand_qname))
            if sym is not None:
                return (
                    symbol_node_key(src_file, sym.qualified_name),
                    src_file,
                    sym.qualified_name,
                    "internal",
                    "resolved_internal",
                    0.95,
                    {"via": mod_obj},
                )
            # Check direct base classes of enclosing_cls via file_hints
            for base_hint in file_hints.hints:
                if (
                    base_hint.edge_type in {"inherits", "implements"}
                    and base_hint.source_symbol_qname == enclosing_cls
                ):
                    b_target_file = None
                    b_cls_name = base_hint.member_name or base_hint.target_identifier
                    if b_cls_name in file_hints.bindings:
                        b_bind = file_hints.bindings[b_cls_name]
                        if lang == "python":
                            b_target_file, b_kind, _, _, _ = self._resolve_python_module(
                                source_file=src_file,
                                module_spec=b_bind.module_specifier,
                                member_name=b_bind.imported_symbol,
                            )
                        elif lang in {"javascript", "typescript", "tsx"}:
                            b_target_file, b_kind, _, _, _ = self._resolve_js_ts_module(
                                source_file=src_file,
                                module_spec=b_bind.module_specifier,
                            )
                        else:
                            b_kind = "unresolved"
                        if b_kind != "internal":
                            b_target_file = None
                        elif b_bind.imported_symbol and b_bind.imported_symbol != "default":
                            b_cls_name = b_bind.imported_symbol
                    else:
                        b_target_file = src_file
                    if b_target_file:
                        base_method = self.symbol_by_file_qname.get(
                            (b_target_file, f"{b_cls_name}.{member}")
                        )
                        if base_method is not None:
                            return (
                                symbol_node_key(b_target_file, base_method.qualified_name),
                                b_target_file,
                                base_method.qualified_name,
                                "internal",
                                "resolved_internal",
                                0.9,
                                {"via": f"{mod_obj}_inherited"},
                            )

        if lang == "go" and mod_obj and hint.source_symbol_qname:
            recv_var = file_hints.go_receivers.get(hint.source_symbol_qname)
            if recv_var and mod_obj == recv_var:
                recv_type = hint.source_symbol_qname.split(".")[0]
                pkg_dir = posixpath.dirname(src_file)
                for go_file in self.go_dir_files.get(pkg_dir, [src_file]):
                    sym = self.symbol_by_file_qname.get((go_file, f"{recv_type}.{member}"))
                    if sym is not None:
                        return (
                            symbol_node_key(go_file, sym.qualified_name),
                            go_file,
                            sym.qualified_name,
                            "internal",
                            "resolved_internal",
                            0.95,
                            {"via": "go_receiver"},
                        )

        # 2. Qualified call/reference via imported namespace (`mod.func()` or `mod.Base`)
        if mod_obj and mod_obj in file_hints.bindings:
            binding = file_hints.bindings[mod_obj]
            if binding.is_namespace:
                if lang == "python":
                    t_file, t_kind, r_status, conf, meta = self._resolve_python_module(
                        source_file=src_file,
                        module_spec=binding.module_specifier,
                    )
                    pkg_files = [t_file] if t_file else []
                elif lang in {"javascript", "typescript", "tsx"}:
                    t_file, t_kind, r_status, conf, meta = self._resolve_js_ts_module(
                        source_file=src_file,
                        module_spec=binding.module_specifier,
                    )
                    pkg_files = [t_file] if t_file else []
                elif lang == "go":
                    t_file, pkg_files, t_kind, r_status, conf, meta = self._resolve_go_module(
                        module_spec=binding.module_specifier
                    )
                else:
                    t_file, pkg_files, t_kind, r_status, conf, meta = (
                        None,
                        [],
                        "unresolved",
                        "unresolved",
                        0.0,
                        {},
                    )

                if t_kind == "internal":
                    for pf_path in pkg_files:
                        sym = self._resolve_symbol_in_file(pf_path, member)
                        if sym is not None:
                            return (
                                symbol_node_key(pf_path, sym.qualified_name),
                                pf_path,
                                sym.qualified_name,
                                "internal",
                                "resolved_internal",
                                0.95,
                                {"via": "namespace_import"},
                            )
                    if t_file is not None:
                        return (
                            file_node_key(t_file),
                            t_file,
                            None,
                            "internal",
                            "resolved_internal",
                            0.75,
                            {"via": "namespace_file_fallback"},
                        )
                if t_kind == "external":
                    ext_target = f"{binding.module_specifier}.{member}"
                    return (
                        external_node_key(lang, ext_target),
                        None,
                        None,
                        "external",
                        "resolved_external",
                        0.90,
                        {"module": binding.module_specifier},
                    )

        # 3. Direct identifier or imported symbol (`foo()`, `Service.run()`, `extends Base`)
        lookup_head = mod_obj.split(".")[0] if mod_obj else member
        if lookup_head in file_hints.bindings:
            binding = file_hints.bindings[lookup_head]
            if not binding.is_namespace:
                if lang == "python":
                    t_file, t_kind, r_status, conf, meta = self._resolve_python_module(
                        source_file=src_file,
                        module_spec=binding.module_specifier,
                        member_name=binding.imported_symbol,
                    )
                elif lang in {"javascript", "typescript", "tsx"}:
                    t_file, t_kind, r_status, conf, meta = self._resolve_js_ts_module(
                        source_file=src_file,
                        module_spec=binding.module_specifier,
                    )
                else:
                    t_file, t_kind, r_status, conf, meta = (
                        None,
                        "unresolved",
                        "unresolved",
                        0.0,
                        {},
                    )

                if t_kind == "internal" and t_file is not None:
                    # Handle `from . import submodule` -> `submodule.func()`
                    is_submodule_import = bool(
                        binding.imported_symbol
                        and (
                            t_file.endswith(f"/{binding.imported_symbol}.py")
                            or t_file == f"{binding.imported_symbol}.py"
                            or t_file.endswith(f"/{binding.imported_symbol}/__init__.py")
                        )
                    )
                    if is_submodule_import and mod_obj:
                        sym = self._resolve_symbol_in_file(t_file, member)
                    else:
                        if mod_obj and binding.imported_symbol == "default":
                            sym = self._resolve_symbol_in_file(t_file, member)
                        else:
                            target_sym_name = (
                                f"{binding.imported_symbol}.{member}"
                                if mod_obj and binding.imported_symbol
                                else (binding.imported_symbol or member)
                            )
                            sym = self._resolve_symbol_in_file(t_file, target_sym_name)
                            if sym is None and binding.imported_symbol == "default":
                                sym = self._resolve_symbol_in_file(t_file, member)
                    if sym is not None:
                        return (
                            symbol_node_key(t_file, sym.qualified_name),
                            t_file,
                            sym.qualified_name,
                            "internal",
                            "resolved_internal",
                            0.95,
                            {"via": "imported_symbol"},
                        )
                    return (
                        file_node_key(t_file),
                        t_file,
                        None,
                        "internal",
                        "resolved_internal",
                        0.75,
                        {"via": "imported_file_fallback"},
                    )
                if t_kind == "external":
                    if mod_obj and binding.imported_symbol == "default":
                        ext_target = f"{binding.module_specifier}.{member}"
                    else:
                        ext_target = (
                            f"{binding.module_specifier}.{binding.imported_symbol or member}"
                        )
                    return (
                        external_node_key(lang, ext_target),
                        None,
                        None,
                        "external",
                        "resolved_external",
                        0.90,
                        {"module": binding.module_specifier},
                    )

        # 4. Same-file symbol resolution (or same-package for Go)
        target_lookup = f"{mod_obj}.{member}" if mod_obj else member
        local_sym = self._resolve_symbol_in_file(src_file, target_lookup)
        if local_sym is not None:
            return (
                symbol_node_key(src_file, local_sym.qualified_name),
                src_file,
                local_sym.qualified_name,
                "internal",
                "resolved_internal",
                0.95,
                {"via": "same_file"},
            )

        if lang == "go":
            pkg_dir = posixpath.dirname(src_file)
            pkg_matches: list[tuple[str, ExtractedSymbol]] = []
            for go_file in self.go_dir_files.get(pkg_dir, []):
                sym = self._resolve_symbol_in_file(go_file, target_lookup)
                if sym is not None:
                    pkg_matches.append((go_file, sym))
            if len(pkg_matches) == 1:
                gf, sym = pkg_matches[0]
                return (
                    symbol_node_key(gf, sym.qualified_name),
                    gf,
                    sym.qualified_name,
                    "internal",
                    "resolved_internal",
                    0.95,
                    {"via": "go_same_package"},
                )

        # 5. Ambiguity check across snapshot for member calls / inheritance (never fabricate!)
        if mod_obj is None:
            global_matches = [
                (fp, sym)
                for fp, sym in self.symbols_by_name.get(member, [])
                if self.files_by_path[fp].language == lang
            ]
            if len(global_matches) > 1 and hint.edge_type in {"inherits", "implements"}:
                return (
                    unresolved_node_key(lang, hint.target_identifier),
                    None,
                    None,
                    "unresolved",
                    "ambiguous",
                    0.3,
                    {
                        "reason": "ambiguous_symbol_reference",
                        "candidate_count": len(global_matches),
                    },
                )
            if len(global_matches) == 1 and hint.edge_type in {"inherits", "implements"}:
                gf, sym = global_matches[0]
                return (
                    symbol_node_key(gf, sym.qualified_name),
                    gf,
                    sym.qualified_name,
                    "internal",
                    "resolved_internal",
                    0.75,
                    {"via": "unique_snapshot_type"},
                )
        else:
            # Member call like `service.process()` where `service` is an untyped local variable
            method_matches = [
                (fp, sym)
                for fp, sym in self.symbols_by_name.get(member, [])
                if self.files_by_path[fp].language == lang
                and sym.symbol_type in {"method", "async_method"}
            ]
            if len(method_matches) > 1:
                return (
                    unresolved_node_key(lang, hint.target_identifier),
                    None,
                    None,
                    "unresolved",
                    "ambiguous",
                    0.3,
                    {
                        "reason": "ambiguous_method_receiver",
                        "candidate_count": len(method_matches),
                    },
                )

        # Fallback: classify known Python/TS stdlib/external inheritance bases cleanly
        if hint.edge_type in {"inherits", "implements"} and member in {"ABC", "Protocol", "Error"}:
            return (
                external_node_key(lang, member),
                None,
                None,
                "external",
                "resolved_external",
                0.9,
                {},
            )

        return (
            unresolved_node_key(lang, hint.target_identifier),
            None,
            None,
            "unresolved",
            "unresolved",
            0.0,
            {"reason": "not_statically_resolvable"},
        )


def build_snapshot_dependency_graph(
    *,
    parsed_files: list[ParsedFileInput],
    go_module_path: str | None = None,
    abort_check: Callable[[], None] | None = None,
    precomputed_hints: Mapping[str, FileDependencyHints] | None = None,
) -> SnapshotGraphExtractionResult:
    """Extract, resolve, and deduplicate the dependency graph for an indexed snapshot."""
    if abort_check is not None:
        abort_check()
    resolver = _SnapshotResolver(parsed_files=parsed_files, go_module_path=go_module_path)
    nodes_by_key: dict[str, GraphNodePersistInput] = {}
    hints_by_file: dict[str, FileDependencyHints] = {}

    for pf in sorted(parsed_files, key=lambda item: item.file_path):
        if abort_check is not None:
            abort_check()
        fkey = file_node_key(pf.file_path)
        nodes_by_key[fkey] = GraphNodePersistInput(
            node_key=fkey,
            node_type="file",
            label=pf.file_path,
            qualified_name=pf.file_path,
            language=pf.language,
            file_path=pf.file_path,
            symbol_qualified_name=None,
            start_line=1,
            end_line=max(1, pf.source_bytes.count(b"\n") + 1),
            is_external=False,
            is_unresolved=False,
            metadata_json={"parse_status": pf.parsed.parse_status},
        )
        for sym in pf.parsed.symbols:
            if sym.symbol_type in {"variable", "constant"}:
                continue
            skey = symbol_node_key(pf.file_path, sym.qualified_name)
            nodes_by_key[skey] = GraphNodePersistInput(
                node_key=skey,
                node_type="symbol",
                label=sym.qualified_name,
                qualified_name=sym.qualified_name,
                language=pf.language,
                file_path=pf.file_path,
                symbol_qualified_name=sym.qualified_name,
                start_line=sym.start_line,
                end_line=sym.end_line,
                is_external=False,
                is_unresolved=False,
                metadata_json={"symbol_type": sym.symbol_type},
            )

    edges_by_uid: dict[str, GraphEdgePersistInput] = {}
    duplicate_collapsed = 0

    for pf in sorted(parsed_files, key=lambda item: item.file_path):
        if abort_check is not None:
            abort_check()
        if precomputed_hints is not None and pf.file_path in precomputed_hints:
            file_hints = precomputed_hints[pf.file_path]
        else:
            file_hints = extract_file_dependency_hints(
                file_path=pf.file_path,
                source_bytes=pf.source_bytes,
                parsed=pf.parsed,
            )
        hints_by_file[pf.file_path] = file_hints
        for hint in file_hints.hints:
            if hint.source_symbol_qname:
                src_key = symbol_node_key(pf.file_path, hint.source_symbol_qname)
                src_sym = hint.source_symbol_qname if src_key in nodes_by_key else None
                if src_sym is None:
                    src_key = file_node_key(pf.file_path)
            else:
                src_key = file_node_key(pf.file_path)
                src_sym = None

            (
                tgt_key,
                tgt_file,
                tgt_sym,
                tgt_kind,
                res_status,
                conf,
                meta,
            ) = resolver.resolve_hint(hint, file_hints)

            if src_key == tgt_key:
                continue

            effective_edge_type = hint.edge_type
            if (
                effective_edge_type == "inherits"
                and tgt_file is not None
                and tgt_sym is not None
                and (tgt_file, tgt_sym) in resolver.py_protocol_symbols
            ):
                effective_edge_type = "implements"

            if tgt_key not in nodes_by_key:
                if tgt_kind == "internal" and tgt_file is not None and tgt_sym is not None:
                    resolved_sym = resolver.symbol_by_file_qname.get((tgt_file, tgt_sym))
                    tgt_lang = resolver.files_by_path[tgt_file].language
                    nodes_by_key[tgt_key] = GraphNodePersistInput(
                        node_key=tgt_key,
                        node_type="symbol",
                        label=tgt_sym,
                        qualified_name=tgt_sym,
                        language=tgt_lang,
                        file_path=tgt_file,
                        symbol_qualified_name=tgt_sym,
                        start_line=resolved_sym.start_line if resolved_sym else None,
                        end_line=resolved_sym.end_line if resolved_sym else None,
                        is_external=False,
                        is_unresolved=False,
                        metadata_json={
                            "symbol_type": resolved_sym.symbol_type if resolved_sym else "variable"
                        },
                    )
                elif tgt_kind == "internal" and tgt_file is not None:
                    tgt_key = file_node_key(tgt_file)
                    tgt_sym = None
                else:
                    is_ext = tgt_kind == "external"
                    is_unres = tgt_kind == "unresolved"
                    nodes_by_key[tgt_key] = GraphNodePersistInput(
                        node_key=tgt_key,
                        node_type="external_module" if is_ext else "unresolved",
                        label=hint.target_identifier[:512],
                        qualified_name=hint.target_identifier,
                        language=pf.language,
                        file_path=None,
                        symbol_qualified_name=None,
                        start_line=None,
                        end_line=None,
                        is_external=is_ext,
                        is_unresolved=is_unres,
                        metadata_json=meta,
                    )

            uid = _edge_uid(
                source_node_key=src_key,
                target_node_key=tgt_key,
                edge_type=effective_edge_type,
                source_start_line=hint.source_start_line,
                target_identifier=hint.target_identifier,
            )
            if uid in edges_by_uid:
                duplicate_collapsed += 1
                continue

            combined_meta = dict(hint.metadata)
            combined_meta.update(meta)
            edges_by_uid[uid] = GraphEdgePersistInput(
                edge_uid=uid,
                source_node_key=src_key,
                target_node_key=tgt_key,
                source_file_path=pf.file_path,
                target_file_path=tgt_file,
                source_symbol_qualified_name=src_sym,
                target_symbol_qualified_name=tgt_sym,
                edge_type=effective_edge_type,
                target_kind=tgt_kind,
                resolution_status=res_status,
                confidence=round(conf, 3),
                target_identifier=hint.target_identifier[:512],
                source_start_line=hint.source_start_line,
                source_end_line=hint.source_end_line,
                evidence_excerpt=hint.evidence_excerpt,
                metadata_json=combined_meta,
            )

    if abort_check is not None:
        abort_check()

    in_deg: dict[str, int] = defaultdict(int)
    out_deg: dict[str, int] = defaultdict(int)
    full_adj: dict[str, list[str]] = defaultdict(list)
    file_adj: dict[str, list[str]] = defaultdict(list)
    symbol_adj: dict[str, list[str]] = defaultdict(list)

    for edge in edges_by_uid.values():
        out_deg[edge.source_node_key] += 1
        in_deg[edge.target_node_key] += 1
        if edge.target_kind == "internal":
            src_node = nodes_by_key.get(edge.source_node_key)
            tgt_node = nodes_by_key.get(edge.target_node_key)
            if src_node is not None and tgt_node is not None:
                full_adj[edge.source_node_key].append(edge.target_node_key)
                full_adj.setdefault(edge.target_node_key, [])
                if src_node.node_type == "file" and tgt_node.node_type == "file":
                    file_adj[edge.source_node_key].append(edge.target_node_key)
                    file_adj.setdefault(edge.target_node_key, [])
                elif src_node.node_type == "symbol" and tgt_node.node_type == "symbol":
                    symbol_adj[edge.source_node_key].append(edge.target_node_key)
                    symbol_adj.setdefault(edge.target_node_key, [])

    for adj_map in (full_adj, file_adj, symbol_adj):
        for k in adj_map:
            adj_map[k] = sorted(set(adj_map[k]))

    full_sccs = compute_sccs(full_adj)
    file_sccs = compute_sccs(file_adj)
    symbol_sccs = compute_sccs(symbol_adj)

    scc_by_node_key: dict[str, str] = {}
    for idx, comp in enumerate(full_sccs, start=1):
        scc_label = f"scc-{idx}"
        for nk in comp:
            scc_by_node_key[nk] = scc_label

    final_nodes = [
        GraphNodePersistInput(
            node_key=n.node_key,
            node_type=n.node_type,
            label=n.label,
            qualified_name=n.qualified_name,
            language=n.language,
            file_path=n.file_path,
            symbol_qualified_name=n.symbol_qualified_name,
            start_line=n.start_line,
            end_line=n.end_line,
            is_external=n.is_external,
            is_unresolved=n.is_unresolved,
            in_degree=in_deg[n.node_key],
            out_degree=out_deg[n.node_key],
            scc_id=scc_by_node_key.get(n.node_key),
            metadata_json=n.metadata_json,
        )
        for n in sorted(nodes_by_key.values(), key=lambda item: item.node_key)
    ]
    final_edges = sorted(edges_by_uid.values(), key=lambda item: item.edge_uid)

    resolved_internal = sum(1 for e in final_edges if e.resolution_status == "resolved_internal")
    resolved_external = sum(1 for e in final_edges if e.resolution_status == "resolved_external")
    ambiguous = sum(1 for e in final_edges if e.resolution_status == "ambiguous")
    unresolved = sum(1 for e in final_edges if e.resolution_status == "unresolved")

    return SnapshotGraphExtractionResult(
        nodes=final_nodes,
        edges=final_edges,
        resolved_internal_count=resolved_internal,
        resolved_external_count=resolved_external,
        unresolved_count=unresolved,
        ambiguous_count=ambiguous,
        duplicate_edges_collapsed=duplicate_collapsed,
        cycle_count=len(full_sccs),
        cyclic_node_count=len(scc_by_node_key),
        file_cycle_count=len(file_sccs),
        symbol_cycle_count=len(symbol_sccs),
        hints_by_file=hints_by_file,
    )
