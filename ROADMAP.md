# RepoLens Roadmap

This roadmap tracks implementation across disciplined, verifiable engineering phases. Each phase must be tested, documented, and runnable locally before advancing.

---

## Phase 1 — Project Foundation *(Verified & Complete)*

**Goal:** Establish a production-grade monorepo, local infrastructure, observability primitives, and automated quality gates.

- [x] Monorepo structure (`backend/`, `frontend/`, `infrastructure/`, `tests/`, `benchmarks/`)
- [x] Architecture & ADR documentation (`ARCHITECTURE.md`, `ROADMAP.md`, `AGENTS.md`, `README.md`)
- [x] Docker Compose stack for PostgreSQL 16 + `pgvector` + `pg_trgm` and Redis 7
- [x] FastAPI backend scaffold with `pydantic-settings`, structured JSON logging, request ID middleware, `/health`, `/ready`, and `/api/v1/system/info`
- [x] React + TypeScript + Tailwind CSS frontend shell connected to live health/readiness endpoints
- [x] Linting, formatting, static type checking, unit/integration test harnesses, Playwright E2E, and GitHub Actions CI
- [x] Live infrastructure verification (`pgvector` + Redis readiness HTTP 200, integration suite, and cross-stack Playwright E2E including Windows `ProactorEventLoop` compatibility)

---

## Phase 2 — Repository Ingestion & AST Indexing Engine *(Implemented & Verified)*

**Goal:** Deterministically ingest GitHub repositories and build AST-aware code representations in PostgreSQL.

- [x] Alembic database schema migrations (`repositories`, `snapshots`, `files`, `code_chunks`, `symbols`, `dependency_edges`, `indexing_jobs`)
- [x] Safe GitHub URL validation & shallow repository cloner (with SSRF/NAT64, symlink, traversal, disk/size/timeout guards)
- [x] Tree-sitter AST parser & deterministic structural chunker (Python, JavaScript, TypeScript/TSX, Go + deterministic fallback for text/config)
- [x] Redis Streams asynchronous indexing worker, job status/cancel REST API, and React repository dashboard + file/symbol explorers
- [x] Reproducible indexing & AST-vs-baseline chunking benchmark on pinned open-source reference repositories (`gin-gonic/gin`, `pallets/click`, `colinhacks/zod`)

---

## Phase 3 — Hybrid Retrieval & Citation-Backed RAG

**Goal:** Answer codebase questions accurately with verifiable file, symbol, and line-range citations.

- [ ] Gemini embedding pipeline with batching, rate-limit backoff, and content-hash deduplication
- [ ] Hybrid retriever: pgvector HNSW cosine search + PostgreSQL `tsvector`/`pg_trgm` lexical search fused with RRF
- [ ] Grounded Gemini RAG synthesis enforcing citation verification against retrieved chunk spans
- [ ] Streaming SSE Q&A endpoint and interactive frontend code-citation viewer
- [ ] Retrieval evaluation benchmark (Recall@k, MRR, citation faithfulness)

---

## Phase 4 — Dependency Graph Extraction & Visualization

**Goal:** Extract and visualize structural relationships across modules and symbols.

- [ ] Static import & symbol-reference edge extraction during AST indexing
- [ ] Graph query API (neighborhood, blast-radius / reverse dependencies, cycle detection)
- [ ] Interactive frontend dependency explorer synchronized with Q&A citations

---

## Phase 5 — Incremental Indexing & Production Hardening

**Goal:** Keep indexed repositories synchronized efficiently with minimal recomputation.

- [ ] Git commit-diff incremental indexer (re-parse and re-embed only modified/added blobs; prune deleted paths)
- [ ] GitHub webhook ingestion (HMAC signature verification) + scheduled sync option
- [ ] Rate limiting, OpenTelemetry tracing, and load/latency benchmarking
