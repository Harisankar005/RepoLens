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

## Measured Phase 4 Dependency Graph & Code Intelligence Results (2026-12-30, Post-Remediation)

Reproducible via:

```bash
cd backend && .venv/Scripts/alembic upgrade head && cd ..
backend/.venv/Scripts/python.exe benchmarks/run_phase4_benchmark.py \
  --output-json benchmarks/results/phase4_graph_benchmark.json \
  --output-csv benchmarks/results/phase4_graph_benchmark.csv
```

Measured on Windows 11 (`Python 3.12.7`, `16` CPUs, peak process RSS `479.72 MiB` / `503,025,664` bytes, live PostgreSQL 16 `pgvector`), full output in [phase4_graph_benchmark.json](results/phase4_graph_benchmark.json) (pre-remediation baseline preserved in [phase4_baseline_v1.json](results/phase4_baseline_v1.json)):

### 1. Extraction Evaluation (Before-and-After, Independent 5-Language & Real-Repo Stratified Sample)

> [!NOTE]
> All synthetic and real-repo sample annotations in Phase 4 were authored and verified against pinned source lines by an AI coding agent (`annotator_type: "ai_agent"`, `independent_human_verified: false`).

| Evaluation Suite | TP | FP | FN | Precision | Recall | F1 | Resolution Coverage (Pred) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline v1 Synthetic (Pre-Remediation, 21 ann.) | 20 | 5 | 1 | 0.8000 | 0.9524 | 0.8696 | — |
| Post-Fix on Original 21 Annotations | 21 | 4 | 0 | 0.8400 | **1.0000** | 0.9130 | 1.0000 |
| Post-Fix on Corrected 25 Annotations | **25** | **0** | **0** | **1.0000** | **1.0000** | **1.0000** | 1.0000 |
| Independent 5-Lang Fixture (`graph_independent_eval.json`) | 27 | 1 | 1 | 0.9643 | 0.9643 | 0.9643 | 0.7857 |
| Real-Repo Stratified Sample (`graph_real_sample_eval.json`, 36 edges) | 36 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 | 0.7500 (`27/36` non-ambig/unres) |

- **Audit of Original 1 FN & 5 FP**:
  - **1 FN + 1 FP (Genuine Bug Fixed)**: `import lodash from 'lodash'; lodash.trim(msg)` previously emitted `external:typescript:lodash.default` instead of `external:typescript:lodash.trim` because `default`-import member resolution evaluated `binding.imported_symbol or member`. Fixed generically in `graph/extractor.py`; also fixed qualified `inherits`/`implements` `module_specifier` in `graph/ast_hints.py` (`t.Generic`, `http.ResponseWriter`, `encoding.TextUnmarshaler`) and referenced `variable`/`constant` symbol node promotion.
  - **4 Remaining Original FP (Annotation Gaps)**: `FileWorker.write -> BaseWorker.boot`, `ApiClient.log -> BaseClient.ping`, `Storage -> typing.Protocol`, and `py/base.py -> typing` are all genuine AST edges omitted from the initial 21-edge list.
- **Independent 5-Language Per-Status Breakdown (`python`, `javascript`, `typescript`, `tsx`, `go`)**:
  - `resolved_internal`: `TP=13, FP=0, FN=0` (`P=1.0000, R=1.0000, F1=1.0000`)
  - `resolved_external`: `TP=9, FP=0, FN=0` (`P=1.0000, R=1.0000, F1=1.0000`)
  - `ambiguous`: `TP=1, FP=0, FN=1` (`P=1.0000, R=0.5000, F1=0.6667` — untyped TS `widget.render('ok')` had only one concrete `method` symbol when interface `Renderer.render` is `method_signature`, so static lookup marked it `unresolved` rather than `ambiguous`)
  - `unresolved`: `TP=4, FP=1, FN=0` (`P=0.8000, R=1.0000, F1=0.8889`)
- **Tarjan SCC Cycle Detection & Static Impact Accuracy**: `100%` (`expected_file_cycle_found = true`, `expected_symbol_cycle_found = true`, impact accuracy `1.0000` across `3/3` checks).

