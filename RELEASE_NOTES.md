# RepoLens Release Notes — `v1.0.1`

## Remediation patch

This patch incorporates [PR #5](https://github.com/Harisankar005/RepoLens/pull/5), the v1.0.0 code-review remediation.

- Harden snapshot ownership and historical selection, chunk progress, citations, streaming responses, embedding budgets and deadlines.
- Scope embedding storage by provider/model/version, schedule incremental follow-up work before retention, and make Redis acknowledgement atomic.
- Improve repository/history pagination, graph layout, keyboard accessibility, Docker Compose configuration and benchmark reporting.

## Upgrade and verification

- Existing unscoped embeddings are retained but not reused in the new namespace. Regenerate embeddings for desired snapshots and replace old queued embedding jobs.
- Retry budget reservations are conservative. Estimated costs are not billing guarantees.
- PR #5 passed all six GitHub checks. Local remediation verification included 172 backend tests, 13 frontend tests and three Playwright tests; 14 non-blocking Alembic deprecation warnings were reported.
- No new live Gemini run or performance benchmark was performed for the remediation; earlier benchmark results must not be treated as patch measurements.

---

# RepoLens Release Notes — `v1.0.0`

> [!NOTE]
> `v1.0.0` completes all five RepoLens phases (Control Plane, AST Indexing & Worker, Hybrid RAG Q&A, Dependency Graph Intelligence, and Incremental Sync / Webhooks / Hardening) together with release-gate security, concurrency, compatibility, and benchmark verification.

## Highlights Since `v0.4.0`

- **Commit-Aware Incremental Indexing (`0006_phase5_incremental_sync`)**: Reuses unchanged `files`, `code_chunks`, `symbols`, `files.dependency_hints_json`, and versioned `chunk_embeddings` across commits, while always running complete cross-file resolution (`_SnapshotResolver`) and Tarjan SCC computation so dependency graph edges and cycle counts never go stale.
- **Explicit Compatibility & Embedding Validation**: Automatically invalidates `no_change` shortcuts and incremental reuse when `chunk_config`, parser/language/file-eligibility/dependency-extractor rules, file limits, or embedding space configuration (`provider`, `model`, `dimensions`, `task_type`, `input_format`) change.
- **Explicit Target-Commit Checkouts**: Indexing jobs pinned to a specific commit (`job.target_commit_sha`) check out that exact SHA cleanly after cloning while preserving `branch_or_ref` attribution.
- **Signed GitHub Webhooks & Remote-Head Ordering**: `POST /api/v1/webhooks/github` validates HMAC-SHA256 signatures against exact raw streamed bytes, verifies tracked remote heads via SSRF-guarded `git ls-remote` instead of trusting Git commit timestamps, supports legitimate force-pushes and resets to previously indexed commits, deduplicates concurrent delivery IDs atomically via PostgreSQL savepoints, and reconciles missed Redis notifications.
- **Transactionally Safe Worker Coalescing & Retry Semantics**: Enforces canonical PostgreSQL row locking (`Repository -> IndexingJob -> Snapshot`), prevents `uq_indexing_jobs_queued_repo` constraint violations during failure retries and stale job recovery via `superseded_by_queued_job` / `retry_blocked_by_queued_job`, preserves manual full-rebuild and historical-ref jobs, and wakes deferred queued siblings upon job completion.
- **Streaming ASGI Request Caps & Localhost-Default Bindings**: `RequestHardeningMiddleware` counts streamed request bytes (including chunked requests without `Content-Length`), validates malformed/conflicting length headers (`400`/`413`), and attaches security headers on all error and success responses. Default Docker Compose binds API (`127.0.0.1:8000`) and frontend (`127.0.0.1:3000`) to loopback and keeps PostgreSQL/Redis unexposed on the host in full-stack Compose.
- **Immutable Snapshot Lineage & Retention Protection**: Retains `snapshots` immutability triggers (`trg_snapshots_immutable_completed`), stores retention pins in `snapshot_retention_pins`, protects active, pinned, and latest snapshots during cleanup, and preserves historical snapshots required by running jobs.

## Upgrade Guide (`v0.4.0` -> `v1.0.0`)

1. Pull updated images or dependencies (`backend/` and `frontend/`).
2. Run database migrations from `backend/`:
   ```bash
   alembic upgrade head
   ```
   Verified clean upgrade path from `0005_phase4_graph_integrity_scc` (`v0.4.0`) to `0006_phase5_incremental_sync` (`15` tables, preserving existing repositories, `latest_snapshot_id`, and `snapshots` records).
3. Review `.env` against [.env.example](.env.example): defaults now bind API to `127.0.0.1` with `REPOLENS_SNAPSHOT_RETENTION_COUNT=5`, `REPOLENS_API_MAX_REQUEST_BYTES=2097152`, and `REPOLENS_WEBHOOK_MAX_PAYLOAD_BYTES=1048576`.

## Known Security & Benchmark Qualifications

- **No Built-In User Authentication**: Do **not** expose RepoLens directly to untrusted networks. Any non-local deployment requires external reverse-proxy authentication, TLS termination, and network isolation, keeping `POST /api/v1/webhooks/github` segregated on webhook ingress.
- **Incremental Benchmark Trade-Off (`62`-File `deterministic_test` Corpus)**: No-change commits run **`2.30x`** faster (`1,195.57 ms` -> `520.27 ms`) and modified commits reduce embedding API requests by **`75%`** (`4 -> 1`, `96.7%–99.2%` cache hits, `93.5%–98.4%` file reuse), while modified small-repo wall-clock latency (`2,538–2,593 ms`) is slower than `cold_cache` full rebuilds (`1,828–1,887 ms`) due to immutable snapshot persistence and full graph/SCC recomputation.
- **Dependency Security Audit**: Both `uvx pip-audit` (`65` locked backend packages) and `npm audit` (`frontend` and `tests/e2e`, dev and prod) report **`0` known vulnerabilities**.
