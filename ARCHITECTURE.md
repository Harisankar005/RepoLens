# RepoLens System Architecture

This document defines the target architecture for RepoLens, explicitly distinguishing **Phase 1 (Implemented)** from **Phases 2–5 (Planned)**, along with the Architectural Decision Records (ADRs) and engineering trade-offs behind each choice.

---

## 1. High-Level System Architecture

```text
+-------------------------------------------------------------------------+
|                           Client Browser                                |
|              React 19 + TypeScript + Tailwind CSS (Vite)                |
+------------------------------------+------------------------------------+
                                     | HTTP / SSE (Phase 3+)
                                     v
+-------------------------------------------------------------------------+
|                        FastAPI Control Plane                            |
|  - /health, /ready, /api/v1/system/info (Phase 1)                       |
|  - Ingestion & Job API, Hybrid Search API, RAG API, Graph API (Phase 2+)|
+------------------+-----------------------------------+------------------+
                   |                                   |
                   | Async SQL / pgvector              | Async TCP (Queue/Cache)
                   v                                   v
+----------------------------------+   +----------------------------------+
|     PostgreSQL 16 + pgvector     |   |             Redis 7              |
|  - Repositories & snapshots      |   |  - Ingestion job queue (Streams) |
|  - AST chunks & symbol metadata  |   |  - Job progress & pub/sub        |
|  - Dense embeddings (vector)     |   |  - Query/embedding cache         |
|  - Lexical index (tsvector/trgm) |   +----------------+-----------------+
|  - Dependency edges              |                    |
+------------------+---------------+                    | (Phase 2+)
                   ^                                    v
                   |                   +----------------------------------+
                   +-------------------+      Indexing Worker Pool        |
                                       |  - Git clone / incremental diff  |
                                       |  - Tree-sitter AST chunker       |
                                       |  - Dependency graph extractor    |
                                       |  - Gemini embedding batcher      |
                                       +----------------+-----------------+
                                                        |
                                                        v
                                       +----------------------------------+
                                       |         External Services        |
                                       |  - GitHub (Git / REST API)       |
                                       |  - Google Gemini API (Embeddings |
                                       |    & Grounded Answer Generation) |
                                       +----------------------------------+
```

---

## 2. Phase Scope Boundaries

| Subsystem | Phase 1 (Implemented) | Phases 2–5 (Planned) |
| :--- | :--- | :--- |
| **Control Plane API** | App factory, structured JSON logging, request correlation IDs, secret-safe settings, `/health`, `/ready`, `/api/v1/system/info` | Repository registration, async job orchestration, hybrid search, citation-backed RAG streaming, graph endpoints |
| **Storage Layer** | Dockerized PostgreSQL 16 (`pgvector` + `pg_trgm` enabled at boot), live async readiness probes | Schema migrations (Alembic), repository/commit/file/chunk/edge tables, HNSW & GIN indexes |
| **Queue & Cache** | Dockerized Redis 7, live `PING` readiness probe | Redis Streams consumer groups for indexing jobs, dead-letter handling, embedding cache |
| **Indexing Engine** | Not implemented (intentionally omitted in Phase 1) | Git shallow clone, commit-SHA delta detection, Tree-sitter AST parsing, dependency extraction |
| **Web Frontend** | Accessible React/TS/Tailwind foundation shell connected to live `/health`, `/ready`, and `/api/v1/system/info` | Repo onboarding flow, grounded Q&A workspace with inline code citations, interactive dependency graph |

---

## 3. Architectural Decision Records (ADRs)

### ADR-001: PostgreSQL + `pgvector` over a Standalone Vector Database

- **Decision:** Store relational metadata, lexical search vectors (`tsvector` + `pg_trgm`), dependency edges, and dense embeddings (`vector` with HNSW) inside a single PostgreSQL 16 instance.
- **Alternatives Considered:** Qdrant, Milvus, Weaviate, or Chroma alongside PostgreSQL.
- **Rationale & Trade-offs:**
  - *Pros:* Transactional consistency between code chunks, commit snapshots, dependency edges, and embeddings (no cross-database orphan chunks during incremental re-indexing); single database backup/restore; native SQL joins for metadata-filtered hybrid retrieval.
  - *Cons:* At extreme multi-tenant scale (>50M–100M vectors), a dedicated distributed vector store provides better horizontal sharding. RepoLens mitigates this by isolating repository partitions and keeping the retriever interface abstracted.

