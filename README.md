# RepoLens — Local-First Codebase Intelligence, Dependency Graph & Citation-Backed RAG

RepoLens is an open-source, local-first codebase intelligence platform that shallow-clones public GitHub repositories, builds Tree-sitter AST snapshots and static dependency graphs in PostgreSQL (`pgvector` + `pg_trgm`), generates versioned vector embeddings with content-hash deduplication, fuses dense + lexical search via Reciprocal Rank Fusion (`RRF_K=60`), supports commit-aware incremental indexing and HMAC-verified GitHub webhooks, and answers codebase questions with server-verified inline citations in React 19.

---

## System Architecture

```mermaid
flowchart LR
    U["Developer Browser (React 19 + Vite)"] -->|"HTTP / SSE (REST API)"| API["FastAPI Control Plane (api)"]
    GH["GitHub Push Webhook (HMAC-SHA256)"] -->|"POST /api/v1/webhooks/github"| API
    API -->|"Enqueue / Coalesce Jobs"| RD["Redis Streams"]
    API -->|"Search, Graph, Citations, Metrics"| PG["PostgreSQL 16 (pgvector + pg_trgm)"]
    API -->|"Query Embeddings & Grounded Q&A"| GEM["Google Gemini API (or deterministic_test)"]
    RD -->|"XREADGROUP (Attempt-Fenced Worker)"| WK["Indexing & Embedding Worker (worker)"]
    WK -->|"SSRF-Guarded Git Clone & Diff"| GIT["Git / Tree-sitter AST + Graph Resolver"]
    GIT -->|"Atomic Snapshot & SCC Publication"| PG
    WK -->|"Batch Embeddings + Content-Hash Cache"| GEM
```

---

## Key Capabilities Implemented (Phases 1–5)

1. **SSRF-Hardened Ingestion & Tree-Sitter AST Indexing**: Validates public `https://github.com/<owner>/<repo>` URLs with DNS/NAT64 SSRF guards before spawning non-interactive Git clones; extracts structural chunks and symbols across **Python, JavaScript, TypeScript, TSX, and Go**.
2. **Commit-Aware Incremental Git Indexing (`Phase 5`)**: Compares the latest published snapshot commit against the target commit via `git merge-base --is-ancestor` and `git diff --name-status -M -z`, reuses unchanged files, chunks, AST hints (`files.dependency_hints_json`), and compatible embeddings (matching content hash, model, dimensions, task type, and provider), runs full `_SnapshotResolver` + Tarjan SCC graph recomputation, and falls back explicitly to full rebuilds on incompatible config, missing history, or non-ancestor commits.
3. **Immutable Snapshots, Retention Pins & Atomic Publication**: Preserves completed snapshots with PostgreSQL immutability triggers (`trg_snapshots_immutable_completed`), non-FK lineage references (`parent_snapshot_id`), separate `snapshot_retention_pins`, attempt-token-fenced job publishing, active/pinned/recent snapshot protection, and a fast `no_change` completion path.
4. **Signed GitHub Webhook Ingestion (`POST /api/v1/webhooks/github`)**: Validates `X-Hub-Signature-256` with constant-time comparison on raw request bytes (`503` when unconfigured, `401` on bad signature, `413` over payload limit), ignores untrusted webhook `clone_url` values in favor of registered canonical URLs, deduplicates `delivery_id`, rejects out-of-order commits, and coalesces rapid queued pushes (`uq_indexing_jobs_running_repo` + `uq_indexing_jobs_queued_repo`).
5. **Versioned Hybrid Retrieval & Dependency Graph Intelligence**:
   - Two-stage code-aware lexical CTE (`tsvector` + `pg_trgm` + symbol/path boost), `pgvector` HNSW cosine search (`m=16, ef_construction=64`), and Reciprocal Rank Fusion (`k=60`).
   - PostgreSQL-backed static dependency graph (`graph_nodes` & `graph_edges` with composite snapshot/repository FKs) supporting `imports`, `calls`, `inherits`, and `implements` edges, bounded BFS traversals, shortest-path bounds (`found` vs `not_found` vs `limit_reached`), impact blast radius, and snapshot SCC cycle attribution.
