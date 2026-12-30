# RepoLens Benchmarks

Reproducible Phase 2 (ingestion/indexing) and Phase 3 (embeddings, dense/lexical/hybrid retrieval, and citation-backed RAG) benchmark harnesses measured against live PostgreSQL (`pgvector` 1.0.0 + `pg_trgm`).

## Reference Repositories (Pinned Commits)

| Repository | Language | Commit SHA | Eligible Files | Indexed Chunks |
| --- | --- | --- | ---: | ---: |
| `gin-gonic/gin` | Go | `83c3daf63456e7c05774e27678c345cad2f11a8d` | 134 | 2,405 |
| `pallets/click` | Python | `fb0a8e1a6283e5267478120a6cc0a01909fff3b0` | 231 | 2,008 |
| `colinhacks/zod` | TypeScript | `43ef1883df72bf73116cd49c5f9e5be057a6ced1` | 691 | 7,393 |
| **Total** | **3 languages** | — | **1,056** | **11,806** |

---

## Phase 3 Evaluation Dataset (`benchmarks/eval_dataset.json`)

- **Version**: `1.0.0` — 69 manually verified questions (23 per repository), split into **21 development (`dev`)** queries (`18` answerable, `3` unanswerable) and **48 held-out (`held_out`)** evaluation queries (`45` answerable, `3` unanswerable).
- **Categories (7)**: `symbol_lookup`, `implementation_location`, `behavioral_explanation`, `cross_file_relationship`, `configuration_validation`, `error_handling`, and `unanswerable`.
- **Anti-contamination**: `held_out` queries were authored directly from inspected pinned source spans and were never tuned against.
- **Span-Overlap Matching Rule**: A retrieved chunk matches a ground-truth span iff `chunk.file_path == span.file_path` and `min(chunk.end_line, span.end_line) >= max(chunk.start_line, span.start_line)`. Each ground-truth span is credited at most once for Recall@K and nDCG@10.

## Reproducing Phase 3 Benchmarks

```bash
# Ensure PostgreSQL (pgvector) + Redis are running and migrated to head (`0003_phase3_embeddings_search`)
docker compose -f infrastructure/docker-compose.dev.yml up -d
cd backend && .venv/Scripts/alembic upgrade head && cd ..

# Run offline deterministic baseline (zero API charges)
backend/.venv/Scripts/python.exe benchmarks/run_phase3_benchmark.py \
  --dataset benchmarks/eval_dataset.json \
  --output-json benchmarks/results/phase3_retrieval_benchmark.json \
  --output-csv benchmarks/results/phase3_retrieval_benchmark.csv

# Optional: run against paid live Gemini APIs (requires authorized GEMINI_API_KEY in .env)
# backend/.venv/Scripts/python.exe benchmarks/run_phase3_benchmark.py --live-gemini
```

---

## Measured Phase 3 Results (2026-12-30, Offline Deterministic Provider)

> [!NOTE]
> All Phase 3 measurements below were recorded on `Windows-11-10.0.26300-SP0` (16 CPUs, Python `3.12.7`, PostgreSQL 16 + `pgvector` `1.0.0`, `rrf_k=60`, `hnsw_ef_search=80`, index params `m=16, ef_construction=64`) using `deterministic_test` feature-hashing embeddings (`gemini-embedding-001` config, `1536` dimensions, `emb-v1`) and `deterministic_test` RAG test double (`gemini-helium-test-double`), because no `GEMINI_API_KEY` was supplied (`is_live_gemini=false`). Live Gemini retrieval quality and semantic answer correctness remain unverified offline.

### 1. Embedding Deduplication, Throughput & Storage Footprint