### ADR-002: Modular FastAPI Backend + Separate Worker Process (Phase 2+)

- **Decision:** Keep the FastAPI control plane asynchronous and stateless, offloading CPU-heavy Tree-sitter parsing and rate-limited embedding calls to background workers coordinated via Redis.
- **Alternatives Considered:** In-process FastAPI `BackgroundTasks`, or heavyweight Celery/RabbitMQ.
- **Rationale & Trade-offs:**
  - *Pros:* `BackgroundTasks` cannot survive API restarts or scale independently of HTTP traffic; Redis Streams (planned Phase 2) uses infrastructure we already need for caching and progress state.
  - *Cons:* Requires idempotent job design and explicit worker supervision in deployment.

### ADR-003: Tree-sitter AST Chunking over Fixed Token Sliding Windows (Phase 2+)

- **Decision:** Parse source files with Tree-sitter into semantically complete AST units (functions, methods, classes, module headers) before splitting oversized nodes.
- **Alternatives Considered:** Fixed character/token windows with overlap (e.g., 512 tokens / 64 overlap).
- **Rationale & Trade-offs:**
  - *Pros:* Preserves exact symbol boundaries, file paths, and line ranges needed for accurate citations and call/import extraction.
  - *Cons:* Requires per-language Tree-sitter grammar maintenance and a clean fallback chunker for unsupported config/markdown files.

### ADR-004: Hybrid Dense + Lexical Retrieval with RRF (Phase 3+)

- **Decision:** Combine pgvector cosine similarity with PostgreSQL `tsvector` + `pg_trgm` lexical matching via Reciprocal Rank Fusion (RRF).
- **Rationale & Trade-offs:** Code search frequently contains exact identifiers (`UserAuthMiddleware`, `ERR_CONNECTION_REFUSED`) where pure semantic embeddings underperform, alongside conceptual queries where keyword search misses synonyms. RRF requires no score normalization tuning across heterogeneous scoring distributions.

### ADR-005: Strict Secret Isolation & Provider Abstraction

- **Decision:** Validate configuration via `pydantic-settings`, redact sensitive fields from logs and `/api/v1/system/info`, and isolate external API clients (`GEMINI_API_KEY`, `GITHUB_TOKEN`) behind explicit provider interfaces.
- **Rationale & Trade-offs:** Prevents accidental credential leakage in diagnostics and enables deterministic testing with fake/local providers without contaminating production code paths.

### ADR-006: Fail-Closed Readiness Probe (`/ready`)

- **Decision:** Separate `/health` (process liveness: always 200 if the event loop is responsive) from `/ready` (dependency readiness: executes `SELECT 1` + checks `pgvector` extension in PostgreSQL and `PING` in Redis; returns HTTP `503` if any dependency fails).
- **Rationale & Trade-offs:** Orchestrators (Kubernetes, Docker Compose healthchecks) can avoid routing traffic to instances without database/vector capability while avoiding premature restart loops during transient dependency startup.

---

## 4. Security & Reliability Guardrails

- **No committed secrets:** `.env` is gitignored; `.env.example` holds local development defaults only; sensitive settings use `SecretStr`.
- **Bounded probe timeouts:** Readiness checks enforce strict connection/query timeouts (`REPOLENS_DB_CONNECT_TIMEOUT_SECONDS`, `REPOLENS_REDIS_CONNECT_TIMEOUT_SECONDS`) so a hung TCP socket cannot stall `/ready`.
- **Cross-platform event loop compatibility:** Because `uvicorn` and `pytest-asyncio` default to `ProactorEventLoop` on Windows while `psycopg` v3 async requires `SelectorEventLoop`, the PostgreSQL readiness probe transparently falls back to a bounded `asyncio.to_thread` synchronous `psycopg` probe when `ProactorEventLoop` triggers an `InterfaceError`.
- **Structured JSON logging:** Every HTTP request receives an `X-Request-ID` correlation header and emits structured JSON logs with latency and status code, without logging secrets or raw credentials.