6. **Prompt-Injection-Isolated, Citation-Verified Q&A (`SSE`)**: Frames retrieved code chunks inside `<untrusted_repository_evidence>` and static graph edges inside `<untrusted_static_dependency_graph>`, validates every emitted `[E#]` citation server-side against pinned snapshot line ranges before releasing SSE streams, and abstains cleanly with `insufficient_evidence`.

---

## Application Screenshots

> Captured directly from the running RepoLens React 19 UI + FastAPI backend + PostgreSQL/Redis worker against the E2E polyglot fixture (`deterministic_test`).

### Control Plane Overview & Incremental/Full Sync Status
![RepoLens Control Plane Overview](docs/screenshots/01-dashboard-overview.png)

### Citation-Backed Q&A with Server-Verified Source Citations
![RepoLens Ask Codebase with Verified Citations](docs/screenshots/02-ask-codebase-citations.png)

### Interactive Dependency Graph Explorer & Static Impact Mode
![RepoLens Dependency Graph and Impact Explorer](docs/screenshots/03-dependency-graph.png)

### Snapshot History, Retention Pins & Webhook Delivery Audit Log
![RepoLens Snapshot History and Webhooks](docs/screenshots/04-history-webhooks.png)

---

## Quickstart & Installation

### Option 1: One-Command Full-Stack Docker Compose (Recommended)

Prerequisites: Docker Desktop / Docker Engine with Compose v2.

```bash
cp .env.example .env
# Optional: add GEMINI_API_KEY=... for live Gemini embeddings & Q&A,
# or set REPOLENS_EMBEDDING_PROVIDER=deterministic_test for offline local runs.
docker compose -f infrastructure/docker-compose.yml up --build -d
```

- **Frontend Dashboard**: `http://localhost:3000`
- **Backend OpenAPI Docs**: `http://localhost:8000/docs`
- **Liveness / Readiness / Metrics**: `http://localhost:8000/health`, `http://localhost:8000/ready`, `http://localhost:8000/api/v1/system/metrics`

### Option 2: Local Development (Containerized Postgres + Redis, Host API/Worker/UI)

Prerequisites: Python 3.12+, Node.js 20+, Git, Docker.

```bash
# 1. Start PostgreSQL 16 (pgvector) + Redis
docker compose -f infrastructure/docker-compose.dev.yml up -d

# 2. Setup backend & run Alembic migrations
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head

# 3. Start API (Terminal 1) and Worker (Terminal 2)
uvicorn repolens_api.main:app --reload --port 8000
python -m repolens_api.worker.main

# 4. Start Frontend (Terminal 3)
cd frontend && npm ci && npm run dev
```

---

## Environment Configuration & Optional Credentials

