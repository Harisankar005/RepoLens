# RepoLens Architecture & Engineering Decision Records

## Overview

RepoLens is a local-first codebase ingestion, semantic/lexical search, and citation-backed RAG platform built on FastAPI, PostgreSQL 16 (`pgvector` + `pg_trgm`), Redis Streams, Tree-sitter (`0.24.0`), Gemini APIs (`google-genai`), and React 19 + TypeScript.

```
[ React 19 Dashboard ]
   ├── REST API + SSE (/api/v1/repositories, /embed, /search, /ask, /ask/stream)
   v
[ FastAPI Control Plane (backend) ]
   ├── Ingestion Validation ──> Redis Streams (repolens:indexing:jobs, repolens:embedding:jobs)
   ├── HybridRetriever ─────────> PostgreSQL (tsvector + pg_trgm GIN + pgvector HNSW/Exact)
   └── RagService ──────────────> Gemini Interactions API / Offline Double + Server Citation Gate
         ▲
         │  Atomic Snapshots & Attempt-Fenced Jobs
[ Dual-Stream Worker (worker) ]
   ├── IndexingPipeline: Shallow Git Clone -> File Filter -> Tree-sitter AST -> Chunk/Symbol Store
   └── EmbeddingPipeline: Content-Hash Cache Lookup -> Gemini Batched Embeddings -> HNSW Index
```

## Implemented Phases

- **Phase 1 — Foundation**: FastAPI health/readiness probes (`/health`, `/ready` fail-closed `503`), secret-safe `Settings` (`SecretStr`), structured JSON logging (`X-Request-ID`), Alembic `0001`, Docker Compose, React shell.
- **Phase 2 — Ingestion & AST Indexing (`v0.2.0`)**: GitHub HTTPS normalization, DNS/NAT64 SSRF checks, non-interactive shallow `git clone`, Tree-sitter AST parsing (`python`, `javascript`, `typescript`, `tsx`, `go`), structural chunking, Redis Streams consumer groups with attempt-token fencing, and immutable snapshots (`0002`).
- **Phase 3 — Hybrid Retrieval & Citation-Backed RAG (`v0.3.0`)**: Versioned `chunk_embeddings` + `snapshot_embedding_states` (`0003`), Gemini & deterministic test-double embedding/generation adapters, code-aware `tsvector` + `pg_trgm` lexical search, `pgvector` HNSW/exact dense retrieval, Reciprocal Rank Fusion (`k=60`), prompt-injection isolation, server-side citation verification, SSE streaming Q&A, and reproducible benchmark harness.
- **Phase 4 — Dependency Graph & Code Intelligence (`v0.4.0`)**: Multi-language Tree-sitter extraction (`imports`, `calls`, `inherits`, `implements`) for Python, JS/TS/TSX, and Go; deterministic `graph_nodes` and `graph_edges` (`0004`, `0005`); atomic snapshot publication; bounded BFS, shortest paths, Tarjan SCC cycle detection, and static blast-radius impact analysis; interactive Graph Explorer UI; and bounded snapshot-isolated graph context in RAG.
- **Phase 5 — Incremental Sync, Webhooks & Release Hardening (`v1.0.0`)**: Commit-aware incremental Git indexing (`0006_phase5_incremental_sync`), per-file AST hint caching with full resolver/SCC recomputation, immutable snapshot retention pins, HMAC-verified GitHub webhooks with remote-head verification and coalescing, canonical DB locking order, streaming ASGI body limits, and localhost-default bindings.

## Key Architectural Decisions (ADRs)

### ADR-001: Separate Control-Plane API and Indexing Worker

Clone, Tree-sitter parsing, and batched embedding generation are CPU/network-bound. Offloading jobs onto Redis Streams consumer groups (`WorkerRunner`) prevents blocking HTTP workers and allows bounded concurrency and stale-attempt recovery without shared in-memory state.

### ADR-002: PostgreSQL + pgvector + pg_trgm Single Data Store

