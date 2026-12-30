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
| `gin-gonic/gin` | 2,405 | 2,405 | 76 | 11,565.17 | 207.95 | 2,405 (100%) | 0 | 5,136.64 | 6,428.53 |
| `pallets/click` | 2,008 | 2,008 | 63 | 8,779.71 | 228.71 | 2,008 (100%) | 0 | 4,008.19 | 4,771.52 |
| `colinhacks/zod` | 7,393 | 7,393 | 232 | 36,180.31 | 204.34 | 7,393 (100%) | 0 | 15,089.49 | 21,090.82 |
| **Total** | **11,806** | **11,806** | **371** | **56,525.19** | — | **11,806 (100%)** | **0** | **24,234.32** | **32,290.87** |

- **Deduplication & Batching**: Batching reduced provider calls from `11,806` single-chunk calls to `371` calls. On warm re-embedding, cached content hashes achieved **100.0% cache hit rate (`11,806/11,806`)**, **`0` provider requests**, and **`32.29 s`** saved.

### 2. Retrieval Optimization: Before-and-After (`held_out`, `n = 45` answerable queries)

`EXPLAIN (ANALYZE, BUFFERS)` on `colinhacks/zod` (`7,393` chunks) identified the pre-remediation `2.33 s` hybrid p95 bottleneck: a correlated `EXISTS (SELECT 1 FROM symbols ...)` SubPlan ran per coarse candidate (~`9,992` probes / ~`43k` buffer hits), `word_similarity` evaluated full chunks across ~`6,667` coarse OR matches, and question stopwords (`Where`) plus file extensions (`.ts`) flooded `ts_or_query`. Refactoring [lexical.py](../backend/src/repolens_api/retrieval/lexical.py) into a materialized two-stage CTE (`matched_chunks` -> capped `top_pool` -> prefix `left(cc.source_text, 1200)` trigram/test-path scoring) improved both speed and precision:

| Mode | Stage | Recall@5 | Recall@10 | MRR | nDCG@10 | Total Med (ms) | Total p95 (ms) | Failed (`R@10=0`) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `lexical` | Pre-remediation (`v1`) | 0.4667 | 0.6444 | 0.3705 | 0.4256 | 515.38 | 2,268.49 | 13 |
| `lexical` | **Post-remediation** | **0.8630** | **0.9074** | **0.8954** | **0.8855** | **162.45** | **521.61** | **1** |
| `dense` (`hnsw`) | Pre-remediation (`v1`) | 0.5963 | 0.6407 | 0.4824 | 0.5099 | 71.92 | 108.60 | 13 |
| `dense` (`hnsw`) | Post-remediation | 0.5963 | 0.6407 | 0.4824 | 0.5099 | **72.47** | **112.79** | 13 |
| `dense_exact` | Post-remediation | 0.5963 | 0.6407 | 0.4824 | 0.5099 | 95.71 | 125.35 | 13 |
| `hybrid` | Pre-remediation (`v1`) | 0.5852 | 0.7407 | 0.4633 | 0.5223 | 582.50 | 2,329.55 | 8 |
| `hybrid` | **Post-remediation** | **0.7519** | **0.8852** | **0.6827** | **0.7141** | **230.60** | **620.84** | **2** |

- **Optimized Lexical vs. Hybrid on Offline Held-Out Dataset**: On the current offline `held_out` dataset (`n = 45`, `deterministic_test` feature-hashing vectors), **optimized `lexical` retrieval outperforms `hybrid` retrieval across all reported metrics** (`Recall@5` `0.8630` vs. `0.7519`, `Recall@10` `0.9074` vs. `0.8852`, `MRR` `0.8954` vs. `0.6827`, `nDCG@10` `0.8855` vs. `0.7141`, median latency `162.45 ms` vs. `230.60 ms`, p95 `521.61 ms` vs. `620.84 ms`, and `1` vs. `2` failed queries). Because `deterministic_test` uses non-semantic feature hashing, fusing noisy dense ranks via RRF (`k=60`) dilutes strong lexical rankings. On the smaller `10`-question live Gemini `pallets/itsdangerous` check (`retrieval_live_10q` below), `hybrid` matched `lexical` (`Recall@5=1.0`, `Recall@10=1.0`, `MRR=1.0`, `nDCG@10=0.9933`), while `lexical` remained faster (`30.84 ms` vs. `560.38 ms` median).
- **Latency Tradeoff**: Hybrid p95 fell **3.75x** (`2,329.55 ms` -> `620.84 ms`, repeat `653.26 ms`) and lexical p95 fell **4.35x** (`2,268.49 ms` -> `521.61 ms`), with remaining tail latency dominated by multi-term `OR` `tsvector` GIN postings and heap page reads on broad TypeScript/Go queries; snapshot isolation (`snapshot_id = :sid`) remained strict.
- **Development Split (`dev`, `hybrid`, `n = 18` answerable)**: `Recall@5 = 0.6389`, `Recall@10 = 0.8333`, `MRR = 0.7068`, `nDCG@10 = 0.6643`, `median = 235.08 ms`, `p95 = 602.40 ms`, `2` failed queries. Pre-remediation baseline is preserved untouched in [phase3_baseline_v1.json](results/phase3_baseline_v1.json).
- **HNSW vs. Exact Top-10 Overlap**: `1.0000` (100% overlap across all 48 held-out queries).
- **Remaining Held-Out Failures (`hybrid`, `n = 2`)**: `click-eval-03` and `zod-eval-06`.

