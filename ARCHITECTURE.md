# RepoLens System Architecture

This document defines the architecture of RepoLens, explicitly distinguishing **Implemented (Phases 1–2)** from **Planned (Phases 3–5)**, along with the Architectural Decision Records (ADRs) and engineering trade-offs behind each choice.

---

## 1. High-Level System Architecture

```text
+-------------------------------------------------------------------------+
|                           Client Browser                                |
|              React 19 + TypeScript + Tailwind CSS (Vite)                |
+------------------------------------+------------------------------------+
                                     | HTTP (Polling active jobs in Phase 2)
                                     v
+-------------------------------------------------------------------------+
|                        FastAPI Control Plane                            |
|  - /health, /ready, /api/v1/system/info (Phase 1 + schema/worker diag)  |
|  - /api/v1/repositories, /api/v1/jobs (Phase 2 Implemented)             |
|  - Hybrid Search API, RAG SSE API, Graph API (Phases 3-5 Planned)       |
+------------------+-----------------------------------+------------------+
                   |                                   |
                   | SQLAlchemy 2.0 + psycopg v3       | Redis Streams (XADD)
                   v                                   v
+----------------------------------+   +----------------------------------+
|     PostgreSQL 16 + pgvector     |   |             Redis 7              |
|  - repositories & snapshots      |   |  - Stream: repolens:indexing:jobs|
|  - files, code_chunks, symbols   |   |  - Consumer group & XAUTOCLAIM   |
|  - dependency_edges (Phase 4)    |   |  - Cancel flags & worker heartbeats|
|  - indexing_jobs (authoritative) |   +----------------+-----------------+
|  - embedding vector (Phase 3)    |                    |
+------------------+---------------+                    v
                   ^                   +----------------------------------+
                   |                   |      Indexing Worker Pool        |
                   +-------------------+  - URL/ref & SSRF network guard  |
                                       |  - Isolated shallow Git clone    |
                                       |  - File filter & SHA-256 hashing |
                                       |  - Tree-sitter AST parser/chunker|
                                       |  - Atomic snapshot publisher     |
                                       +----------------------------------+
```

---

## 2. Phase Scope Boundaries

| Subsystem | Implemented (Phases 1–2) | Planned (Phases 3–5) |
| :--- | :--- | :--- |
| **Control Plane API** | Health/readiness probes, redacted `/api/v1/system/info` with Alembic & worker diagnostics, repository submission/listing/detail/files/symbols/reindex, job status/cancel | Hybrid search, citation-backed RAG SSE streaming, dependency graph API, GitHub webhook ingestion |
| **Storage Layer** | Alembic migrations (`0001_phase2_indexing`), 7 tables (`repositories`, `snapshots`, `files`, `code_chunks`, `symbols`, `dependency_edges`, `indexing_jobs`), immutable completed-snapshot trigger, unfixed `vector` & `tsvector` columns | Populated `embedding` vectors + HNSW index, populated `search_tsv` + GIN index, populated `dependency_edges` |
| **Queue & Worker** | Redis Streams (`repolens:indexing:jobs`) + consumer group, atomic Postgres claiming (`FOR UPDATE SKIP LOCKED`), exponential retry backoff, stale-job recovery, DB-to-Redis reconciliation, cooperative cancellation | Embedding batch worker stage, incremental commit-diff delta worker |
| **Ingestion & AST Engine** | HTTPS GitHub URL/ref validation, DNS/NAT64 SSRF guard, shallow no-hooks clone, path-traversal/symlink/binary guards, Tree-sitter (`0.24.0`) Python/JS/TS/TSX/Go + deterministic fallback chunking | Cross-file import/call edge resolution, diff-only re-parsing |
| **Web Frontend** | Live diagnostics, GitHub repo submission form, active job polling, repository metrics, language distribution, accessible File & Symbol explorers | Citation-linked RAG Q&A workspace, interactive dependency graph explorer |

---

## 3. Phase 2 Indexing Pipeline & Worker Lifecycle

### 9-Stage Pipeline