### 2. Real-Repository Graph Sizes, Cycles & Per-Operation Performance (Pinned Commits)

**Cycle Scope Definitions:**
- **Total Repository Cycles (`node_type=None`)**: SCCs over all internal nodes (`file` + `symbol`) and all internal edges (`imports`, `calls`, `inherits`, `implements`), including cross-type edges (`file <-> symbol`).
- **File-Level Cycles (`node_type="file"`)**: SCCs restricted strictly to `file` nodes and `file -> file` edges (primarily `imports`).
- **Symbol-Level Cycles (`node_type="symbol"`)**: SCCs restricted strictly to `symbol` nodes and `symbol -> symbol` edges (`calls`, `inherits`, `implements`).

| Repository | Nodes | Edges | Resolution Rate | Cycles (Total / File / Symbol) | Summary p50 / p95 (ms, rows) | Cycles (File) p50 (ms, rows) | Depth-2 NB p50 / p95 (ms, rows) | Deps Out / In p50 (ms) | Shortest Path p50 (ms) | Impact p50 (ms, trunc) |
| --- | ---: | ---: | ---: | --- | --- | --- | --- | --- | --- | --- |
| `pallets/itsdangerous` | 289 | 463 | 70.41% | `0 / 0 / 0` | `14.62 / 27.45` (`46`) | `7.45` (`118`) | `31.77 / 33.68` (`192.3`) | `14.34 / 13.94` | `10.92` | `19.19` (`0/8`) |
| `pallets/click` | 3,201 | 7,165 | 66.06% | `2 / 2 / 0` | `23.70 / 26.76` (`44`) | `41.26` (`748`) | `93.01 / 117.33` (`585.9`) | `30.75 / 61.82` | `16.76` | `100.30` (`6/8`) |
| `gin-gonic/gin` | 2,755 | 9,758 | 64.49% | `1 / 0 / 1` | `24.99 / 26.42` (`40`) | `13.44` (`199`) | `78.86 / 218.22` (`506.4`) | `16.56 / 11.59` | `11.89` | `14.73` (`1/8`) |
| `colinhacks/zod` | 6,788 | 41,300 | 78.58% | `14 / 2 / 12` | `61.68 / 62.57` (`47`) | `170.62` (`5,888`) | `50.60 / 52.57` (`327.8`) | `82.00 / 5.37` | `155.25` | `6.98` (`1/8`) |

### 3. Synthetic High-Degree, Dense & Giant-SCC Scale Benchmarks

| Scenario | Nodes | Edges | Summary p50 (ms, rows) | Cycles Total p50 (ms, trunc) | Depth-2 NB p50 / p95 (ms, rows, trunc) | Shortest Path p50 (ms, statuses) | Impact p50 (ms, trunc) | Peak Alloc (MiB) |
| --- | ---: | ---: | --- | --- | --- | --- | --- | ---: |
| `synthetic_star_hub_1000` | 1,002 | 1,000 | `168.65` (`3,017`) | `43.02` (`0/3`) | `52.13 / 100.74` (`302.8`, `6/6`) | `5.50` (`1 found, 4 not_found, 1 limit_reached`) | `9.44` (`0/6`) | `1.3531` |
| `synthetic_dense_2500` | 100 | 2,500 | `136.35` (`5,115`) | `80.41` (`3/3` cap) | `89.48 / 94.40` (`667.5`, `6/6`) | `8.69` (`5 found`) | `87.09` (`6/6`) | `1.6893` |
| `synthetic_giant_scc_500` | 500 | 1,500 | `148.01` (`3,515`) | `59.94` (`3/3` cap) | `20.90 / 25.26` (`67.0`, `0/6`) | `7.24` (`5 found`) | `21.40` (`0/6`) | `0.7438` |