Storing immutable `snapshots`, `files`, `code_chunks`, `symbols`, lexical `tsvector`/`pg_trgm` GIN indexes, and `chunk_embeddings` HNSW indexes in one PostgreSQL instance provides snapshot-scoped transactional consistency and zero sync drift across external vector databases.

### ADR-003: Asynchronous Worker Communication with Attempt-Token Fencing

All job mutations (`indexing_jobs` and `embedding_jobs`) require matching `(job_id, attempt_token)` under `SELECT ... FOR UPDATE`, rejecting late writes from stalled or superseded workers after retry recovery or cooperative cancellation.

### ADR-004: Hybrid Retrieval with Reciprocal Rank Fusion (`k=60`)

Lexical relevance scores (`ts_rank_cd` + trigram + exact symbol boost) and dense cosine similarity scores operate on incompatible distributions. Rather than heuristically summing raw scores, RepoLens executes bounded top-N candidate scans (`rag_dense_candidates=30`, `rag_lexical_candidates=30`) independently within the pinned snapshot and combines ranks using Reciprocal Rank Fusion (`RRF(d) = sum(1 / (60 + rank_i(d)))`) with deterministic `chunk_id` tie-breaking, chunk deduplication, and token-budget context packing (`rag_context_token_budget=6000`). Reranking remains an optional future experiment rather than a mandatory model dependency.

### ADR-005 through ADR-010 (Phase 2 Core)

- **ADR-005**: Non-root `git` shallow clones with DNS resolution/IP-range validation blocking loopback, link-local, RFC1918, ULA, and NAT64 prefixes.
- **ADR-006**: Tree-sitter AST chunking splitting oversized declarations with line overlap and deterministic UID derivation.
- **ADR-007**: Snapshot immutability—every successful index publishes a new `snapshots` row and atomically updates `repositories.latest_snapshot_id`.
- **ADR-008**: Windows `ProactorEventLoop`-compatible synchronous `psycopg` v3 wrapped via `asyncio.to_thread` (`Database.run_in_session`).
- **ADR-009**: Explicit repository vs snapshot vs embedding job status separation.
- **ADR-010**: Strict read/write request validation bounds (`max_repo_size_bytes=150 MiB`, `max_file_count=5000`, query/top-k caps).

### ADR-011: Separate Versioned `chunk_embeddings` Storage & Snapshot Readiness

Rather than mutating immutable `code_chunks` rows in-place, `0003_phase3_embeddings_search` stores vectors in a separate `chunk_embeddings` table keyed by `(chunk_id, model_name, dimensions, config_version)` plus a SHA-256 `input_hash` covering exact normalized input text, model, dimension, and config version:

- **Compatibility & Isolation**: Queries enforce exact `(snapshot_id, model_name, dimensions, config_version)` equality, preventing silent cross-model mixing. Indexing readiness (`Snapshot.status == "completed"`) is decoupled from embedding readiness (`SnapshotEmbeddingState.status == "ready"`).
- **Fixed-Dimension Partial HNSW Indexes**: Dimension-specific partial HNSW expression indexes (`ix_chunk_embeddings_hnsw_1536`, `ix_chunk_embeddings_hnsw_768`) enable `pgvector` ANN acceleration without locking the base table to a single model dimension.
- **Post-Filter Starvation Protection**: Dense retrieval sets `SET LOCAL hnsw.iterative_scan = 'relaxed_order'` (pgvector >= 0.8) and falls back to an exact snapshot-filtered cosine scan whenever ANN candidates fall short of requested `top_k` under selective repository/language/path filters.
- **Failure Isolation & Resumability**: An embedding outage marks `snapshot_embedding_states` as `partial` or `failed` without invalidating the Phase 2 source snapshot; restarting an embedding job skips already persisted `chunk_id`s and reuses matching `input_hash` vectors.

### ADR-012: Untrusted Evidence Isolation & Server-Side Citation Gate