| Repository | Eligible Chunks | Pass 1 Unique Inputs | Pass 1 Batch Requests | Pass 1 Elapsed (ms) | Pass 1 Throughput (chunks/s) | Pass 2 Warm Cache Hits | Pass 2 Provider Requests | Pass 2 Elapsed (ms) | Time Saved on Repeat (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gin-gonic/gin` | 2,405 | 2,405 | 76 | 6,563.63 | 366.41 | 2,405 (100%) | 0 | 3,142.15 | 3,421.49 |
| `pallets/click` | 2,008 | 2,008 | 63 | 6,028.97 | 333.06 | 2,008 (100%) | 0 | 2,730.77 | 3,298.21 |
| `colinhacks/zod` | 7,393 | 7,393 | 232 | 23,129.34 | 319.64 | 7,393 (100%) | 0 | 10,790.67 | 12,338.67 |
| **Total** | **11,806** | **11,806** | **371** | **35,721.94** | — | **11,806 (100%)** | **0** | **16,663.59** | **19,058.37** |

- **Deduplication & Batching**: Batching reduced provider calls from `11,806` single-chunk requests to `371` calls (`31.8` chunks/request). Because `build_embedding_cache_key` hashes `(file_path, symbol, chunk_body, model, dim, config_version)`, identical code bodies in different files keep distinct cold cache keys (`0` intra-snapshot cache hits), while re-embedding identical snapshots achieved **100.0% cache hit rate (`11,806/11,806`)**, **`0` provider requests**, and **`19.06 s`** total DB/compute time saved.
- **Database Storage Footprint** (after loading all 3 benchmark repos plus earlier test artifacts): `chunk_embeddings` total relation size `391,872,512` bytes (~373.7 MiB), `ix_chunk_embeddings_hnsw_1536` index size `101,957,632` bytes (~97.2 MiB), `ix_code_chunks_search_tsv_gin` index size `19,251,200` bytes (~18.4 MiB).
- **Projected Gemini List Price Token Accounting**: `2,712,967` estimated total input tokens across `11,806` chunks (~`\$0.4069` at Gemini `\$0.15/1M` batch list pricing, estimated locally rather than billed by provider).

### 2. Held-Out Retrieval Comparison (`held_out`, `n = 45` answerable queries)

| Mode | Vector Search | Recall@5 | Recall@10 | MRR | nDCG@10 | Embed Med (ms) | Dense DB Med (ms) | Lexical DB Med (ms) | Total Med (ms) | Total p95 (ms) | Failed (`R@10=0`) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical` | — | 0.4667 | 0.6444 | 0.3705 | 0.4256 | 0.00 | 0.00 | 515.30 | 515.38 | 2,268.49 | 13 |
| `dense` | `hnsw` | **0.5963** | 0.6407 | **0.4824** | 0.5099 | 0.40 | 71.47 | 0.00 | **71.92** | **108.60** | 13 |
| `dense_exact` | `exact` | 0.5963 | 0.6407 | 0.4824 | 0.5099 | 0.39 | 84.54 | 0.00 | 85.00 | 109.91 | 13 |
| `hybrid` | `hnsw` | 0.5852 | **0.7407** | 0.4633 | **0.5223** | 0.34 | 68.53 | 515.89 | 582.50 | 2,329.55 | **8** |

- **Development Split Reference (`dev`, `hybrid`, `n = 18` answerable)**: `Recall@5 = 0.6944`, `Recall@10 = 0.8611`, `MRR = 0.6454`, `nDCG@10 = 0.6533`, `median = 604.32 ms`, `p95 = 2,384.35 ms`, `1` failed query.
- **HNSW vs Exact Baseline**: Across all 48 held-out queries, `hnsw` (`ef_search=80`) matched `exact` sequential cosine search with **`1.0000` (100%) Top-10 set overlap** and identical `Recall@5`/`Recall@10`/`MRR`/`nDCG@10` while lowering median DB vector latency from `84.54 ms` to `71.47 ms`.
- **Hybrid Tradeoffs (Honest Assessment)**: Even with non-semantic feature-hashing vectors, `hybrid` RRF (`k=60`) raised `Recall@10` by **+9.63 pp over lexical** (`0.7407` vs `0.6444`) and **+10.00 pp over dense** (`0.7407` vs `0.6407`), achieved **1.0000 Recall@10** on `symbol_lookup`, and cut failed queries from **13 down to 8**. However, `dense`-only kept a slight edge in `MRR` (`0.4824` vs `0.4633`) and `Recall@5` (`0.5963` vs `0.5852`) because broad `pg_trgm` lexical candidates occasionally displaced rank-1 dense hits under equal-weight `k=60` fusion, and `hybrid` inherits the `pg_trgm` tail latency (`p95 = 2,329.55 ms` vs dense `108.60 ms`).
- **Repeat-Run Variability (`held_out`, `hybrid`)**: Pass 1 `median = 582.50 ms`, `p95 = 2,329.55 ms`; Pass 2 `median = 580.83 ms`, `p95 = 2,322.86 ms` (<1% median drift).
- **Held-Out Failed Queries (`hybrid`, `Recall@10 = 0`, `n = 8`)**: `gin-eval-09`, `gin-eval-12`, `click-eval-06`, `click-eval-09`, `zod-eval-04`, `zod-eval-06`, `zod-eval-12`, `zod-eval-15` (see `benchmarks/results/phase3_retrieval_benchmark.json` for expected files and actual top-3 retrieved files).

### 3. Mechanically Verified RAG & Streaming Evaluation (`held_out`, `n = 48`)

| Metric | Measured Value | Notes & Scope |
| --- | ---: | --- |
| Provider | `deterministic_test` (`gemini-helium-test-double`) | Offline deterministic double (`human_verified_semantic_correctness = false`) |
| Server-Verified Citation Validity | **1.0000 (`96 / 96`)** | 100% of emitted `[E#]` citations verified against pinned commit + line spans |
| Unsupported Claim Rate | **0.0000 (`0 / 48`)** | Zero non-abstaining responses lacked valid server-verified citations |
| SSE Streaming Completion Rate | **1.0000 (`48 / 48`)** | All `ask/stream` runs delivered `retrieval`, `citations`, and `done` cleanly |
| Citation Precision / Recall vs Ground Truth | `0.2778` / `0.4444` | Reflects test double's blind top-2 chunk selection rather than LLM reasoning |
| Abstention Accuracy (`held_out`, `n=48`) | `0.9375` (`tp=0, fn=3, fp=0, tn=45`) | `0/3` held-out unanswerables (`0/6` across full unanswerable subset) abstained cleanly by test double because framework names (`gin`/`click`/`zod`) overlapped code identifiers; genuine semantic abstention requires live `gemini-helium` |
| End-to-End Answer Latency | Median `578.63 ms`, p95 `2,354.64 ms` | Dominated by `hybrid` retrieval (`generation median = 0.17 ms`) |

### Human / Live-LLM Evaluation Rubric (Pending Authorized API Key)

When live `gemini-helium` credentials are supplied, evaluate responses on a 3-point scale (`0` = unsupported/incorrect, `1` = partially grounded/incomplete, `2` = accurate, concise, completely grounded in cited spans, and properly abstaining when unsupported). Do not treat automated model judges as proof of factual correctness without human inspection.

---

## Phase 2 Ingestion & Chunking Baseline (`benchmarks/run_phase2_benchmark.py`)

Run `python benchmarks/run_phase2_benchmark.py` for AST throughput and line-based vs Tree-sitter structural chunking comparison from Phase 2 (`v0.2.0`).