1. **Validate & Normalize (`api` & `worker`):** Canonicalize `https://github.com/<owner>/<repo>` and validate optional `branch_or_ref` against Git option-injection and refspec rules.
2. **Persist Authoritative Job (`api`):** Upsert `repositories` and insert `indexing_jobs` (`status='queued'`), enforcing a PostgreSQL partial unique index (`uq_indexing_jobs_active_repo`) to reject concurrent active jobs with `409 Conflict`.
3. **Dispatch via Redis (`api`):** Enqueue `job_id` to Redis Stream `repolens:indexing:jobs`. If Redis is temporarily unreachable after DB commit, the API still returns `202 Accepted` (`queue_dispatched: false`) and the worker's periodic DB-to-Redis reconciliation loop dispatches the orphaned `queued` job.
4. **Clone Repository (`worker`):** Resolve `github.com` DNS and verify all IPs are public (unwrapping RFC 6052 NAT64 prefixes), then execute argument-list `git clone --depth 1 --single-branch --no-tags --no-recurse-submodules` inside an isolated temporary workspace with `GIT_TERMINAL_PROMPT=0`, `GIT_ALLOW_PROTOCOL=https`, empty `core.hooksPath`, `core.symlinks=false`, `http.followRedirects=false`, and `GIT_LFS_SKIP_SMUDGE=1`.
5. **Discover Eligible Files (`worker`):** Traverse checkout with `followlinks=False`, reject symlinks and path escapes, exclude `.git`/dependency/build/lock/binary files, compute SHA-256 hashes, and enforce hard limits on file count (`5,000`), individual file size (`512 KiB`), and total indexed text (`50 MiB`).
6. **Parse Source Files (`worker`):** Parse Python, JavaScript, TypeScript, TSX, and Go with Tree-sitter; fall back to deterministic text chunking for non-AST textual files; mark syntax-error AST files as `partial_ast` while preserving valid declarations.
7. **Extract Symbols & Generate Chunks (`worker`):** Emit hierarchical symbols (`scope`, `qualified_name`, `signature`, `docstring`, 1-based inclusive line spans, 0-based UTF-8 byte spans) and deterministic non-overlapping AST chunks (splitting oversized classes into header + methods and oversized functions along inner AST statements).
8. **Persist Immutable Snapshot (`worker`):** Within a single PostgreSQL transaction, insert `files`, `code_chunks`, and `symbols` under a `snapshots` row, flip `snapshots.status = 'completed'`, update `repositories.latest_snapshot_id`, and transition `indexing_jobs.status = 'completed'`. A `BEFORE UPDATE` PostgreSQL trigger (`trg_snapshots_immutable_completed`) prevents mutation of any completed snapshot.
9. **Finalize & Clean Workspace (`worker`):** Guaranteed recursive workspace deletion (`onexc` read-only `.git` pack cleanup) on success, failure, timeout, or cooperative cancellation.

### Delivery Semantics, Ownership Fencing & Failure Recovery

- **Delivery Guarantee:** **At-least-once** Redis Streams delivery paired with **idempotent PostgreSQL atomic claiming** (`SELECT ... FOR UPDATE SKIP LOCKED`) and **job-attempt ownership fencing** (`attempt_token` UUID).
- **Attempt Ownership Fencing:** Every `claim_job` issues a fresh `attempt_token` UUID stored on `indexing_jobs`. All progress updates, heartbeats, failure/retry transitions, cancellation finalizations, and atomic snapshot publications require `(id = job_id AND status = 'running' AND attempt_token = token)`. Stale, timed-out, or superseded attempts raise `StaleAttemptError` and cannot modify job state or overwrite `repositories.latest_snapshot_id`. Snapshot publication locks `indexing_jobs FOR UPDATE` and verifies both `attempt_token` and `cancel_requested = false` within the same transaction before inserting any snapshot rows.
- **Deadline & Cancellation Propagation:** Each attempt carries an `AttemptControl` (`threading.Event` + monotonic deadline) propagated into Git subprocess `proc.kill()`, `discover_eligible_files` per-entry checks, per-file AST parse checks, and PostgreSQL `SET LOCAL statement_timeout` during persistence. Note: `git clone` is hard-killed as an isolated OS subprocess, whereas in-process Tree-sitter C parsing on a single bounded file (`<= 512 KiB`) completes at the next file boundary if a timeout fires mid-call while `attempt_token` fencing guarantees zero late writes.
- **Independent Maintenance Loop:** `IndexingWorkerRunner` runs `_maintenance_loop` (worker Redis heartbeats, stale-job recovery, DB-to-Redis reconciliation) independently of the semaphore-bounded `_consumer_loop`, ensuring heartbeats and recovery continue even when all concurrency slots are occupied.
- **Transient vs. Permanent Failures:** Infrastructure failures (clone timeouts, transient network errors, worker crashes) trigger exponential backoff retries up to `max_attempts`; validation errors, SSRF blocks, repository-not-found errors, and limit violations fail immediately (`retryable=false`).
- **Stale-Job Recovery:** Worker heartbeats update `indexing_jobs.heartbeat_at`. Expired running jobs are recovered via `recover_stale_jobs`, clearing `attempt_token` to fence out the dead worker and marking any incomplete `'indexing'` snapshot `'failed'` while leaving `repositories.latest_snapshot_id` pointing to the prior successful snapshot.

---

## 4. Database Schema & Provenance Conventions

- **Tables:** `repositories`, `snapshots`, `files`, `code_chunks`, `symbols`, `dependency_edges`, `indexing_jobs`.
- **Line Numbers:** 1-based inclusive (`start_line >= 1`, `end_line >= start_line`).
- **Byte Offsets:** 0-based UTF-8 byte offsets where `start_byte` is inclusive and `end_byte` is exclusive (`source_bytes[start_byte:end_byte].decode("utf-8") == source_text`).
- **Phase 3 Readiness:** `code_chunks.embedding` uses an unfixed pgvector `vector` type without selecting an arbitrary embedding dimension, alongside `code_chunks.search_tsv` (`tsvector`).

---

## 5. Architectural Decision Records (ADRs)