Retrieved repository source code, comments, and documentation are treated strictly as untrusted data inside `<untrusted_repository_evidence>` XML blocks with explicit system instructions forbidding instruction overrides, credential disclosure, or scope escapes. Every generated citation `[E#]` is validated server-side against retrieved chunk ID, repository ID, snapshot ID, commit SHA, file path, symbol name, and exact `start_line`–`end_line` range; invalid citations trigger at most one bounded repair attempt (`_MAX_REPAIR_ATTEMPTS = 1`) before falling back to deterministic citation stripping or `insufficient_evidence` abstention. Immutable links are synthesized strictly from the snapshot's verified `commit_sha` and chunk line span.

## Data Privacy & Security Considerations

- **Public Repositories Only**: Phase 3 continues restricting indexing and RAG to public HTTPS GitHub repositories. Never submit private repositories or secrets into Q&A context.
- **External AI Data Egress**: When `REPOLENS_EMBEDDING_PROVIDER=gemini` (default live provider) and `GEMINI_API_KEY` is configured, indexed code chunks and user questions are transmitted to Google Gemini APIs (`embed_content` and `aio.interactions.create(..., store=False)`). Offline evaluation and CI use `deterministic_test` with zero external network egress.
- **Secret Hygiene**: `GEMINI_API_KEY` and `GITHUB_TOKEN` use `SecretStr` and `sanitize_error_message` scrubs query parameters and bearer/API tokens from all persisted job errors, logs, and HTTP responses.

### ADR-013: Pre-Generation Sufficiency Gate, Buffered SSE Verification & Two-Stage Lexical CTE (Phase 3 Remediation)

- **Decision**: Enforce pre-generation evidence sufficiency checks (`rag/sufficiency.py`) and claim-level citation alignment (`_assess_claim_citations`) before emitting verified answers; buffer provider SSE tokens server-side in `ask_stream()` until `_verify_or_repair` passes so unverified or rejected text never streams as final UI output; refactor `lexical_search_chunks` into a two-stage materialized CTE limiting `word_similarity` (`left(source_text, 1200)`) and symbol checks to `GREATEST(limit * 4, 120)` pre-ranked candidates while keeping strict `snapshot_id` isolation.
- **Consequences**: Held-out unanswerable abstention recall rose from `0/3` to `3/3` (`100%` offline & `10/10` on live Gemini balanced evaluation including misleading premises), lexical/hybrid p95 latency improved `3.65x`–`4.20x` (`2.33 s` -> `638 ms` hybrid p95; `2.27 s` -> `540 ms` lexical p95), and live Gemini error handling accurately separates `_interactions_errors` auth (`401`), unavailable model (`502`), and transient timeouts/rate limits.

### ADR-014: PostgreSQL Relational Graph Storage (`graph_nodes` & `graph_edges`) with Composite Snapshot Integrity

- **Decision**: Store dependency graphs in PostgreSQL (`0004_phase4_dependency_graph` + `0005_phase4_graph_integrity_scc`) via normalized `graph_nodes` and `graph_edges` tables indexed by `(snapshot_id, source_node_id)` and `(snapshot_id, target_node_id)`, with composite foreign keys (`(snapshot_id, repository_id) -> snapshots(id, repository_id)`, `(file_id, snapshot_id) -> files(id, snapshot_id)`, `(symbol_id, snapshot_id) -> symbols(id, snapshot_id)`, and `(source_node_id, snapshot_id)` / `(target_node_id, snapshot_id) -> graph_nodes(id, snapshot_id)`) rather than introducing a separate graph database. Bounded BFS traversals, shortest paths, impact blast radius, and Tarjan SCC cycle detection execute strictly within a single `snapshot_id` using chunked `IN` batches (`<= 100` IDs), SQL `LIMIT` + keyset cursor pagination, explicit node/edge/depth/time budgets, and `SET LOCAL statement_timeout`.
- **Consequences**: Zero cross-store sync drift, database-enforced prevention of cross-snapshot/cross-repository edges, atomic publication with precomputed snapshot SCC counts (`graph_cycle_count`, `graph_cyclic_node_count`, `graph_file_cycle_count`, `graph_symbol_cycle_count`, and per-node `scc_id`) inside attempt-token-fenced `publish_snapshot_and_complete_job`, automatic `ON DELETE CASCADE` cleanup, constant-time precomputed SCC metadata retrieval in graph summary reads (`14.6–61.7 ms` p50 across `itsdangerous` to `zod`, alongside bounded aggregate `GROUP BY` and top-10 hub queries), and bounded depth-1/depth-2 traversal p50s of `12–93 ms` (`p95 17–218 ms`). On `/graph/paths`, `status="not_found"` with `termination_reason="max_depth_reached"` indicates no path was found within the requested `max_depth` bound, not necessarily that no path exists at greater depth.

