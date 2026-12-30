"""Deterministic AST-aware code chunker with bounded fallback splitting."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import tree_sitter as ts

from repolens_api.indexing.parser import ExtractedSymbol, ParsedAstResult, compute_line_span

CHUNKER_RULES_VERSION = "chunker-v1"


@dataclass(frozen=True, slots=True)
class ChunkConfig:
    """Explicit chunking configuration persisted with each snapshot."""

    max_chars: int = 1800
    min_chars: int = 120
    overlap_chars: int = 200
    parser_config_version: str = "ts-0.24-v1"
    chunker_version: str = CHUNKER_RULES_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration for snapshot metadata persistence."""
        return {
            "max_chars": self.max_chars,
            "min_chars": self.min_chars,
            "overlap_chars": self.overlap_chars,
            "parser_config_version": self.parser_config_version,
            "chunker_version": self.chunker_version,
        }


@dataclass(frozen=True, slots=True)
class GeneratedChunk:
    """Deterministic source chunk with exact byte, line, and content-hash provenance."""

    chunk_uid: str
    chunk_index: int
    source_text: str
    chunk_type: str
    qualified_name: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    content_sha256: str
    char_count: int
    metadata: dict[str, Any]


def _make_chunk(
    *,
    file_path: str,
    chunk_index: int,
    source_bytes: bytes,
    start_byte: int,
    end_byte: int,
    chunk_type: str,
    qualified_name: str | None,
    metadata: dict[str, Any],
) -> GeneratedChunk | None:
    if end_byte <= start_byte:
        return None
    raw_slice = source_bytes[start_byte:end_byte]
    text = raw_slice.decode("utf-8", errors="replace")
    if not text.strip():
        return None

    start_line, end_line = compute_line_span(source_bytes, start_byte, end_byte)
    content_sha256 = hashlib.sha256(raw_slice).hexdigest()
    uid_seed = f"{file_path}:{chunk_index}:{start_byte}:{end_byte}:{content_sha256}"
    chunk_uid = hashlib.sha256(uid_seed.encode("utf-8")).hexdigest()
    return GeneratedChunk(
        chunk_uid=chunk_uid,
        chunk_index=chunk_index,
        source_text=text,
        chunk_type=chunk_type,
        qualified_name=qualified_name,
        start_line=start_line,
        end_line=end_line,
        start_byte=start_byte,
        end_byte=end_byte,
        content_sha256=content_sha256,
        char_count=len(text),
        metadata=metadata,
    )


def _line_byte_ranges(source_bytes: bytes, start_byte: int, end_byte: int) -> list[tuple[int, int]]:
    """Return non-overlapping UTF-8 byte ranges for each line inside [start_byte, end_byte)."""
    ranges: list[tuple[int, int]] = []
    pos = start_byte
    while pos < end_byte:
        nl = source_bytes.find(b"\n", pos, end_byte)
        if nl == -1:
            ranges.append((pos, end_byte))
            break
        ranges.append((pos, nl + 1))
        pos = nl + 1
    return ranges


def _split_span_by_lines(
    source_bytes: bytes,
    start_byte: int,
    end_byte: int,
    *,
    max_chars: int,
    overlap_chars: int = 0,
) -> list[tuple[int, int]]:
    """Split a byte range along line boundaries without exceeding max_chars per piece."""
    line_ranges = _line_byte_ranges(source_bytes, start_byte, end_byte)
    if not line_ranges:
        return []

    spans: list[tuple[int, int]] = []
    cur_start = line_ranges[0][0]
    cur_end = line_ranges[0][0]
    cur_chars = 0

    idx = 0
    while idx < len(line_ranges):
        l_start, l_end = line_ranges[idx]
        line_text = source_bytes[l_start:l_end].decode("utf-8", errors="replace")
        line_chars = len(line_text)

        # Single line larger than max_chars: slice safely on UTF-8 character boundaries.
        if line_chars > max_chars:
            if cur_chars > 0:
                spans.append((cur_start, cur_end))
                cur_chars = 0
            text_pos = 0
            while text_pos < len(line_text):
                piece = line_text[text_pos : text_pos + max_chars]
                piece_bytes = len(piece.encode("utf-8"))
                prefix_bytes = len(line_text[:text_pos].encode("utf-8"))
                spans.append((l_start + prefix_bytes, l_start + prefix_bytes + piece_bytes))
                text_pos += max_chars
            idx += 1
            if idx < len(line_ranges):
                cur_start = line_ranges[idx][0]
                cur_end = cur_start
            continue

        if cur_chars > 0 and cur_chars + line_chars > max_chars:
            spans.append((cur_start, cur_end))
            # Apply deterministic line-aligned overlap if requested (fallback text mode).
            if overlap_chars > 0:
                back_idx = idx - 1
                acc = 0
                while back_idx >= 0:
                    b_start, b_end = line_ranges[back_idx]
                    b_len = len(source_bytes[b_start:b_end].decode("utf-8", errors="replace"))
                    if acc + b_len > overlap_chars:
                        break
                    acc += b_len
                    back_idx -= 1
                restart_idx = max(0, back_idx + 1)
                if restart_idx < idx:
                    cur_start = line_ranges[restart_idx][0]
                    cur_end = cur_start
                    cur_chars = 0
                    idx = restart_idx
                    continue
            cur_start = l_start
            cur_end = l_end
            cur_chars = line_chars
            idx += 1
        else:
            if cur_chars == 0:
                cur_start = l_start
            cur_end = l_end
            cur_chars += line_chars
            idx += 1

    if cur_chars > 0 and cur_end > cur_start:
        spans.append((cur_start, cur_end))
    return spans


