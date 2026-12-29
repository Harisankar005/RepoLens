# RepoLens Benchmarks

Reproducible evaluation suite measuring Phase 2 repository indexing throughput, Python-traced and OS-process memory footprint, full structural repeat-run determinism, and AST-aware chunking quality against a deterministic fixed-size baseline.

All results reported here were directly measured by running `benchmarks/run_phase2_benchmark.py` against pinned commit SHAs and live PostgreSQL 16 (`pgvector`). No values are estimated or fabricated.

---

## Hardware, Runtime & Parser Configuration

- **Timestamp (UTC):** `2026-12-29T17:24:12Z`
- **OS / CPU:** Windows 11 (`Windows-11-10.0.26300-SP0`), AMD64 Family 25 Model 68 Stepping 1 (16 logical CPUs)
- **Python / Git:** Python `3.12.7`, `git version 2.56.0.windows.2`
- **Dependencies:** `tree-sitter==0.24.0`, `tree-sitter-python==0.23.6`, `tree-sitter-javascript==0.23.1`, `tree-sitter-typescript==0.23.2`, `tree-sitter-go==0.23.4`, `sqlalchemy==2.1.10`, `psycopg==3.3.11`
- **Chunk Configuration (`ts-0.24-v1`):** `chunk_max_chars = 1800`, `chunk_min_chars = 120`, `chunk_overlap_chars = 200` (used for fallback text/baseline only; AST units have 0 overlap)
- **Memory Measurement Scopes (Reported Separately):**
  - `peak_tracemalloc_mib`: Peak Python-traced heap allocations (`tracemalloc.get_traced_memory()[1]`) during the AST parse + chunk phase (excludes native Tree-sitter C heap and Python interpreter baseline).
  - `peak_process_rss_mib`: OS-level peak process working set / RSS (`K32GetProcessMemoryInfo` on Windows; `resource.getrusage` on POSIX) across the benchmark process.
- **Cold-Clone vs. Local Parse Separation:** Each of the 3 runs per repository performs a fresh shallow fetch of the pinned commit SHA into a clean temporary directory (network-bound `clone_ms` reported separately from CPU-bound `parse_and_chunk_ms` and PostgreSQL `db_persist_ms`).

---

## Measured Indexing Performance (Median of 3 Runs)

Repositories are categorized (`small`, `medium`, `larger`) by **actual measured eligible source volume**, not assumed reputation:

| Tier | Repository & Pinned Commit | License | Lang | Eligible Files (Parsed / Skipped / Failed) | LOC | Source Bytes | Chunks / Symbols | Median Clone (ms) | Median Parse+Chunk (ms) | Median DB Persist (ms) | Median Total (ms) | Parse-and-Chunk Throughput (files/s · MB/s · lines/s) | End-to-End Throughput (files/s) | Peak Memory (`tracemalloc` / Process RSS) |
| :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Small** | [`gin-gonic/gin`](https://github.com/gin-gonic/gin) (`83c3daf6`) | MIT | Go | 134 (134 / 2 / 0) | 31,866 | 923,732 | 2,394 / 1,711 | 2,235.85 (σ=366.81) | 642.89 (σ=355.05) | 576.06 (σ=80.53) | 4,316.76 (σ=1,119.05) | 208.43 · 1.44 MB/s · 49,567.1 | 31.04 | 6.18 MiB / 105.44 MiB |
| **Medium** | [`pallets/click`](https://github.com/pallets/click) (`fb0a8e1a`) | BSD-3-Clause | Python | 231 (231 / 3 / 0) | 41,093 | 1,380,352 | 1,990 / 2,218 | 2,510.72 (σ=432.74) | 1,805.75 (σ=164.59) | 1,004.57 (σ=38.45) | 7,048.83 (σ=2,758.68) | 127.92 · 0.76 MB/s · 22,756.7 | 32.77 | 8.87 MiB / 115.48 MiB |
| **Larger** | [`colinhacks/zod`](https://github.com/colinhacks/zod) (`43ef1883`) | MIT | TypeScript | 691 (691 / 57 / 0) | 132,530 | 5,601,821 | 7,328 / 2,955 | 7,496.17 (σ=5,887.29) | 5,577.40 (σ=1,723.28) | 1,450.97 (σ=492.40) | 19,583.09 (σ=7,402.15) | 123.89 · 1.00 MB/s · 23,761.9 | 35.29 | 16.20 MiB / 153.67 MiB |

- **Determinism Verification:** All 3 runs for every repository produced identical **chunk UID digests** (`repeat_run_deterministic: true`) AND identical **full structural output digests** across all serialized files, chunks (text, offsets, metadata), and extracted symbols (`repeat_run_full_output_deterministic: true`).
- **Explicit Throughput Definitions:**
  - `Parse-and-Chunk Throughput = parsed_ok_files / (parse_and_chunk_ms / 1000)` (CPU-bound AST parsing + chunking only).
  - `End-to-End Throughput = parsed_ok_files / (total_indexing_ms / 1000)` (includes cold network clone, file discovery, AST parse+chunk, and PostgreSQL persistence).

---

## AST-Aware vs. Fixed-Size Baseline Chunking

### Pre-Defined Eligibility & Oversized Rules

- **Eligible Declarations (`<= 1,800` chars):** AST-extracted `function`, `async_function`, `method`, `async_method`, `class`, `interface`, `struct`, `type_alias`, and `enum` declarations whose UTF-8 span fits within `chunk_max_chars` (`<= 1,800` characters).
- **Oversized Declarations (`> 1,800` chars) & Non-Declaration Symbols:**
  - `gin-gonic/gin`: `1,711` extracted symbols = `1,518` eligible declarations + `38` oversized declarations (`1,556` total declarations) + `155` constants/variables.
  - `pallets/click`: `2,218` extracted symbols = `1,969` eligible declarations + `117` oversized declarations (`2,086` total declarations) + `132` constants/variables.
  - `colinhacks/zod`: `2,955` extracted symbols = `2,777` eligible declarations + `178` oversized declarations (`2,955` total declarations) + `0` constants/variables.
  - Both **eligible declaration preservation** (`preserved / eligible`) and **overall declaration preservation** (`preserved / (eligible + oversized)`) are reported below.
- **Interior Boundary Split Metric:** Percentage of chunk `start_byte`/`end_byte` boundaries strictly inside a file (`0 < boundary < len(file)`) that fall strictly inside an eligible declaration (`decl.start_byte < boundary < decl.end_byte`).

### Measured Comparison (AST-Supported Files Only)

| Repository | Eligible Decls / Total Decls (Oversized) | AST Preserved (Eligible / Overall) | Baseline Preserved (Eligible / Overall) | AST Splits Inside Decl | Baseline Splits Inside Decl | AST Chunks (Median / p95 chars) | Baseline Chunks (Median / p95 chars) | Chunk Time AST vs. Baseline (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gin-gonic/gin` | 1,518 / 1,556 (38) | **100.0%** / 97.56% (1,518) | 90.32% / 88.11% (1,371) | **0.0%** (0 / 4,425) | 67.86% (551 / 812) | 2,266 (194.5 / 1,093) | 510 (1,800 / 1,800) | 76.07 vs. 16.97 |
| `pallets/click` | 1,969 / 2,086 (117) | **100.0%** / 94.39% (1,969) | 87.71% / 82.79% (1,727) | **0.0%** (0 / 3,298) | 60.61% (697 / 1,150) | 1,719 (446.0 / 1,731) | 700 (1,800 / 1,800) | 157.03 vs. 27.11 |
| `colinhacks/zod` | 2,777 / 2,955 (178) | **100.0%** / 93.98% (2,777) | 93.52% / 87.88% (2,597) | **0.0%** (0 / 11,362) | 19.56% (783 / 4,004) | 6,171 (256.0 / 1,789) | 2,532 (1,800 / 1,800) | 345.64 vs. 70.79 |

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