### ADR-015: Static-Only Resolution Honesty, Cycle Scope Separation & Bounded Graph Context in RAG

- **Decision**: Tree-sitter static extraction resolves only statically verifiable imports, calls (`self`/`this`/Go receiver/imported bindings/same-package Go), inheritance (including qualified module-prefixed bases such as `t.Generic`, `abc.ABC`, `http.ResponseWriter`), and interface implementations, explicitly tagging ambiguous/dynamic receivers (`resolution_status='ambiguous'`, `confidence=0.3`) and unresolvable targets (`unresolved`). Cycle hydration marks an edge `in_cycle=true` only when both endpoints share the exact same cyclic SCC identifier (so one-directional bridges between separate cycles remain non-cyclic), separates local neighborhood cycle indicators (`cycle_analysis_scope='local_subgraph'`) from complete snapshot cycles (`'full_snapshot'`), and caps giant SCC payloads (`max_nodes_per_component=50`, `max_edges_per_component=120`). RAG injects at most `graph_rag_max_edges=12` sanitized, snapshot-scoped edges inside `<untrusted_static_dependency_graph>` while preserving Phase 3 sufficiency and `[E#]` source-chunk citation verification.
- **Consequences**: Zero cross-snapshot leakage, honest separation of total repository cycles (all internal nodes including cross-type `file <-> symbol` edges), file-level cycles (`file -> file` edges), and symbol-level cycles (`symbol -> symbol` edges), and zero regression on Phase 3 abstention/citation guarantees. Note that in both offline `deterministic_test` and bounded live `gemini-3.5-flash-lite` checks, graph augmentation preserves balanced accuracy (`0.9375` offline; `0.7500` live lexical+graph) without improving recall when the underlying retriever misses required `[E#]` source chunks, because the server citation gate strictly requires source-chunk provenance.

## Language-Specific Dependency Extraction Limitations

1. **Python**: Dynamic `importlib.import_module`, star imports (`from mod import *`), monkey-patching, and untyped variable method calls (`svc.save()` when multiple classes define `save`) cannot be resolved statically and are recorded as `unresolved` or `ambiguous`.
2. **JavaScript / TypeScript / TSX**: Dynamic `import()` expressions, complex `tsconfig.json` `paths` wildcards beyond `@/` / `~/`, and untyped object property calls are marked `unresolved`/`ambiguous`; chained expressions over 120 chars or containing call invocations are omitted from receiver tracking.
3. **Go**: Implicit structural interface satisfaction (`type Foo struct{}` satisfying `Bar` without an explicit `var _ Bar = (*Foo)(nil)` assertion) is intentionally not inferred globally to avoid false positives; internal resolution relies on `go.mod` module paths and same-directory package lookup.

## Known Limitations