### 3. RAG Answerability & Citation Quality (Before-and-After, Offline `deterministic_test`)

**Confusion Matrix Positive-Class Definition (All Answerability Evaluations):**
- **Positive class (`+`)**: `unanswerable` (`should_abstain = True`), with **predicted positive** = `abstained` (`insufficient_evidence = True`).
- **Negative class (`-`)**: `answerable` (`should_abstain = False`), with **predicted negative** = `answered` (`insufficient_evidence = False`).
- **Labels**: `TP` = unanswerable correctly abstained; `FN` = unanswerable mistakenly answered; `FP` = answerable mistakenly abstained; `TN` = answerable correctly answered.
- **Single-Class Subsets**: Balanced accuracy (`0.5 * (TNR + TPR)`) and negative-class `answerable_accuracy` (`TNR`) are **Not Applicable (`N/A` / `null` in JSON)** on single-class subsets such as `rag_all_unanswerable` (`n = 6`, unanswerable only, `TP=6, FN=0, FP=0, TN=0`).

| Metric | Pre-Remediation (`held_out`, `n=48`) | Post-Remediation (`held_out`, `n=48`) | Unanswerable-Only (`n=6`) | Balanced Eval (`answerability_eval.json`, `n=30`) |
| --- | ---: | ---: | ---: | ---: |
| Provider | `deterministic_test` | `deterministic_test` | `deterministic_test` | `deterministic_test` |
| Structural Citation Validity | `1.0000 (96/96)` | `1.0000 (86/86)` | `1.0000 (0/0)` | `1.0000 (34/34)` |
| Unsupported Claim Rate | `0.0000` | `0.0000` | `0.0000` | `0.0000` |
| SSE Streaming Completion | `1.0000` | `1.0000` | `1.0000` | `1.0000` |
| Citation Precision vs Ground Truth | `0.2778` | `0.3889` | `N/A` | `0.5000` |
| Citation Recall vs Ground Truth | `0.4444` | `0.5630` | `N/A` | `0.8667` |
| Abstention Recall (`TPR`, Unanswerables) | **`0.0000 (0/3)`** | **`1.0000 (3/3)`** | **`1.0000 (6/6)`** | **`0.8667 (13/15)`** |
| Abstention Precision (`PPV`) | `0.0000` | `0.5000` | `1.0000` | `1.0000` |
| Answerable Accuracy (`TNR`) | `1.0000 (45/45)` | `0.9333 (42/45)` | `N/A` (`0` answerable) | **`1.0000 (15/15)`** |
| Balanced Accuracy (`0.5*(TNR+TPR)`) | `0.5000` | **`0.9667`** | `N/A` (single-class) | **`0.9333`** |
| Confusion Matrix (`TP / FN / FP / TN`) | `0 / 3 / 0 / 45` | `3 / 0 / 3 / 42` | `6 / 0 / 0 / 0` | `13 / 2 / 0 / 15` |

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
- **Live Grounded Q&A & Streaming (`gemini-3.5-flash-lite` — development default, `n = 20` balanced: 10 unanswerable [`+`] + 10 answerable [`-`] across 5 failure classes)**:
  - Completed `20 / 20` with `0` errors (`39,329` tokens), SSE streaming `4 / 4` cleanly (`retrieval -> delta -> citations -> done`).
  - Structural Citation Validity: **`1.0000`**; Citation Precision vs Ground Truth: **`0.8167`** (`81.67%`); Citation Recall: **`1.0000`** (`100%`).
  - Balanced Answerability (`20q`, positive class = `unanswerable`): **`answerable_accuracy (TNR) = 1.0000` (`10/10`)**, **`abstention_recall (TPR) = 1.0000` (`10/10`)**, **`abstention_precision (PPV) = 1.0000`**, **`balanced_accuracy = 1.0000`** (`TP=10, FN=0, FP=0, TN=10`), including both misleading-premise checks (`live-its-u09` & `live-its-u10`).
  - **Observed Default-Model Latency & Model Configurability**: `gemini-3.5-flash-lite` was selected as the reliably tested development default (`REPOLENS_GEMINI_GENERATION_MODEL`, preserving configurability for `gemini-helium` and other compatible models), though free-tier live runs still exhibit wide tail latency: generation median `1,325.27 ms` (**p95 `20,120.79 ms`**), end-to-end median `2,010.81 ms` (**p95 `20,661.50 ms`**). Single-query RAG verification against `gemini-helium` succeeded in `10.22 s` (`146` tokens), while sustained `gemini-helium` runs on the free-tier key hit transient `503 UNAVAILABLE` / high-demand latency spikes (`>20–75 s`).
