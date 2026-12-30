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

# Run offline deterministic suite (zero API charges)
backend/.venv/Scripts/python.exe benchmarks/run_phase3_benchmark.py \
  --dataset benchmarks/eval_dataset.json \
  --output-json benchmarks/results/phase3_retrieval_benchmark.json \
  --output-csv benchmarks/results/phase3_retrieval_benchmark.csv

# Run live Gemini API verification against pallets/itsdangerous (requires GEMINI_API_KEY in .env)
backend/.venv/Scripts/python.exe benchmarks/run_live_gemini_verification.py \
  --generation-model gemini-3.5-flash-lite
```

---

## Measured Phase 3 Results (Post-Remediation, 2026-12-30)

> [!IMPORTANT]
> **Strict Separation of Test Doubles vs. Live Gemini AI:**
> Sections 1–3 below use the offline `deterministic_test` provider (`deterministic_test` feature-hashing vectors and `gemini-helium-test-double`, `human_verified_semantic_correctness = false`) for reproducible CI regressions without paid charges. Live Google Gemini API measurements (`gemini-embedding-001` at `1536d`, `gemini-3.5-flash-lite`, plus direct `gemini-helium` probing) are reported separately in **Section 4**.

### 1. Embedding Deduplication, Throughput & Storage Footprint (`deterministic_test`)

| Repository | Eligible Chunks | Pass 1 Unique Inputs | Pass 1 Batch Requests | Pass 1 Elapsed (ms) | Pass 1 Throughput (chunks/s) | Pass 2 Warm Cache Hits | Pass 2 Provider Requests | Pass 2 Elapsed (ms) | Time Saved on Repeat (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gin-gonic/gin` | 2,405 | 2,405 | 76 | 10,329.75 | 232.82 | 2,405 (100%) | 0 | 2,369.51 | 7,960.24 |
| `pallets/click` | 2,008 | 2,008 | 63 | 6,106.67 | 328.82 | 2,008 (100%) | 0 | 2,135.42 | 3,971.25 |
| `colinhacks/zod` | 7,393 | 7,393 | 232 | 24,346.70 | 303.65 | 7,393 (100%) | 0 | 8,857.10 | 15,489.60 |
| **Total** | **11,806** | **11,806** | **371** | **40,783.12** | — | **11,806 (100%)** | **0** | **13,362.03** | **27,421.09** |

- **Deduplication & Batching**: Batching reduced provider calls from `11,806` single-chunk calls to `371` calls. On warm re-embedding, cached content hashes achieved **100.0% cache hit rate (`11,806/11,806`)**, **`0` provider requests**, and **`27.42 s`** saved.

### 2. Retrieval Optimization: Before-and-After (`held_out`, `n = 45` answerable queries)

`EXPLAIN (ANALYZE, BUFFERS)` on `colinhacks/zod` (`7,393` chunks) identified the pre-remediation `2.33 s` hybrid p95 bottleneck: a correlated `EXISTS (SELECT 1 FROM symbols ...)` SubPlan ran per coarse candidate (~`9,992` probes / ~`43k` buffer hits), `word_similarity` evaluated full chunks across ~`6,667` coarse OR matches, and question stopwords (`Where`) plus file extensions (`.ts`) flooded `ts_or_query`. Refactoring [lexical.py](../backend/src/repolens_api/retrieval/lexical.py) into a materialized two-stage CTE (`matched_chunks` -> capped `top_pool` -> prefix `left(cc.source_text, 1200)` trigram/test-path scoring) improved both speed and precision:

| Mode | Stage | Recall@5 | Recall@10 | MRR | nDCG@10 | Total Med (ms) | Total p95 (ms) | Failed (`R@10=0`) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical` | Pre-remediation (`v1`) | 0.4667 | 0.6444 | 0.3705 | 0.4256 | 515.38 | 2,268.49 | 13 |
| `lexical` | **Post-remediation** | **0.8630** | **0.9074** | **0.8954** | **0.8855** | **153.13** | **539.87** | **1** |
| `dense` (`hnsw`) | Pre-remediation (`v1`) | 0.5963 | 0.6407 | 0.4824 | 0.5099 | 71.92 | 108.60 | 13 |
| `dense` (`hnsw`) | Post-remediation | 0.5963 | 0.6407 | 0.4824 | 0.5099 | **68.71** | **105.27** | 13 |
| `dense_exact` | Post-remediation | 0.5963 | 0.6407 | 0.4824 | 0.5099 | 93.44 | 126.22 | 13 |
| `hybrid` | Pre-remediation (`v1`) | 0.5852 | 0.7407 | 0.4633 | 0.5223 | 582.50 | 2,329.55 | 8 |
| `hybrid` | **Post-remediation** | **0.7519** | **0.8852** | **0.6827** | **0.7141** | **224.00** | **638.39** | **2** |

- **Latency Tradeoff**: Hybrid p95 fell **3.65x** (`2,329.55 ms` -> `638.39 ms`, repeat `614.45 ms`) and lexical p95 fell **4.20x** (`2,268.49 ms` -> `539.87 ms`), with remaining tail latency dominated by multi-term `OR` `tsvector` GIN postings and heap page reads on broad TypeScript/Go queries; snapshot isolation (`snapshot_id = :sid`) remained strict.
- **Development Split (`dev`, `hybrid`, `n = 18` answerable)**: `Recall@5 = 0.6389`, `Recall@10 = 0.8333`, `MRR = 0.7068`, `nDCG@10 = 0.6643`, `median = 223.77 ms`, `p95 = 581.78 ms`, `2` failed queries. Pre-remediation baseline is preserved untouched in [phase3_baseline_v1.json](results/phase3_baseline_v1.json).
- **HNSW vs. Exact Top-10 Overlap**: `1.0000` (100% overlap across all 48 held-out queries).
- **Remaining Held-Out Failures (`hybrid`, `n = 2`)**: `click-eval-03` and `zod-eval-06`. Under offline `deterministic_test` feature-hashing vectors, lexical alone outperforms hybrid on exact identifier queries (`MRR 0.8954` vs `0.6827`), whereas with real semantic Gemini vectors (`retrieval_live_10q` below), hybrid matches lexical's `MRR = 1.0` while recovering semantic-only matches.

### 3. RAG Answerability & Citation Quality (Before-and-After, Offline `deterministic_test`)

| Metric | Pre-Remediation (`held_out`, `n=48`) | Post-Remediation (`held_out`, `n=48`) | Balanced Eval (`answerability_eval.json`, `n=30`) |
| --- | ---: | ---: | ---: |
| Provider | `deterministic_test` | `deterministic_test` | `deterministic_test` |
| Structural Citation Validity | `1.0000 (96/96)` | `1.0000 (86/86)` | `1.0000` |
| Unsupported Claim Rate | `0.0000` | `0.0000` | `0.0000` |
| SSE Streaming Completion | `1.0000` | `1.0000` | — |
| Citation Precision vs Ground Truth | `0.2778` | `0.3889` | — |
| Citation Recall vs Ground Truth | `0.4444` | `0.5630` | — |
| Abstention Recall (Unanswerables) | **`0.0000 (0/3)`** | **`1.0000 (3/3)`** | **`0.8667 (13/15)`** |
| Abstention Precision | `0.0000` | `0.5000` | `1.0000` |
| Answerable Accuracy | `1.0000 (45/45)` | `0.9333 (42/45)` | **`1.0000 (15/15)`** |
| Balanced Accuracy | `0.5000` | **`0.9667`** | **`0.9333`** |
| Confusion Matrix (`TP / FN / FP / TN`) | `0 / 3 / 0 / 45` | `3 / 0 / 3 / 42` | `13 / 2 / 0 / 15` |

- **Balanced Answerability Breakdown (`benchmarks/answerability_eval.json`, `n=30`, offline)**: `answerable 15/15 (1.0)`, `unrelated_topic 3/3 (1.0)`, `nonexistent_symbol 3/3 (1.0)`, `unsupported_claim 3/3 (1.0)`, `ambiguous_question 3/3 (1.0)`, `misleading_premise 1/3 (0.3333)`. The 2 remaining misses (`ans-gin-10`, `ans-zod-10`) reference real repo filenames (`auth.go`, `coerce.ts`) and require semantic inspection by the generation model (verified at **100%** accuracy under live Gemini below).

### 4. Live Gemini End-to-End Verification (`pallets/itsdangerous`, Commit `672971d`)

Executed against real Google Gemini APIs (`benchmarks/run_live_gemini_verification.py`, full sanitized trace in [phase3_live_gemini_verification.json](results/phase3_live_gemini_verification.json)):

- **Account & Dimension Validation**: `client.models.list()` confirmed access to `models/gemini-embedding-001`, `models/gemini-embedding-2`, `models/gemini-helium`, `models/gemini-3.5-flash-lite`, `models/gemini-4-hydrogen`, `models/gemini-4-neon`, and `models/gemini-4-carbon`. Query vectors measured exact `1536` dimensions (`L2 norm = 1.0`), and writing a `768d` vector into a `1536d` snapshot was rejected (`dimension_mismatch_rejected = true`).
- **Live Error Paths**: Invalid embedding key -> `gemini_invalid_credentials` (`401`, redacted); invalid generation key via `_interactions_errors.BadRequestError` -> `gemini_invalid_credentials` (`401`, redacted); nonexistent generation model -> `gemini_model_unavailable` (`502`, `retryable = false`).
- **Live Embedding (`gemini-embedding-001`, `1536d`)**: Pass 1 on `pallets/itsdangerous` (`200` chunks): `7` batch requests, `42,093` tokens, `\$0.006314`, `140.46 s` (including automatic backoff after free-tier `429 RESOURCE_EXHAUSTED` honoring `retryDelay`). Pass 2 warm repeat: **`200 / 200` cache hits (`100%`), `0` provider requests (`0.43 s`, `140.03 s` saved)**.
- **Live Retrieval (`10` answerable queries)**:
  - `lexical`: `R@5 = 1.0000`, `R@10 = 1.0000`, `MRR = 1.0000`, `nDCG@10 = 0.9933`, median `30.84 ms`, p95 `33.62 ms`.
  - `dense` (`HNSW`): `R@5 = 0.9500`, `R@10 = 1.0000`, `MRR = 1.0000`, `nDCG@10 = 0.9924`, median `497.22 ms`, p95 `937.31 ms` (`1.0` top-10 overlap with `dense_exact`).
  - `hybrid` (`RRF k=60`): **`R@5 = 1.0000`, `R@10 = 1.0000`, `MRR = 1.0000`, `nDCG@10 = 0.9933`**, median `560.38 ms`, p95 `1,260.23 ms`.
- **Live Grounded Q&A & Streaming (`gemini-3.5-flash-lite`, `n = 20` balanced: 10 answerable + 10 unanswerable across 5 classes)**:
  - Completed `20 / 20` with `0` errors (`39,329` tokens), SSE streaming `4 / 4` cleanly (`retrieval -> delta -> citations -> done`).
  - Structural Citation Validity: **`1.0000`**; Citation Precision vs Ground Truth: **`0.8167`** (`81.67%`); Citation Recall: **`1.0000`** (`100%`).
  - Balanced Answerability (`20q`): **`answerable_accuracy = 1.0000` (`10/10`)**, **`abstention_recall = 1.0000` (`10/10`)**, **`abstention_precision = 1.0000`**, **`balanced_accuracy = 1.0000`** (`TP=10, FN=0, FP=0, TN=10`), including both misleading-premise checks (`live-its-u09` & `live-its-u10`).
  - Latency: generation median `1,325.27 ms` (p95 `20,120.79 ms`), end-to-end median `2,010.81 ms` (p95 `20,661.50 ms`).
  - Single-query RAG verification against default `gemini-helium` succeeded in `10.22 s` (`146` tokens), though sustained `gemini-helium` runs on the free-tier key hit transient `503 UNAVAILABLE` / high-demand latency spikes (`>20–75 s`), so `gemini-3.5-flash-lite` was used for the full 20-query live evaluation suite and documented alongside `gemini-helium`.
- **Manual Semantic Citation Audit ([manual_citation_review.json](manual_citation_review.json))**: Audited `15 / 15` representative live responses sentence-by-sentence against pinned `pallets/itsdangerous` source lines (`10` answerable + `5` unanswerable across all failure classes): **`15 / 15` passed structural provenance (`100%`) and `15 / 15` achieved full semantic claim support (`0` unsupported claims)**.

---

## Phase 2 Ingestion & Chunking Baseline (`benchmarks/run_phase2_benchmark.py`)

Run `python benchmarks/run_phase2_benchmark.py` for AST throughput and line-based vs Tree-sitter structural chunking comparison from Phase 2 (`v0.2.0`).