def _find_node_at_span(root: ts.Node, start_byte: int, end_byte: int) -> ts.Node | None:
    """Locate the deepest AST node matching [start_byte, end_byte)."""
    best: ts.Node | None = None
    stack: list[ts.Node] = [root]
    while stack:
        node = stack.pop()
        if node.start_byte == start_byte and node.end_byte == end_byte:
            best = node
        if node.start_byte <= start_byte and node.end_byte >= end_byte:
            for child in node.named_children:
                stack.append(child)
    return best


def _collect_ast_split_spans(
    source_bytes: bytes,
    node: ts.Node,
    *,
    max_chars: int,
) -> list[tuple[int, int]]:
    """Split an oversized AST node along inner statement/block child boundaries."""
    # Descend into wrapper/body nodes when a single child dominates the span.
    candidate_children = list(node.named_children)
    body_child = node.child_by_field_name("body")
    if body_child is not None and body_child.named_children:
        header_end = body_child.start_byte
        parts: list[tuple[int, int]] = []
        if header_end > node.start_byte:
            parts.extend(
                _split_span_by_lines(source_bytes, node.start_byte, header_end, max_chars=max_chars)
            )
        candidate_children = list(body_child.named_children)
        grouped = _group_child_spans(source_bytes, candidate_children, max_chars=max_chars)
        if not parts:
            return grouped
        # Merge small signature header with first body group if both fit within max_chars.
        if grouped:
            _first_start, first_end = grouped[0]
            if (
                len(source_bytes[parts[-1][0] : first_end].decode("utf-8", errors="replace"))
                <= max_chars
            ):
                parts[-1] = (parts[-1][0], first_end)
                parts.extend(grouped[1:])
                return parts
        parts.extend(grouped)
        return parts

    if candidate_children:
        return _group_child_spans(source_bytes, candidate_children, max_chars=max_chars)

    return _split_span_by_lines(source_bytes, node.start_byte, node.end_byte, max_chars=max_chars)