- **AI-Agent-Performed Semantic Citation Audit ([manual_citation_review.json](manual_citation_review.json))**: Performed by an AI coding agent (`reviewer_type: "ai_agent"`, `independent_human_verified: false` — not an independent human verification), inspecting `15 / 15` representative live responses sentence-by-sentence against pinned `pallets/itsdangerous` source lines (`10` answerable + `5` unanswerable across all failure classes): **`15 / 15` passed structural provenance (`100%`) and `15 / 15` achieved agent-assessed semantic claim support (`0` unsupported claims)**.

---

## Measured Phase 4 Dependency Graph & Code Intelligence Results (2026-12-30)

Reproducible via:

```bash
cd backend && .venv/Scripts/alembic upgrade head && cd ..
backend/.venv/Scripts/python.exe benchmarks/run_phase4_benchmark.py \
  --output-json benchmarks/results/phase4_graph_benchmark.json \
  --output-csv benchmarks/results/phase4_graph_benchmark.csv
```

Measured on Windows 11 (`Python 3.12.7`, `16` CPUs, live PostgreSQL 16 `pgvector`), full output in [phase4_graph_benchmark.json](results/phase4_graph_benchmark.json):

### 1. Synthetic Ground-Truth Extraction, Cycle & Impact Accuracy

- **Extraction Precision / Recall (Python, TypeScript, Go, `21` annotated edges)**: `matched = 20 / 21`, **`precision = 0.8000`**, **`recall = 0.9524`**. The `5` extra predicted edges reflect valid secondary extractions (`self.boot()` -> `BaseWorker.boot`, `this.ping()` -> `BaseClient.ping`, `Storage implements typing.Protocol`, `py/base.py imports typing`, `lodash.default`); the `1` missed edge was default-import namespace member `lodash.trim` (classified under `lodash.default`).
- **Tarjan SCC Cycle Detection**: `100%` (`expected_file_cycle_found = true`, `expected_symbol_cycle_found = true`, `1` file cycle + `1` symbol cycle detected).
- **Static Blast-Radius Impact Accuracy**: `1.0000` (`3/3` across `py/base.py`, `ts/contracts.ts`, `go/core/core.go`).

### 2. Real-Repository Graph Construction, Resolution & Traversal Latency (Pinned Commits)

| Repository | Commit SHA | Nodes | Edges | Extract (ms) | Persist (ms) | Resolution Rate | Unresolved / Ambiguous | File Cycles | Depth-1 Med (ms) | Depth-2 Med (ms) | Depth-2 p95 (ms) | Depth-3 p95 (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `pallets/itsdangerous` | `672971d` | 288 | 463 | 77.93 | 387.62 | 70.84% (`197 int / 131 ext`) | 29.16% (`52 / 83`) | 0 | 6.14 | 13.72 | 14.89 | 18.83 |
| `pallets/click` | `fb0a8e1` | 3,204 | 7,164 | 666.15 | 3,745.60 | 65.62% (`3,303 int / 1,398 ext`) | 34.38% (`1,574 / 889`) | 2 | 10.35 | 76.66 | 208.59 | 220.44 |
| `gin-gonic/gin` | `83c3daf` | 2,752 | 9,757 | 881.89 | 3,954.69 | 64.35% (`2,031 int / 4,248 ext`) | 35.65% (`2,260 / 1,218`) | 0 | 10.65 | 110.73 | 195.82 | 191.08 |
| `colinhacks/zod` | `43ef188` | 6,782 | 41,300 | 3,912.58 | 18,269.04 | 78.57% (`8,441 int / 24,010 ext`) | 21.43% (`8,496 / 353`) | 2 | 30.48 | 28.76 | 77.22 | 101.36 |

- **PostgreSQL Storage Overhead (`graph_nodes` + `graph_edges` including indexes)**: `37.62 MB` (`graph_nodes`) + `130.42 MB` (`graph_edges`) = `168.03 MB` total across all benchmark snapshots.
- **Single-Query Analysis Latencies**: Cycle detection `9.44 ms` (`itsdangerous`) – `383.26 ms` (`zod`); Impact analysis `6.85 ms` (`zod`) – `186.27 ms` (`click`); Shortest path `6.22 ms` (`itsdangerous`) – `217.49 ms` (`zod`).

### 3. Graph-Assisted vs. Ordinary RAG (`deterministic_test`, `n = 5` dependency questions)

- **Ordinary RAG**: `5/5` verified answered, median `97.12 ms` (p95 `231.17 ms`).
- **Graph-Assisted RAG**: `5/5` verified answered, `12.0` average bounded static edges injected per query (`60` total), median `113.51 ms` (p95 `275.32 ms`, `+16.4 ms` median overhead). No live paid Gemini calls were run in Phase 4 benchmarking.

---

## Phase 2 Ingestion & Chunking Baseline (`benchmarks/run_phase2_benchmark.py`)

Run `python benchmarks/run_phase2_benchmark.py` for AST throughput and line-based vs Tree-sitter structural chunking comparison from Phase 2 (`v0.2.0`).