Copy [.env.example](.env.example) to `.env` (never commit `.env`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `REPOLENS_EMBEDDING_PROVIDER` | `gemini` | `gemini` (live Gemini API) or `deterministic_test` (offline CI/eval, zero API spend) |
| `GEMINI_API_KEY` | unset | Optional Google Gemini API key required only when using live Gemini embeddings/Q&A |
| `REPOLENS_EMBEDDING_MODEL` | `gemini-embedding-001` | Embedding model (`gemini-embedding-001` or `gemini-embedding-2`) |
| `REPOLENS_EMBEDDING_DIMENSIONS` | `1536` | Explicit vector dimensions (`< 3072` L2-normalized) |
| `REPOLENS_GEMINI_GENERATION_MODEL` | `gemini-3.5-flash-lite` | Generation model via `aio.interactions.create(..., store=False)` (configurable) |
| `REPOLENS_GITHUB_WEBHOOK_SECRET` | unset | Optional HMAC-SHA256 secret enabling `POST /api/v1/webhooks/github` (`503` if unset) |
| `REPOLENS_SNAPSHOT_RETENTION_COUNT` | `10` | Minimum recent non-active snapshots kept per repository during cleanup |
| `REPOLENS_SNAPSHOT_RETENTION_MAX_AGE_DAYS` | `30` | Maximum age before unpinned old snapshots become eligible for pruning |
| `REPOLENS_API_MAX_REQUEST_BYTES` | `1048576` | HTTP request body cap (`1 MiB`) enforced by middleware |
| `REPOLENS_WEBHOOK_MAX_PAYLOAD_BYTES` | `524288` | GitHub webhook payload cap (`512 KiB`) |

---

## End-to-End Demo Walkthrough

1. **Submit a Repository**: Open `http://localhost:3000`, enter a public GitHub URL (for example `https://github.com/pallets/itsdangerous`), optionally specify a branch/tag, and click **Index Repository**.
2. **Inspect Incremental Sync & Reuse Metrics**: Once indexing reaches `Completed`, view indexed files, extracted AST symbols, language breakdown, and the **Incremental Diff & Reuse Summary** banner (`Full Rebuild`, `Incremental`, or `No Change`).
3. **Trigger Incremental Sync or Pin Snapshots**: Click **Reindex** (`mode="auto"`) or **Full Rebuild** (`mode="full"`), or switch between commits using the header snapshot selector. Open **History & Webhooks** to pin important snapshots against retention pruning or run **Run Retention Cleanup**.
4. **Simulate a Signed Webhook Locally (Optional)**: With `REPOLENS_GITHUB_WEBHOOK_SECRET` set in `.env`, send a signed `push` payload to `POST /api/v1/webhooks/github`; inspect delivery status (`accepted`, `coalesced`, `duplicate`, `out_of_order`, `ignored`) in **History & Webhooks** and `GET /api/v1/system/metrics`.
5. **Explore Dependencies & Citation-Backed Q&A**: Generate/verify embeddings in **Embedding Readiness**, inspect blast radius or cycles in **Dependency Graph**, run hybrid code queries in **Code Search**, and ask questions in **Ask Codebase** with clickable `[E#]` citations and line-highlighted source preview.

---

## Supported Languages & Dependency Types

| Language | File Extensions | Chunk & Symbol Extraction | Dependency Edge Types |
| --- | --- | --- | --- |
| Python | `.py`, `.pyi` | Tree-sitter functions, classes, methods | `imports`, `calls`, `inherits` |
| JavaScript | `.js`, `.jsx`, `.mjs`, `.cjs` | Tree-sitter functions, classes, arrow functions, methods | `imports`, `calls`, `inherits` |
| TypeScript / TSX | `.ts`, `.tsx` | Tree-sitter functions, classes, interfaces, type aliases, methods | `imports`, `calls`, `inherits`, `implements` |
| Go | `.go` | Tree-sitter functions, methods, structs, interfaces | `imports`, `calls`, `implements` (explicit interface assertions + embeddings) |

All edges carry `resolution_status` (`internal`, `external`, `ambiguous`, `unresolved`) and explicit static-analysis limitations are documented in [ARCHITECTURE.md](ARCHITECTURE.md).

---

## Verified Benchmark Results

> [!IMPORTANT]
> Offline CI/harness benchmarks use `deterministic_test` (feature-hash embeddings + deterministic generation double) to avoid paid Gemini charges and are strictly separated from live Gemini API runs. Full methodology, datasets, and per-run artifacts live in [benchmarks/README.md](benchmarks/README.md).

### Phase 5: Incremental vs. Full Indexing & Equivalence (`benchmarks/run_phase5_benchmark.py`)

- **Canonical Logical Equivalence (`8 / 8` Checks Passed, `0` Failures)**: Sorted `files`, `code_chunks`, `symbols`, `graph_nodes`, and `graph_edges` outputs matched cold `full` rebuilds identically across 7 synthetic scenarios (`62`-file polyglot corpus) and the pinned `pallets/itsdangerous` real-repo pair (`73ad98e` -> `672971d`: `42` reused / `7` reparsed files, `49` total files, `197` chunks, `169` symbols, `289` graph nodes, `463` graph edges).
- **Scenario Reuse & Latency (`deterministic_test`, `5` runs/scenario on `62`-file corpus)**:
  - `no_change_update`: **`2.17x`** wall-clock speedup (`1,873.52 ms` full -> **`864.17 ms`** incremental median, `880.29 ms` p95), `62/62` files & `122/122` chunks reused, `4 -> 0` embedding calls (`1.0000` cache hit).
  - Single/multi-file change scenarios (`one_file_modification`, `multi_file_modification`, `added_and_deleted_files`, `file_renames`, `dependency_and_module_config_change`): **`93.5%–98.4%`** file reuse (`58/62`–`61/62`), **`96.7%–99.2%`** embedding cache-hit rate, **`75%` fewer** embedding requests (`4 -> 1`). Note: total small-repo incremental wall-clock (`2,464–2,902 ms`) exceeded cold rebuilds (`1,826–2,313 ms`) due to immutable snapshot persistence, shallow Git history/diff overhead, base snapshot hydration, and full resolver/SCC graph recomputation.
  - `non_ancestor_commit_fallback`: detected `history_unavailable` and fell back cleanly to `full` with `equivalent = true`.
  - `cancellation_and_interrupted_update`: stopped cleanly in `15.99 ms` with `prior_snapshot_preserved = true`.
- **Signed Webhook-to-Ready Latency (`5` runs, offline test provider)**: Median **`1,758.26 ms`**, p95 **`1,997.37 ms`**.
- **Bounded Live Gemini Regression Check (`gemini-3.5-flash-lite`, `lexical_rag_only`, `n = 2` on 1-file fixture)**: `answerable_verified = true`, `unanswerable_abstained = true`, `1,087` tokens total.

### Phases 3 & 4 Summary (`deterministic_test` + Live `pallets/itsdangerous`)

- **Retrieval Optimization (`held_out`, `n = 45` answerable, `deterministic_test`)**: Refactored two-stage lexical CTE reduced lexical p95 latency **`4.35x`** (`2,268.49 ms` -> `521.61 ms`) and hybrid p95 **`3.75x`** (`2,329.55 ms` -> `620.84 ms`); unanswerable abstention recall rose from `0/3` to `3/3` (`100%`, balanced accuracy `0.9667`).
- **Live Gemini End-to-End Verification (`pallets/itsdangerous`, `gemini-embedding-001` `1536d`, `gemini-3.5-flash-lite`, `n = 20` balanced)**: **`1.0000` balanced accuracy** (`10/10` answerable, `10/10` unanswerable abstained), `1.0000` structural citation validity, `4/4` clean SSE streams, and `100%` warm cache hit (`200/200` chunks, `140.03 s` saved). Generation free-tier p95 latency reached `20.12 s`.
- **Dependency Graph Evaluation**: `0.9643` F1 on independent 5-language eval (`27 TP / 1 FP / 1 FN`), `1.0000` F1 on 36-edge real-repo stratified sample (`27/36` resolved), and `12–93 ms` traversal medians across synthetic graphs up to `2,500` edges.

---

## Major Engineering Decisions

- **Per-File AST Hint Caching + Full Resolver/SCC Recomputation (`ADR-016`)**: Unchanged files skip Tree-sitter parsing and reuse `files.dependency_hints_json`, while cross-file resolution (`_SnapshotResolver`) and Tarjan SCC computation always run over the complete snapshot so module/dependency config edits never leave stale edges or inconsistent cycle counts.
- **Immutable Snapshots + Non-FK Parent Lineage + External Retention Pins (`ADR-017`)**: Retaining Phase 2's PostgreSQL trigger (`trg_snapshots_immutable_completed`) prevents post-publish corruption; `snapshots.parent_snapshot_id` omits a FK constraint and pins live in `snapshot_retention_pins`, allowing safe retention cleanup without triggering cascade `UPDATE`s on child snapshots.
- **Partial Unique Indexes for Running vs. Queued Job Coalescing**: Splitting `uq_indexing_jobs_running_repo` and `uq_indexing_jobs_queued_repo` lets webhooks coalesce rapid back-to-back pushes on the same branch into one pending job without disrupting an in-flight indexing run.

---

## Known Deployment & Security Limitations

- **Supported Deployment Model (Local / Single-Operator Only)**: RepoLens **does not implement user authentication, sessions, or multi-tenant RBAC**. Run it strictly locally (`127.0.0.1`) or inside a trusted private network behind your own reverse proxy/authentication layer; never expose it unauthenticated to the public internet.
- **Public Repositories Only**: Only unauthenticated `https://github.com/<owner>/<repo>` clones are supported; private repositories requiring user credentials should not be indexed unless deployed cleanly in a private single-user environment.
- **Shallow History Fallback**: Incremental diffs require ancestor visibility between `base_commit_sha` and `target_commit_sha`. Deep squashes, force-pushes, or shallow-fetch misses intentionally trigger an explicit `full` fallback (`non_ancestor_commit` / `history_unavailable`) rather than guessing diff boundaries.
- **Static Graph Analysis Scope**: Tree-sitter extraction resolves statically inspectable imports, calls, inheritance, and explicit Go interface assertions; runtime DI containers, metaprogramming, and cross-repo dependencies remain `ambiguous`/`unresolved`.

---

## Troubleshooting

- **`/ready` returns `503`**: Verify PostgreSQL (`pgvector`) and Redis containers are running (`docker compose -f infrastructure/docker-compose.dev.yml ps`) and Alembic migrations are at head (`alembic upgrade head`).
- **`POST /api/v1/webhooks/github` returns `503`**: `REPOLENS_GITHUB_WEBHOOK_SECRET` is unset in `.env`. Configure a shared secret or use manual **Reindex** / **Full Rebuild** in the UI.
- **Gemini `401` / `502` / `429` errors**: Check `GEMINI_API_KEY` or switch `REPOLENS_EMBEDDING_PROVIDER=deterministic_test` for zero-cost offline search/indexing verification. Free-tier keys enforce `~30k` TPM embedding quotas.
- **Playwright E2E tests**: Ensure Postgres/Redis are running and `alembic upgrade head` has applied `0006_phase5_incremental_sync` before running `cd tests/e2e && npx playwright test`.

---

## Portfolio Accomplishments (Measured & Verified)

- Built **RepoLens**, a local-first full-stack codebase intelligence platform (`FastAPI`, `PostgreSQL 16` + `pgvector`/`pg_trgm`, `Redis Streams`, `Tree-sitter`, `React 19`), achieving **`100%` canonical equivalence (`8/8` scenarios + pinned `pallets/itsdangerous` commits)**, **`93.5%–98.4%`** file reuse, **`96.7%–99.2%`** embedding cache-hit rate (**`75%`** fewer embedding batch calls), and **`2.17x`** faster no-change syncs (`1,873.5 ms` -> `864.2 ms` median on offline `deterministic_test` `62`-file benchmarks), while cutting hybrid RAG p95 latency **`3.75x`** (`2.33 s` -> `621 ms`) via two-stage PostgreSQL CTEs.
- Engineered an HMAC-SHA256-verified GitHub webhook & attempt-fenced worker pipeline (`POST /api/v1/webhooks/github` with constant-time signature validation, canonical repo resolution, replay deduplication, out-of-order rejection, and queued-job coalescing), delivering **`1,758 ms` median (`1,997 ms` p95)** offline webhook-to-ready indexing alongside immutable snapshot lineage and retention pin protection.
- Designed a static multi-language AST dependency graph (`Python`, `JS/TS/TSX`, `Go`) and prompt-injection-isolated SSE Q&A pipeline with server-side `[E#]` line-span verification, achieving **`0.964` F1** on an independent 5-language eval (`1.000` on a 36-edge real-repo sample), **`1.000` balanced accuracy (`10/10` answerable, `10/10` unanswerable abstained)** on a small `20`-query live `gemini-3.5-flash-lite` evaluation, and **`93.3%`** offline balanced accuracy (`30`-query suite).