1. Live Gemini verification succeeded on `pallets/itsdangerous` (`gemini-embedding-001` `1536d`, `gemini-3.5-flash-lite` 20/20 balanced Q&A + 4/4 SSE streams, and single-query `gemini-helium`), while the 69-question multi-repo offline suite (`benchmarks/run_phase3_benchmark.py`) and Phase 4 RAG comparison (`benchmarks/run_phase4_benchmark.py`) use `deterministic_test` to avoid large paid embedding charges (`human_verified_semantic_correctness: false`). The 15-sample semantic citation review in `benchmarks/manual_citation_review.json` was performed by an AI coding agent (`reviewer_type: "ai_agent"`, `independent_human_verified: false`), not an independent human auditor.
2. **Default Model & Free-Tier Latency**: `gemini-3.5-flash-lite` is the reliably tested development default (`REPOLENS_GEMINI_GENERATION_MODEL` remains configurable for `gemini-helium` and other compatible models). Even on `gemini-3.5-flash-lite`, live free-tier generation exhibited high tail latency (generation median `1,325.27 ms`, p95 `20,120.79 ms`; end-to-end median `2,010.81 ms`, p95 `20,661.50 ms`), while `gemini-embedding-001` enforces `~30k` TPM limits and `gemini-helium` experienced intermittent `503 UNAVAILABLE` / `>20–75 s` latency spikes under sustained free-tier load.
3. **Offline Lexical vs. Hybrid Retrieval**: On the current offline held-out dataset (`deterministic_test` feature-hashing vectors, `n = 45`), optimized `lexical` retrieval outperforms `hybrid` across all metrics (`Recall@5 0.8630` vs `0.7519`, `Recall@10 0.9074` vs `0.8852`, `MRR 0.8954` vs `0.6827`, `nDCG@10 0.8855` vs `0.7141`, p95 `521.61 ms` vs `620.84 ms`) because fusing noisy feature-hash dense ranks via RRF dilutes exact lexical rankings.
4. **Static Dependency Graph Boundaries**: Static AST dependency graphs do not execute code, resolve runtime dependency injection containers, or inspect cross-repository dependencies outside the indexed snapshot. Webhook-triggered incremental Git diffs (Phase 5) remain out of scope.
5. Broad multi-term `OR` `tsvector` GIN postings on large TypeScript monorepos (`colinhacks/zod`, `7,393` chunks) produce `~522 ms`–`621 ms` p95 lexical/hybrid tail latency, compared with `~113 ms` p95 for dense HNSW alone.
6. **Single-User / Local Deployment Scope**: RepoLens has no built-in user authentication or multi-tenant RBAC. Default Compose and app settings bind API (`127.0.0.1:8000`) and UI (`127.0.0.1:3000`) strictly to loopback and do not expose Postgres/Redis ports in full Compose; any non-local deployment must enforce external authentication, TLS termination, and network isolation around all control-plane/UI routes and keep `/api/v1/webhooks/github` behind an isolated webhook ingress.
7. **Small-Repository Incremental vs. Full Wall-Clock Overhead**: Because completed snapshots remain immutable (`snapshots` + `snapshot_retention_pins`), publishing a new snapshot for an incremental edit still writes snapshot-isolated rows, runs shallow Git history/diff checks, loads base snapshot state, and recomputes the full dependency resolver + Tarjan SCC metadata. On a 62-file corpus (`cold_cache` full vs. `warm_cache` incremental), this trades slower small-repo modified-file median latency (`2,538–2,593 ms` incremental vs. `1,828–1,887 ms` full) for `93.5%–98.4%` file reuse, `96.7%–99.2%` embedding cache-hit rate (`75%` fewer embedding requests), `2.30x` speedup on `no_change` commits (`1,195.6 ms` -> `520.3 ms`), and `100%` canonical source/index equivalence across `9/9` checks (`6/6` deterministic embedding equivalence with `0.0` vector delta).
8. **Webhook Delivery-ID Replay Limits**: `webhook_deliveries.delivery_id` provides durable atomic deduplication while retained in PostgreSQL, but webhook endpoints without TLS/network isolation remain reliant on HMAC-SHA256 verification and `git ls-remote` current branch-head checks rather than unbounded replay storage.