- **PostgreSQL Graph Storage Overhead (Cumulative Across Benchmark Snapshots in Dev DB, Indexes Included)**:
  - `graph_nodes`: `20,258,816` B heap + `31,391,744` B indexes = **`51,691,520` B (`49.30 MiB` / `51.69 MB`)**
  - `graph_edges`: `103,841,792` B heap + `83,763,200` B indexes = **`187,670,528` B (`178.98 MiB` / `187.67 MB`)**
  - **Combined**: **`239,362,048` B (`228.27 MiB` / `239.36 MB`)**, measured via `pg_total_relation_size` (heap + TOAST + B-tree/GIN indexes).

### 4. Graph-Assisted vs. Ordinary RAG (`10q` Offline + `5q` Bounded Live Gemini + Safety Checks)

- **Offline Dependency Suite (`deterministic_test`, `n = 10` across multi-hop, reverse-dep, inheritance, cyclic, unanswerable)**:
  - Ordinary RAG: `7/8` answerable, `2/2` abstention (`balanced_accuracy = 0.9375`, source file hit `0.7500`), `p50 = 118.25 ms`, `p95 = 197.88 ms`.
  - Graph-Assisted RAG: `7/8` answerable, `2/2` abstention (`balanced_accuracy = 0.9375`, source file hit `0.7500`, `9.6` avg edges injected), `p50 = 137.57 ms`, `p95 = 266.80 ms` (`+19.3 ms` p50 overhead), SSE completed `4/4`.
- **Bounded Live Gemini Evaluation (`gemini-3.5-flash-lite`, `n = 5` on `pallets/itsdangerous` in lexical+graph mode, zero extra embedding charges)**:
  - Ordinary RAG: `2/4` answerable, `1/1` abstention (`balanced_accuracy = 0.7500`, source file hit `0.5000`), `p50 = 1,695.28 ms`, `p95 = 2,786.83 ms`.
  - Graph-Assisted RAG: `2/4` answerable, `1/1` abstention (`balanced_accuracy = 0.7500`, source file hit `0.5000`, `9.6` avg edges injected), `p50 = 1,150.08 ms`, `p95 = 1,284.89 ms`, SSE completed `2/2`.
  - **Honest Trade-Off**: Graph augmentation injects verified 1-hop static context without violating Phase 3 citation or abstention gates, and shows **no recall improvement** when the underlying lexical retriever misses required `[E#]` source chunks because the server citation gate strictly rejects claims unsupported by `[E#]` source excerpts.
- **Safety Isolation Checks**: `cross_snapshot_graph_isolated = true`, `prompt_injection_isolated = true`.

---

## Phase 2 Ingestion & Chunking Baseline (`benchmarks/run_phase2_benchmark.py`)

Run `python benchmarks/run_phase2_benchmark.py` for AST throughput and line-based vs Tree-sitter structural chunking comparison from Phase 2 (`v0.2.0`).

---

## Measured Phase 5 Incremental Indexing, Webhook & Equivalence Results (`2026-12-30`)

Reproducible via:

```bash
cd backend && .venv/Scripts/alembic upgrade head && cd ..
backend/.venv/Scripts/python.exe benchmarks/run_phase5_benchmark.py \
  --runs 5 \
  --live-gemini \
  --output-json benchmarks/results/phase5_incremental_benchmark.json \
  --output-csv benchmarks/results/phase5_incremental_benchmark.csv
```

> [!IMPORTANT]
> **Strict Separation of Test Doubles vs. Live Gemini AI:**
> All multi-run scenario benchmarks below use the offline `deterministic_test` provider (`0` paid API charges). The optional bounded live regression check uses `gemini-3.5-flash-lite` in `lexical_rag_only` mode (`1,087` tokens total) on a 1-file fixture and does not substitute for large-scale human evaluation.

### 1. Logical Equivalence Verification (`all_passed = true`, `8 / 8` Checks Passed, `0` Failures)

Every incremental or fallback run at target commit $T$ was canonicalized across sorted `files`, `code_chunks`, `symbols`, `graph_nodes`, and `graph_edges` (excluding per-snapshot UUIDs/timestamps) and asserted identical to a cold `full` rebuild at $T$:

