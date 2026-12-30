# RepoLens Roadmap

Each phase is built strictly incrementally and verified against real running services and automated tests before moving forward.

## Phase 1: Architecture, Tooling & Control-Plane Foundation (Complete)

- [x] Monorepo structure (`backend/`, `frontend/`, `infrastructure/`, `tests/`, `benchmarks/`)
- [x] FastAPI service with secret-safe `Settings` (`SecretStr`), structured JSON logs, and `X-Request-ID` tracing
- [x] PostgreSQL 16 + `pgvector` + Alembic migration framework (`0001_phase1_foundation`)
- [x] Redis connection management and health/readiness probes (`/health`, `/ready` fail-closed `503`)
- [x] React 19 + TypeScript + Vite + Tailwind CSS dashboard consuming `/api/v1/system/info`
- [x] Docker Compose production and development workflows + GitHub Actions CI + Playwright E2E

## Phase 2: Repository Ingestion, AST Parsing & Job Worker (Complete — `v0.2.0`)

- [x] GitHub HTTPS canonical URL normalization and branch/tag/SHA ref validation
- [x] DNS/NAT64 SSRF protections before spawning `git` processes
- [x] Isolated shallow clone (`--depth=1`) with credential non-persistence and repository size limits
- [x] Tree-sitter AST parsing (`python`, `javascript`, `typescript`, `tsx`, `go`) and deterministic structural chunking
- [x] Redis Streams consumer-group worker (`IndexingWorkerRunner`), attempt-token fencing, heartbeats, cancellation, and stale job recovery
- [x] Atomic snapshot publication (`repositories`, `snapshots`, `files`, `code_chunks`, `symbols`, `indexing_jobs`)
- [x] Frontend repository submission, job progress tracker, language breakdown, symbol/file explorer, and benchmark harness

## Phase 3: Hybrid Retrieval & Citation-Backed RAG (Complete)

- [x] Gemini embedding provider (`gemini-embedding-001` 1536d & `gemini-embedding-2` validation) with batching, bounded concurrency, backoff+jitter, and secret sanitization
- [x] Versioned `chunk_embeddings` table, partial dimension-specific `pgvector` HNSW indexes, `embedding_jobs`, and `snapshot_embedding_states` (`0003_phase3_embeddings_search`)
- [x] Content-hash embedding deduplication, resumable fenced `EmbeddingPipeline`, and per-job request/cost budgets
- [x] PostgreSQL code-aware lexical retrieval (`tsvector` + `pg_trgm` + exact symbol/path boost) and `pgvector` HNSW/exact cosine retrieval
- [x] Reciprocal Rank Fusion (`k=60`), deterministic tie-breaking, and token-budget context construction
- [x] Citation-backed RAG (`GeminiGenerationProvider` on `aio.interactions.create`), prompt-injection isolation (`<untrusted_repository_evidence>`), server-side span verification, bounded repair/abstention, and SSE streaming Q&A
- [x] Versioned retrieval & Q&A endpoints (`/embed`, `/embedding-status`, `/embedding-jobs/{job_id}`, `/search`, `/ask`, `/ask/stream`, `/chunks/{chunk_id}`)
- [x] Interactive Search, Streaming Q&A, clickable citations, line-highlighted source viewer, and immutable GitHub links
- [x] 69-question verified evaluation dataset (`dev` + `held_out`), 30-question balanced answerability dataset, two-stage lexical CTE performance optimization, live Gemini end-to-end verification + AI-agent-performed semantic citation audit, and full unit/integration/E2E coverage

## Phase 4: Code Intelligence Graph & Impact Analysis (Next)

- [ ] Tree-sitter / static call-graph and import-dependency edge extraction across indexed snapshots
- [ ] Postgres recursive CTE / graph traversal queries for caller/callee and blast-radius exploration
- [ ] Interactive repository architecture and symbol dependency graph visualization

## Phase 5: Incremental Sync, Multi-Repo Scale & Hardening (Planned)

- [ ] Incremental Git diff ingestion and webhook-triggered selective re-embedding
- [ ] Multi-repository workspace search and quota/tenant governance
- [ ] Production observability dashboards and automated benchmark regression gates