### ADR-016: Commit-Aware Incremental Indexing, Compatibility Fingerprinting & Target-Commit Pinning

- **Decision**: Check out explicit `job.target_commit_sha` via `checkout_target_commit()` (preserving `snapshot.branch_or_ref` for branch attribution) rather than drifting onto whatever branch head exists at worker execution time. Compare the base published snapshot's `commit_sha` against `target_commit_sha` after SSRF-validated shallow `git fetch` (`compute_incremental_git_diff`), running targeted ancestor checks to separate genuine `non_ancestor_commit` from `history_unavailable`. Invalidate `no_change` shortcuts and chunk/hint reuse whenever `chunk_config`, `parser_config_version`, `get_language_rules_fingerprint()`, `get_file_eligibility_fingerprint()`, `DEPENDENCY_EXTRACTOR_VERSION`, file-size/parse limits, or `build_indexing_compatibility_config()` differ; invalidate embedding reuse whenever provider, model, normalized dimensions, task type, or `EMBEDDING_INPUT_FORMAT_VERSION` differ. Reuse unchanged `files`, `code_chunks`, `symbols`, and serialized `files.dependency_hints_json` (`FileDependencyHints`), and always run `_SnapshotResolver` + Tarjan SCC recomputation over all snapshot files.
- **Consequences**: Prevents stale graph edges or stale `no_change` shortcuts after indexing/embedding rule updates, keeps requested/target/resolved/published SHAs exact, and guarantees canonical source/index equivalence (`9/9` checks, including `pallets/itsdangerous` `73ad98e` -> `672971d`: `42` reused / `7` reparsed files, `49` files, `197` chunks, `169` symbols, `289` nodes, `463` edges) and deterministic embedding equivalence (`6/6`, `max_vector_delta = 0.0`).

### ADR-017: Locking Order, Safe Worker Retry Supersession, Webhook Coalescing & Streaming ASGI Hardening

- **Decision**: Enforce canonical PostgreSQL row locking (`Repository FOR UPDATE` -> `IndexingJob ORDER BY created_at, id FOR UPDATE` -> `Snapshot`) across job creation, claim, cancellation, stale recovery, retention pinning, snapshot publication, and embedding job creation. Because `uq_indexing_jobs_queued_repo` allows at most one `queued` job per repo, failed or stale running jobs never move back to `queued` when a newer queued job exists: compatible same-branch jobs finalize cleanly (`superseded_by_queued_job`, propagating `"full"` mode and incrementing `coalesced_count`), while incompatible historical-ref retries fail cleanly (`retry_blocked_by_queued_job`) without overwriting the newer job's `requested_ref`; worker dispatch clears deferred Redis enqueue locks upon sibling completion (`_wake_deferred_queued_job`). Webhook ingestion ignores Git commit timestamps for ordering, checks `resolve_remote_branch_head` against the tracked branch (`superseded_by_remote_head`), preserves legitimate force-pushes and resets to known prior commits (`before_sha in known_heads`), handles concurrent duplicate delivery inserts via savepoints, and reconciles missed Redis pushes safely. Pure-ASGI `RequestHardeningMiddleware` validates `Content-Length` / `Transfer-Encoding` (`400`) and streams incoming chunks against byte caps (`REPOLENS_API_MAX_REQUEST_BYTES=2097152` global, `REPOLENS_WEBHOOK_MAX_PAYLOAD_BYTES=1048576` webhook -> `413`) before buffering while preserving exact raw bytes for HMAC verification and applying security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `X-Request-ID`) on every response including early errors.
- **Consequences**: Zero unique-constraint crashes or stuck queues under concurrent worker failures/webhooks/manual rebuilds, safe loopback-bound default deployments, clean `0`-vulnerability `pip-audit` (`65` packages) and `npm audit` dependencies, and deterministic error responses on malformed or chunked oversized requests.
