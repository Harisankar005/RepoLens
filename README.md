# RepoLens — Codebase Intelligence, Hybrid Search, Dependency Graph & Citation-Backed RAG

RepoLens is a local-first codebase intelligence platform that clones public GitHub repositories, builds Tree-sitter AST snapshots, dependency graphs, and code-aware indexes in PostgreSQL (`pgvector` + `pg_trgm`), generates versioned vector embeddings with resumable deduplication, fuses dense + lexical retrieval with Reciprocal Rank Fusion (`k=60`), and serves citation-verified answers and interactive dependency exploration via FastAPI, Redis Streams, Gemini APIs, and React 19.

## Features Implemented (Phases 1–4)

- **Repository Ingestion & AST Indexing (`v0.2.0`)**: SSRF-hardened GitHub HTTPS validation, shallow non-interactive Git clones, Tree-sitter AST symbol/chunk extraction (`Python`, `JavaScript`, `TypeScript`, `TSX`, `Go`), Redis Streams workers with attempt-token fencing, and immutable snapshots.
- **Versioned Gemini & Deterministic Embeddings (`gemini-embedding-001`, `1536d`)**: Provider-independent interface, `google-genai` batching/concurrency/backoff+jitter, content-hash deduplication (`chunk_embeddings`), resumable fenced embedding jobs, per-job request/cost budgets, and model-compatibility validation.
- **Hybrid Code Retrieval (`dense` + `lexical` + `RRF`)**:
  - Code-aware lexical search (`tsvector`, `pg_trgm`, camelCase/snake_case splitting, exact symbol and file-path boosts).
  - `pgvector` cosine search supporting dimension-specific partial HNSW indexes (`m=16, ef_construction=64`) with `hnsw.iterative_scan` and exact-scan fallback.
  - Configurable Reciprocal Rank Fusion (`RRF_K=60`) with rank provenance (`dense_rank`, `lexical_rank`, `fused_rank`) and token-budget context packing.
- **Dependency Graph & Code Intelligence (Phase 4)**:
  - Static Tree-sitter extraction of `imports`, `calls`, `inherits`, and `implements` edges across Python, JavaScript, TypeScript, TSX, and Go with internal/external/unresolved classification, confidence scores, and line provenance.
  - Deterministic PostgreSQL `graph_nodes` and `graph_edges` (`0004` + `0005` composite snapshot/repository foreign-key integrity and precomputed SCC metadata) published atomically inside attempt-token-fenced snapshot transactions.
  - Bounded SQL traversal with chunked `IN` clauses, keyset cursor pagination, explicit node/edge/depth/time budgets (distinguishing `found` vs. `not_found` within requested depth vs. `limit_reached` shortest paths), per-SCC cycle edge attribution, giant-SCC response caps, and constant-time precomputed SCC metadata retrieval in graph summaries.
  - Interactive React Graph Explorer with progressive neighborhood loading, zoom/pan, node search, language/edge filtering, impact mode, cycles view (distinguishing local subgraph vs. full-snapshot SCC scope), and source/line navigation.
  - Bounded snapshot-scoped graph context injected into RAG prompts as explicitly marked static inference while preserving Phase 3 sufficiency and citation verification gates.
- **Citation-Backed & Streaming Q&A (SSE)**:
  - Prompt-injection-resistant evidence framing (`<untrusted_repository_evidence>`).
  - Server-side verification of every citation against chunk identity, repository, snapshot commit SHA, file path, symbol, and source line range, plus bounded 1-pass repair and `insufficient_evidence` abstention.
  - Interactive React dashboard for embedding readiness, dense/lexical/hybrid search, dependency graph exploration, streaming Q&A, clickable inline citations, line-highlighted source viewer, and immutable GitHub links.
- **Reproducible Evaluation & Benchmarks**: Phase 3 retrieval/RAG benchmarks (`benchmarks/run_phase3_benchmark.py`, `benchmarks/run_live_gemini_verification.py`, AI-agent-performed semantic citation audit `benchmarks/manual_citation_review.json`) and Phase 4 extraction, cycle, scale, and graph-RAG benchmarks (`benchmarks/run_phase4_benchmark.py`, `benchmarks/graph_independent_eval.json`, `benchmarks/graph_real_sample_eval.json`).

## Selected Models & Configuration