def _group_child_spans(
    source_bytes: bytes,
    children: list[ts.Node],
    *,
    max_chars: int,
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    cur_start: int | None = None
    cur_end: int | None = None

    for child in children:
        c_start, c_end = child.start_byte, child.end_byte
        if c_end <= c_start:
            continue
        c_len = len(source_bytes[c_start:c_end].decode("utf-8", errors="replace"))
        if c_len > max_chars:
            if cur_start is not None and cur_end is not None:
                spans.append((cur_start, cur_end))
                cur_start = cur_end = None
            spans.extend(_collect_ast_split_spans(source_bytes, child, max_chars=max_chars))
            continue

        if cur_start is None or cur_end is None:
            cur_start, cur_end = c_start, c_end
            continue

        combined_len = len(source_bytes[cur_start:c_end].decode("utf-8", errors="replace"))
        if combined_len <= max_chars:
            cur_end = c_end
        else:
            spans.append((cur_start, cur_end))
            cur_start, cur_end = c_start, c_end

    if cur_start is not None and cur_end is not None:
        spans.append((cur_start, cur_end))
    return spans


def _emit_unit_chunks(
    *,
    unit: ExtractedSymbol,
    all_symbols: list[ExtractedSymbol],
    source_bytes: bytes,
    ast_tree: ts.Tree | None,
    config: ChunkConfig,
    file_path: str,
    language: str,
    commit_sha: str,
    imports: list[str],
    base_index: int,
) -> list[GeneratedChunk]:
    unit_text = source_bytes[unit.start_byte : unit.end_byte].decode("utf-8", errors="replace")
    base_meta: dict[str, Any] = {
        "language": language,
        "commit_sha": commit_sha,
        "file_path": file_path,
        "signature": unit.signature,
        "docstring": unit.docstring,
        "parent_scope": unit.scope,
        "parser_config_version": config.parser_config_version,
    }
    if base_index == 0 and imports:
        base_meta["imports"] = imports[:25]

    if len(unit_text) <= config.max_chars:
        chunk = _make_chunk(
            file_path=file_path,
            chunk_index=base_index,
            source_bytes=source_bytes,
            start_byte=unit.start_byte,
            end_byte=unit.end_byte,
            chunk_type=unit.symbol_type,
            qualified_name=unit.qualified_name,
            metadata=base_meta,
        )
        return [chunk] if chunk is not None else []

    # Oversized class: split into class header + individual child methods/members.
    if unit.has_child_methods:
        child_methods = sorted(
            [
                s
                for s in all_symbols
                if not s.is_top_level
                and s.scope == unit.qualified_name
                and s.start_byte >= unit.start_byte
                and s.end_byte <= unit.end_byte
            ],
            key=lambda s: s.start_byte,
        )
        if child_methods:
            results: list[GeneratedChunk] = []
            idx = base_index
            cursor = unit.start_byte
            header_end = child_methods[0].start_byte
            if header_end > cursor:
                for h_start, h_end in _split_span_by_lines(
                    source_bytes, cursor, header_end, max_chars=config.max_chars
                ):
                    meta = {
                        **base_meta,
                        "part_role": "class_header",
                    }
                    chunk = _make_chunk(
                        file_path=file_path,
                        chunk_index=idx,
                        source_bytes=source_bytes,
                        start_byte=h_start,
                        end_byte=h_end,
                        chunk_type="class_header",
                        qualified_name=unit.qualified_name,
                        metadata=meta,
                    )
                    if chunk is not None:
                        results.append(chunk)
                        idx += 1

            for method in child_methods:
                if method.start_byte > cursor and cursor >= header_end:
                    # Preserve any inter-method attributes/nested blocks deterministically.
                    gap_text = source_bytes[cursor : method.start_byte].decode(
                        "utf-8", errors="replace"
                    )
                    if gap_text.strip():
                        for g_start, g_end in _split_span_by_lines(
                            source_bytes, cursor, method.start_byte, max_chars=config.max_chars
                        ):
                            chunk = _make_chunk(
                                file_path=file_path,
                                chunk_index=idx,
                                source_bytes=source_bytes,
                                start_byte=g_start,
                                end_byte=g_end,
                                chunk_type="class_body",
                                qualified_name=unit.qualified_name,
                                metadata=base_meta,
                            )
                            if chunk is not None:
                                results.append(chunk)
                                idx += 1

                method_chunks = _emit_unit_chunks(
                    unit=method,
                    all_symbols=all_symbols,
                    source_bytes=source_bytes,
                    ast_tree=ast_tree,
                    config=config,
                    file_path=file_path,
                    language=language,
                    commit_sha=commit_sha,
                    imports=[],
                    base_index=idx,
                )
                results.extend(method_chunks)
                idx += len(method_chunks)
                cursor = max(cursor, method.end_byte)

            if cursor < unit.end_byte:
                tail_text = source_bytes[cursor : unit.end_byte].decode("utf-8", errors="replace")
                if tail_text.strip():
                    for t_start, t_end in _split_span_by_lines(
                        source_bytes, cursor, unit.end_byte, max_chars=config.max_chars
                    ):
                        chunk = _make_chunk(
                            file_path=file_path,
                            chunk_index=idx,
                            source_bytes=source_bytes,
                            start_byte=t_start,
                            end_byte=t_end,
                            chunk_type="class_body",
                            qualified_name=unit.qualified_name,
                            metadata=base_meta,
                        )
                        if chunk is not None:
                            results.append(chunk)
                            idx += 1
            return results

    # Oversized function/method/declaration: split along AST statement boundaries if available.
    spans: list[tuple[int, int]] = []
    if ast_tree is not None:
        matched_node = _find_node_at_span(ast_tree.root_node, unit.start_byte, unit.end_byte)
        if matched_node is not None:
            spans = _collect_ast_split_spans(source_bytes, matched_node, max_chars=config.max_chars)

    if not spans:
        spans = _split_span_by_lines(
            source_bytes, unit.start_byte, unit.end_byte, max_chars=config.max_chars
        )

    out: list[GeneratedChunk] = []
    total_parts = len(spans)
    for part_idx, (s_byte, e_byte) in enumerate(spans):
        meta = {
            **base_meta,
            "parent_qualified_name": unit.qualified_name,
            "part_index": part_idx + 1,
            "total_parts": total_parts,
        }
        chunk = _make_chunk(
            file_path=file_path,
            chunk_index=base_index + len(out),
            source_bytes=source_bytes,
            start_byte=s_byte,
            end_byte=e_byte,
            chunk_type="oversized_part" if total_parts > 1 else unit.symbol_type,
            qualified_name=unit.qualified_name,
            metadata=meta,
        )
        if chunk is not None:
            out.append(chunk)
    return out


def chunk_parsed_file(
    *,
    file_path: str,
    source_bytes: bytes,
    parsed: ParsedAstResult,
    commit_sha: str,
    config: ChunkConfig,
) -> list[GeneratedChunk]:
    """Generate deterministic AST-aware or fallback chunks for a parsed source file."""
    if not source_bytes or not source_bytes.decode("utf-8", errors="replace").strip():
        return []

    if parsed.parse_status == "parsed_fallback" or not parsed.top_level_units:
        spans = _split_span_by_lines(
            source_bytes,
            0,
            len(source_bytes),
            max_chars=config.max_chars,
            overlap_chars=config.overlap_chars,
        )
        fallback_chunks: list[GeneratedChunk] = []
        for s_byte, e_byte in spans:
            meta: dict[str, Any] = {
                "language": parsed.language,
                "commit_sha": commit_sha,
                "file_path": file_path,
                "parser_config_version": config.parser_config_version,
                "fallback_chunked": True,
            }
            if len(fallback_chunks) == 0 and parsed.imports:
                meta["imports"] = parsed.imports[:25]
            chunk = _make_chunk(
                file_path=file_path,
                chunk_index=len(fallback_chunks),
                source_bytes=source_bytes,
                start_byte=s_byte,
                end_byte=e_byte,
                chunk_type="fallback_text",
                qualified_name=None,
                metadata=meta,
            )
            if chunk is not None:
                fallback_chunks.append(chunk)
        return fallback_chunks

    ordered_units = sorted(parsed.top_level_units, key=lambda u: (u.start_byte, u.end_byte))
    chunks: list[GeneratedChunk] = []
    cursor = 0

    def _emit_gap(gap_start: int, gap_end: int, chunk_type: str) -> None:
        if gap_end <= gap_start:
            return
        gap_text = source_bytes[gap_start:gap_end].decode("utf-8", errors="replace")
        if not gap_text.strip():
            return
        for s_byte, e_byte in _split_span_by_lines(
            source_bytes, gap_start, gap_end, max_chars=config.max_chars
        ):
            meta: dict[str, Any] = {
                "language": parsed.language,
                "commit_sha": commit_sha,
                "file_path": file_path,
                "parser_config_version": config.parser_config_version,
            }
            if len(chunks) == 0 and parsed.imports:
                meta["imports"] = parsed.imports[:25]
            chunk = _make_chunk(
                file_path=file_path,
                chunk_index=len(chunks),
                source_bytes=source_bytes,
                start_byte=s_byte,
                end_byte=e_byte,
                chunk_type=chunk_type,
                qualified_name=None,
                metadata=meta,
            )
            if chunk is not None:
                chunks.append(chunk)

    for unit in ordered_units:
        if unit.start_byte < cursor:
            # Skip duplicate/overlapping top-level span (e.g. multi-spec Go type_declaration).
            continue
        _emit_gap(cursor, unit.start_byte, "module_header" if len(chunks) == 0 else "module_block")
        unit_chunks = _emit_unit_chunks(
            unit=unit,
            all_symbols=parsed.symbols,
            source_bytes=source_bytes,
            ast_tree=parsed.ast_tree,
            config=config,
            file_path=file_path,
            language=parsed.language,
            commit_sha=commit_sha,
            imports=parsed.imports,
            base_index=len(chunks),
        )
        chunks.extend(unit_chunks)
        cursor = max(cursor, unit.end_byte)

    _emit_gap(cursor, len(source_bytes), "module_block")
    return chunks


def chunk_fixed_size_baseline(
    source_bytes: bytes,
    *,
    max_chars: int = 1800,
    overlap_chars: int = 200,
) -> list[tuple[int, int]]:
    """Deterministic fixed-character sliding-window baseline for chunking benchmarks.

    Returns 0-based UTF-8 byte spans `(start_byte, end_byte)` for comparison against
    AST-aware chunking.
    """
    text = source_bytes.decode("utf-8", errors="replace")
    if not text.strip():
        return []

    step = max(1, max_chars - min(overlap_chars, max_chars - 1))
    spans: list[tuple[int, int]] = []
    pos = 0
    while pos < len(text):
        end_pos = min(len(text), pos + max_chars)
        start_byte = len(text[:pos].encode("utf-8"))
        end_byte = len(text[:end_pos].encode("utf-8"))
        if text[pos:end_pos].strip():
            spans.append((start_byte, end_byte))
        if end_pos >= len(text):
            break
        pos += step
    return spans
