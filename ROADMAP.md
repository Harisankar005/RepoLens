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

## Phase 4: Dependency Graph & Code Intelligence (Complete — PR #3 Release-Gate Remediated)

- [x] Tree-sitter multi-language dependency extraction (`python`, `javascript`, `typescript`, `tsx`, `go`) for `imports`, `calls`, `inherits`, and `implements` with internal/external/unresolved classification and source line provenance
- [x] PostgreSQL-backed `graph_nodes` and `graph_edges` (`0004` + `0005` composite snapshot/repository foreign keys, kind-consistency checks, and precomputed snapshot SCC metadata) published atomically with cancellation/deadline enforcement
- [x] Resource-bounded snapshot-scoped graph analysis engine: chunked `IN` batches, keyset cursor pagination, explicit node/edge/depth/time budgets (`found` vs. `not_found` within requested depth vs. `limit_reached` shortest paths), per-SCC edge cycle checks, giant-SCC response caps, and constant-time precomputed SCC metadata retrieval
- [x] Versioned graph REST APIs (`/graph/summary`, `/graph/nodes`, `/graph/neighborhood`, `/graph/dependencies`, `/graph/dependents`, `/graph/paths`, `/graph/impact`, `/graph/cycles`)
- [x] Interactive Dependency Graph Explorer (zoom, pan, node search, edge/language filtering, impact mode, cycles view with local vs. snapshot SCC scope distinction, line-range source links, accessible light/dark themes)
- [x] Bounded, snapshot-isolated graph context integration in RAG Q&A preserving Phase 3 sufficiency and citation verification gates
- [x] Reproducible Phase 4 synthetic, independent 5-language, stratified real-repo sample, synthetic scale, and graph-RAG benchmark harness (`benchmarks/run_phase4_benchmark.py`) and full unit/integration/E2E/Docker verification

## Phase 5: Incremental Sync, Webhooks & Hardening (Complete — `v1.0.0` Release-Gate Remediated)

- [x] Commit-aware incremental Git indexing (`git diff --name-status -M -z`, targeted ancestor verification, compatibility fingerprinting, unchanged file/chunk/AST-hint/embedding reuse, full graph resolver & SCC recomputation, explicit full-rebuild fallbacks, and explicit `target_commit_sha` checkout)
- [x] Atomic snapshot publication with canonical `Repository -> IndexingJob -> Snapshot` lock ordering, transactionally safe worker retry supersession, retention pin protection (`snapshot_retention_pins`), configurable snapshot retention cleanup, and fast `no_change` completion path
- [x] Signed GitHub push/ping webhook ingestion (`POST /api/v1/webhooks/github` with streaming byte limits, constant-time `X-Hub-Signature-256`, canonical URL lookup, savepoint-safe delivery deduplication, remote branch-head verification preserving force-pushes/resets, and queued-job coalescing)
- [x] Unified Phase 5 UI: incremental vs. full-rebuild triggers, commit/snapshot selector scoping Files/Symbols/Graph/Search/Ask/Embeddings, incremental diff & reuse metrics, and `History & Webhooks` management tab
- [x] Hardening & observability: streaming ASGI `RequestHardeningMiddleware` (`api_max_request_bytes` / `webhook_max_payload_bytes`), security headers on all error/success responses, loopback `127.0.0.1` Compose bindings, zero-vulnerability dependency audits, `GET /api/v1/system/metrics`, container healthchecks + `stop_grace_period`, and documented local/private-network deployment requirements
- [x] Reproducible Phase 5 full vs. incremental + source/index vs. deterministic embedding equivalence benchmark suite (`benchmarks/run_phase5_benchmark.py`) and full unit/integration/E2E/Docker/upgrade verification