- **Synthetic Scenarios (`62`-file polyglot corpus)**: `one_file_modification`, `multi_file_modification`, `added_and_deleted_files`, `file_renames`, `dependency_and_module_config_change`, `no_change_update`, and `non_ancestor_commit_fallback` (`history_unavailable` -> explicit `full` fallback) — **7 / 7 canonically equivalent**.
- **Pinned Real-Repository Commit Pair (`pallets/itsdangerous`, `73ad98e8629e67a85bf47a525aa7e5c8489e447c` -> `672971d66a2ef9f85151e53283113f33d642dabd`)**: **`42` reused / `7` reparsed files** (`49` total files, `197` chunks, `169` symbols, `289` graph nodes, `463` graph edges) — **canonically equivalent (`equivalent = true`)**.

### 2. Full vs. Incremental Indexing Scenarios (`deterministic_test`, `5` Runs/Scenario on `62`-File Corpus)

| Scenario | Full Med (ms) | Full p95 (ms) | Inc Med (ms) | Inc p95 (ms) | Files Reused / Reparsed | Chunks Reused / Recomputed | Emb Req (`Full -> Inc`) | Emb Cache Hit Rate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `one_file_modification` | `2,312.55` | `2,604.96` | `2,902.13` | `3,009.15` | `61 / 1` | `120 / 2` | `4 -> 1` | `0.9918` (`121` hits) |
| `multi_file_modification` | `1,941.70` | — | `2,673.59` | — | `58 / 4` | `114 / 8` | `4 -> 1` | `0.9672` (`118` hits) |
| `added_and_deleted_files` | `1,826.38` | — | `2,499.04` | — | `61 / 2` (`63` total) | `120 / 4` | `4 -> 1` | `0.9677` (`120` hits) |
| `file_renames` | `2,084.79` | — | `2,693.93` | — | `61 / 1` | `120 / 2` | `4 -> 1` | `0.9836` (`120` hits) |
| `dependency_and_module_config_change` | `1,867.29` | — | `2,464.20` | — | `60 / 2` | `119 / 3` | `4 -> 1` | `0.9836` (`120` hits) |
| `no_change_update` | `1,873.52` | — | **`864.17`** | `880.29` | **`62 / 0`** | **`122 / 0`** | **`4 -> 0`** | **`1.0000`** |
| `non_ancestor_commit_fallback` | `1,344.35` | — | `1,730.19` | — | Fallback (`history_unavailable`, effective `full`) | — | — | — |
| `cancellation_and_interrupted_update` | — | — | `15.99` (`1` run) | — | Cancelled cleanly | — | — | — |

- **Cancellation Integrity**: `prior_snapshot_preserved = true`, `final_status = "cancelled"`.
- **Signed Webhook-to-Ready Latency (`5` runs)**: Median **`1,758.26 ms`**, p95 **`1,997.37 ms`**.
- **PostgreSQL Storage Footprint**: `1,646,657,536` bytes (`1,570.38 MiB`) cumulative across all 8 tables (`snapshots`, `files`, `code_chunks`, `symbols`, `chunk_embeddings`, `graph_nodes`, `graph_edges`, `webhook_deliveries`) in the benchmark dev database.
- **Honest Speedup Qualification**: On this small 62-file corpus, `no_change_update` achieved a **`2.17x`** wall-clock speedup (`1,873.52 ms` -> `864.17 ms`) and all single/multi-file change scenarios eliminated **75% (`4 -> 1`)** of embedding batch requests with **96.7%–99.2%** embedding cache hits and **93.5%–98.4%** file reuse. However, total wall-clock time for modified small-repo commits (`2,464–2,902 ms`) exceeded cold rebuilds (`1,826–2,313 ms`) due to immutable snapshot persistence, shallow Git diff checks, base snapshot hydration, and full resolver/SCC graph recomputation.
- **Bounded Live Gemini Regression Check (`gemini-3.5-flash-lite`, `lexical_rag_only`)**: `answerable_verified = true` (`verified`), `unanswerable_abstained = true` (`insufficient_evidence`), `total_tokens = 1,087`.

Full raw machine-readable output: [phase5_incremental_benchmark.json](results/phase5_incremental_benchmark.json) and [phase5_incremental_benchmark.csv](results/phase5_incremental_benchmark.csv).
