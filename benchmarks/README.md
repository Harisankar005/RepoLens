# RepoLens Benchmarks

Reproducible evaluation suite measuring Phase 2 repository indexing throughput, memory footprint, repeat-run determinism, and AST-aware chunking quality against a deterministic fixed-size baseline.

All results reported here were directly measured by running `benchmarks/run_phase2_benchmark.py` against pinned commit SHAs and live PostgreSQL 16 (`pgvector`). No values are estimated or fabricated.

---

## Hardware, Runtime & Parser Configuration

- **Timestamp (UTC):** `2026-12-29T17:05:35Z`
- **OS / CPU:** Windows 11 (`Windows-11-10.0.26300-SP0`), AMD64 Family 25 Model 68 Stepping 1 (16 logical CPUs)
- **Python / Git:** Python `3.12.7`, `git version 2.56.0.windows.2`
- **Dependencies:** `tree-sitter==0.24.0`, `tree-sitter-python==0.23.6`, `tree-sitter-javascript==0.23.1`, `tree-sitter-typescript==0.23.2`, `tree-sitter-go==0.23.4`, `sqlalchemy==2.1.10`, `psycopg==3.3.11`
- **Chunk Configuration (`ts-0.24-v1`):** `chunk_max_chars = 1800`, `chunk_min_chars = 120`, `chunk_overlap_chars = 200` (used for fallback text/baseline only; AST units have 0 overlap)
- **Memory Measurement Scope:** Peak Python allocations traced via `tracemalloc.get_traced_memory()[1]` during the AST parse + chunk phase.
- **Cold-Clone vs. Local Parse Separation:** Each of the 3 runs per repository performs a fresh shallow fetch of the pinned commit SHA into a clean temporary directory (network-bound `clone_ms` reported separately from CPU-bound `parse_and_chunk_ms` and PostgreSQL `db_persist_ms`).

---

## Measured Indexing Performance (Median of 3 Runs)

Repositories are categorized (`small`, `medium`, `larger`) by **actual measured eligible source volume**, not assumed reputation:

| Tier | Repository & Pinned Commit | License | Lang | Eligible Files (Parsed / Skipped / Failed) | LOC | Source Bytes | Chunks / Symbols | Median Clone (ms) | Median Parse+Chunk (ms) | Median DB Persist (ms) | Median Total (ms) | Parse Throughput (files/s · MB/s · lines/s) | Peak `tracemalloc` (MiB) |
| :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Small** | [`gin-gonic/gin`](https://github.com/gin-gonic/gin) (`83c3daf6`) | MIT | Go | 134 (134 / 2 / 0) | 31,866 | 923,732 | 2,394 / 1,711 | 1,753.99 (σ=102.69) | 657.53 (σ=20.93) | 548.28 (σ=49.30) | 4,025.95 (σ=289.96) | 203.79 · 1.40 MB/s · 48,463.3 | 6.18 |
| **Medium** | [`pallets/click`](https://github.com/pallets/click) (`fb0a8e1a`) | BSD-3-Clause | Python | 231 (231 / 3 / 0) | 41,093 | 1,380,352 | 1,990 / 2,218 | 2,247.65 (σ=3,316.70) | 870.76 (σ=510.35) | 600.04 (σ=235.91) | 6,517.15 (σ=2,839.69) | 265.29 · 1.59 MB/s · 47,192.1 | 8.94 |
| **Larger** | [`colinhacks/zod`](https://github.com/colinhacks/zod) (`43ef1883`) | MIT | TypeScript | 691 (691 / 57 / 0) | 132,530 | 5,601,821 | 7,328 / 2,955 | 3,490.68 (σ=655.18) | 3,558.39 (σ=1,850.63) | 1,414.30 (σ=553.77) | 14,078.55 (σ=4,398.77) | 194.19 · 1.57 MB/s · 37,244.4 | 16.20 |

- **Repeat-Run Determinism:** All 3 repositories produced **identical** SHA-256 chunk UID digests across all 3 runs (`repeat_run_deterministic: true`).
- **Throughput Formula:** `Parse Throughput = successfully_parsed_files / (parse_and_chunk_ms / 1000)` (end-to-end throughput including network clone, discovery, and DB persistence is `33.28`, `35.44`, and `49.08` files/s respectively, recorded in the raw JSON/CSV).

---

## AST-Aware vs. Fixed-Size Baseline Chunking

### Pre-Defined Eligibility & Oversized Rules

- **Eligible Declarations:** AST-extracted `function`, `async_function`, `method`, `async_method`, `class`, `interface`, `struct`, `type_alias`, and `enum` nodes whose UTF-8 span fits within `chunk_max_chars` (`<= 1,800` characters).
- **Oversized Declarations (`> 1,800` chars):** Excluded from the single-chunk preservation denominator (because no 1,800-character fixed window can contain them unsplit) and reported separately (`38` in `gin`, `117` in `click`, `178` in `zod`). AST chunking splits oversized classes into header + intact methods and splits oversized functions along inner AST statements.
- **Interior Boundary Split Metric:** Percentage of chunk `start_byte`/`end_byte` boundaries strictly inside a file (`0 < boundary < len(file)`) that fall strictly inside an eligible declaration (`decl.start_byte < boundary < decl.end_byte`).

### Measured Comparison (AST-Supported Files Only)

| Repository | Eligible Decls (Oversized Excluded) | AST Preserved Decls | Baseline Preserved Decls | AST Splits Inside Decl | Baseline Splits Inside Decl | AST Chunks (Median / p95 chars) | Baseline Chunks (Median / p95 chars) | Chunk Time AST vs. Baseline (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gin-gonic/gin` | 1,518 (38) | **100.0%** (1,518) | 90.32% (1,371) | **0.0%** (0 / 4,425) | 67.86% (551 / 812) | 2,266 (194.5 / 1,093) | 510 (1,800 / 1,800) | 69.99 vs. 16.28 |
| `pallets/click` | 1,969 (117) | **100.0%** (1,969) | 87.71% (1,727) | **0.0%** (0 / 3,298) | 60.61% (697 / 1,150) | 1,719 (446.0 / 1,731) | 700 (1,800 / 1,800) | 80.66 vs. 12.67 |
| `colinhacks/zod` | 2,777 (178) | **100.0%** (2,777) | 93.52% (2,597) | **0.0%** (0 / 11,362) | 19.56% (783 / 4,004) | 6,171 (256.0 / 1,789) | 2,532 (1,800 / 1,800) | 793.40 vs. 181.59 |

---

## Reproduction & Raw Outputs

- Raw JSON: [`benchmarks/results/phase2_indexing_benchmark.json`](./results/phase2_indexing_benchmark.json)
- Raw CSV: [`benchmarks/results/phase2_indexing_benchmark.csv`](./results/phase2_indexing_benchmark.csv)

Reproduce with PostgreSQL running (`docker compose -f infrastructure/docker-compose.dev.yml up -d` and `alembic upgrade head`):

```bash
# Windows PowerShell:
backend\.venv\Scripts\python.exe benchmarks\run_phase2_benchmark.py --runs 3

# Linux/macOS:
backend/.venv/bin/python benchmarks/run_phase2_benchmark.py --runs 3

# Parse-only (no Postgres persistence timing):
backend/.venv/bin/python benchmarks/run_phase2_benchmark.py --runs 3 --no-db
```