| Setting | Default | Purpose |
| --- | --- | --- |
| `REPOLENS_EMBEDDING_PROVIDER` | `gemini` | `gemini` (live API) or `deterministic_test` (offline CI/eval) |
| `REPOLENS_EMBEDDING_MODEL` | `gemini-embedding-001` | Embedding model (`gemini-embedding-001` or `gemini-embedding-2`) |
| `REPOLENS_EMBEDDING_DIMENSIONS` | `1536` | Explicit vector dimension (with L2 normalization `< 3072`) |
| `REPOLENS_GEMINI_GENERATION_MODEL` | `gemini-3.5-flash-lite` | Reliably tested development default via `aio.interactions.create(..., store=False)` (configurable; e.g. `gemini-helium` also supported). Free-tier live runs observed wide tail latency (median `1.33 s`, p95 `20.12 s`). |
| `REPOLENS_RAG_RRF_K` | `60` | Reciprocal Rank Fusion smoothing constant |
| `REPOLENS_EMBEDDING_MAX_REQUESTS_PER_JOB` | `500` | Safety cap preventing runaway API requests |
| `REPOLENS_EMBEDDING_MAX_ESTIMATED_COST_USD_PER_JOB` | `1.0` | Safety cap on estimated per-job embedding spend |

## API Endpoints (`/api/v1`)

- Indexing & Metadata: `POST /repositories`, `GET /repositories`, `GET /repositories/{id}`, `GET /repositories/{id}/files`, `GET /repositories/{id}/symbols`, `GET /jobs/{job_id}`, `POST /jobs/{job_id}/cancel`
- Dependency Graph: `GET /repositories/{id}/graph/summary`, `GET /repositories/{id}/graph/nodes`, `GET /repositories/{id}/graph/neighborhood`, `GET /repositories/{id}/graph/dependencies`, `GET /repositories/{id}/graph/dependents`, `GET /repositories/{id}/graph/paths`, `GET /repositories/{id}/graph/impact`, `GET /repositories/{id}/graph/cycles`
- Embeddings: `POST /repositories/{id}/embed`, `GET /repositories/{id}/embedding-status`, `GET /embedding-jobs/{job_id}`, `POST /embedding-jobs/{job_id}/cancel`
- Search & Q&A: `POST /repositories/{id}/search`, `POST /repositories/{id}/ask`, `POST /repositories/{id}/ask/stream` (SSE: `retrieval`, `delta`, `citations`, `done`, `error`), `GET /repositories/{id}/chunks/{chunk_id}`
- Probes: `GET /health`, `GET /ready` (fail-closed `503`), `GET /api/v1/system/info`

## Quickstart

### Full Stack via Docker Compose

```bash
cp .env.example .env
# Optional for live Gemini calls: add GEMINI_API_KEY=... to .env
# Or set REPOLENS_EMBEDDING_PROVIDER=deterministic_test in .env for offline mode
docker compose -f infrastructure/docker-compose.yml up --build -d
```

- Frontend Dashboard: `http://localhost:3000`
- Backend OpenAPI Docs: `http://localhost:8000/docs`

### Local Development (Postgres + Redis containers, host API/Worker/Vite)

```bash
docker compose -f infrastructure/docker-compose.dev.yml up -d
cd backend && .venv/Scripts/alembic upgrade head
.venv/Scripts/uvicorn repolens_api.main:app --reload --port 8000
# Separate terminal:
.venv/Scripts/python -m repolens_api.worker.main
# Separate terminal:
cd frontend && npm run dev
```

## Verification & Benchmarks

```bash
# Backend lint, formatting, strict mypy, unit & integration tests
cd backend
ruff check . && ruff format --check . && mypy src tests && pytest tests/unit
RUN_INTEGRATION_TESTS=1 pytest tests/integration -v

# Frontend lint, typecheck, unit tests, build
cd frontend && npm run lint && npm run typecheck && npm test && npm run build

# End-to-end Playwright suite (starts backend, worker, and frontend)
cd tests/e2e && npx playwright test

# Reproducible Phase 3 Retrieval, RAG & Embedding Deduplication Benchmarks (offline double)
python benchmarks/run_phase3_benchmark.py --dataset benchmarks/eval_dataset.json

# Live Gemini Verification (pallets/itsdangerous, requires GEMINI_API_KEY in .env)
python benchmarks/run_live_gemini_verification.py --generation-model gemini-3.5-flash-lite
```

See [benchmarks/README.md](benchmarks/README.md) for the evaluation methodology and measured results, and [ARCHITECTURE.md](ARCHITECTURE.md) for ADRs, prompt-injection defenses, privacy disclosures, and known limitations.