### ADR-001: PostgreSQL + `pgvector` over a Standalone Vector Database
*(Unchanged from Phase 1 — single transactional store for metadata, lexical vectors, dependency edges, and embeddings.)*

### ADR-002: Modular FastAPI Backend + Separate Redis Streams Worker
*(Implemented in Phase 2 — FastAPI handles HTTP validation and queries; `repolens-worker` runs cloning and Tree-sitter parsing independently with bounded concurrency.)*

### ADR-003: Tree-sitter AST Chunking over Fixed Token Sliding Windows
*(Implemented in Phase 2 — AST-aware chunking achieved 100.0% preservation of eligible declarations <=1,800 chars [93.98%–97.56% across all declarations including oversized] and 0.0% mid-declaration boundary splits across Go, Python, and TypeScript benchmarks vs. 87.71%–93.52% eligible preservation [82.79%–88.11% overall] and 19.56%–67.86% mid-declaration splits for fixed-size windows.)*

### ADR-004: Hybrid Dense + Lexical Retrieval with RRF (Phase 3+)
*(Planned for Phase 3.)*

### ADR-005: Strict Secret Isolation & Provider Abstraction
*(Retained and extended across Phase 2 settings and worker diagnostics.)*

### ADR-006: Fail-Closed Readiness Probe (`/ready`)
*(Retained and verified across Phase 2.)*

### ADR-007: PostgreSQL Authoritative Job State + Redis Streams Transport
- **Decision:** Keep PostgreSQL `indexing_jobs` as the single source of truth for job state, concurrency uniqueness (`uq_indexing_jobs_active_repo`), and retries, using Redis Streams solely as a low-latency work notification transport with periodic DB-to-Redis reconciliation.
- **Alternatives Considered:** Redis-only job state (Celery/RQ) or PostgreSQL-only polling.
- **Rationale & Trade-offs:** Redis-only state loses jobs on unpersisted crashes and splits transactional consistency; Postgres-only polling adds DB load. Combining Redis Streams with DB authoritative claiming and reconciliation provides low-latency dispatch while guaranteeing zero lost jobs if Redis drops a publish.

### ADR-008: Synchronous SQLAlchemy + `psycopg` v3 Thread Bridge
- **Decision:** Execute SQLAlchemy 2.0 ORM operations via synchronous `psycopg` v3 pooled connections inside `asyncio.to_thread` (`Database.run_in_session`), while keeping `/ready` on the Phase 1 `ProactorEventLoop`-safe probe.
- **Alternatives Considered:** `psycopg` `AsyncConnection` everywhere or `asyncpg`.
- **Rationale & Trade-offs:** Eliminates Windows `ProactorEventLoop` `InterfaceError` across `uvicorn`, `pytest-asyncio`, and Alembic while sharing a single `Base.metadata` and connection pool across API, worker, and migrations.

### ADR-009: Unfixed `vector` Column & Trigger-Enforced Snapshot Immutability
- **Decision:** Define `code_chunks.embedding` as unbounded `vector` (no dimension chosen before Phase 3) and enforce completed snapshot immutability via a PostgreSQL `BEFORE UPDATE` trigger (`trg_snapshots_immutable_completed`).
- **Rationale & Trade-offs:** Prevents speculative Phase 3 model lock-in while ensuring completed snapshots can never be partially mutated by failed re-runs or concurrent retries (cascading `DELETE` from `repositories` remains permitted).

### ADR-010: Strict Public GitHub HTTPS Allowlist with NAT64-Aware SSRF Validation
- **Decision:** Restrict cloning exclusively to `https://github.com/<owner>/<repo>`, disable `http.followRedirects`, isolate `core.hooksPath` to an empty directory, and validate DNS-resolved IPs (unwrapping RFC 6052 `64:ff9b::/96` NAT64 addresses to validate the underlying IPv4 destination).
- **Rationale & Trade-offs:** Prevents SSRF, local file disclosure, and hook-execution RCE. Trade-off: renamed repositories returning HTTP 301 redirects and private repositories requiring SSH/tokens are rejected by design in Phase 2.

---

## 6. Security Restrictions & Known Limitations

- `git` runs with `GIT_ALLOW_PROTOCOL=https`, `protocol.file.allow=never`, `core.symlinks=false`, `submodule.recurse=false`, `GIT_LFS_SKIP_SMUDGE=1`, and `http.followRedirects=false`.
- Hard resource caps prevent repository bombs: 150 MiB checkout size, 5,000 eligible files, 512 KiB per file, 50 MiB total indexed text, 120s clone timeout, 60s parse timeout, 300s job timeout.
- Memory cap (`REPOLENS_PARSE_MEMORY_LIMIT_MB`) is tracked via `tracemalloc` (Python heap) and OS peak RSS in benchmarks; strict OS-level `RLIMIT_AS` process enforcement is not applied to individual worker threads inside the shared worker process (hard process termination is applied to the `git clone` subprocess, while in-process parsing relies on `abort_event` + `attempt_token` fencing and `512 KiB` per-file bounds).
