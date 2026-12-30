# RepoLens Backend API & Workers

FastAPI control-plane service, PostgreSQL (`pgvector` + `pg_trgm`) + Alembic persistence layer, secure Git ingestion service, Tree-sitter AST parser/chunker, Gemini embedding/RAG providers, hybrid retrieval engine, and Redis Streams asynchronous indexing & embedding workers.

## Key Modules (`src/repolens_api/`)

- `core/` — Secret-safe `Settings` (`SecretStr`, `pydantic-settings`), structured JSON logging (`X-Request-ID`), and structured `RepoLensError` exception handlers (`sanitize_error_message`).
- `db/` — SQLAlchemy 2.0 ORM models (`Repository`, `Snapshot`, `IndexedFile`, `CodeChunk`, `Symbol`, `GraphNode`, `GraphEdge`, `IndexingJob`, `ChunkEmbedding`, `EmbeddingJob`, `SnapshotEmbeddingState`), Windows `ProactorEventLoop`-safe `Database.session_scope`/`run_in_session`, `repository_store.py`, and `embedding_store.py`.
- `ingestion/` — GitHub HTTPS URL & Git ref validation, DNS/NAT64 SSRF protection, safe file filtering, and isolated shallow `GitCloner`.
- `indexing/` — Language detection, Tree-sitter (`0.24.0`) AST adapters (Python, JavaScript, TypeScript, TSX, Go), deterministic structural chunker, and code-aware lexical token/tsvector builder (`lexical.py`).
- `graph/` — Tree-sitter dependency hint extraction (`ast_hints.py`), cross-file resolution & deduplication (`extractor.py`), snapshot-scoped analysis (`analysis.py`: BFS neighborhoods, shortest paths, Tarjan SCC cycles, static impact blast radius), and bounded RAG graph context (`rag_context.py`).
- `ai/` — Provider-independent `EmbeddingProvider` protocol, validated `GeminiEmbeddingProvider` (`gemini-embedding-001`, `gemini-embedding-2`) with batching, bounded concurrency, backoff+jitter, L2 normalization, and `DeterministicTestEmbeddingProvider` offline double.
- `retrieval/` — Code-aware lexical search (`tsvector` + `pg_trgm` + exact symbol/path boost), `pgvector` cosine search (`hnsw` with `hnsw.iterative_scan` + `exact` baseline + model/dimension compatibility check), Reciprocal Rank Fusion (`k=60`), and token-budget context construction.
- `rag/` — Prompt-injection-resistant `<untrusted_repository_evidence>` prompt builder, `GeminiGenerationProvider` (`aio.interactions.create(..., store=False)`), server-side citation validator against exact snapshot spans, bounded 1-pass repair/abstention logic, and SSE streaming Q&A orchestration.
- `worker/` — `RedisJobQueue` (indexing & embedding streams), 9-stage `IndexingPipeline`, resumable `EmbeddingPipeline` (content-hash deduplication + request/cost budgets), and unified dual-stream `WorkerRunner`.
- `api/` — Versioned FastAPI routes under `/api/v1/repositories/*`, `/api/v1/repositories/{id}/graph/*`, `/api/v1/jobs/*`, `/api/v1/embedding-jobs/*`, `/api/v1/repositories/{id}/embed`, `.../embedding-status`, `.../search`, `.../ask`, `.../ask/stream`, and `.../chunks/{chunk_id}`.

## Database Migrations

```bash
cd backend
alembic upgrade head
```

Active head: `0004_phase4_dependency_graph` (extends Phase 3 schema with `graph_nodes`, `graph_edges`, snapshot graph counts, B-tree traversal indexes, and `ix_graph_nodes_label_trgm`).

## Running Locally

```bash
# Terminal 1: API
uvicorn repolens_api.main:app --reload --host 0.0.0.0 --port 8000

# Terminal 2: Dual-stream Indexing & Embedding Worker
python -m repolens_api.worker.main
```

## Verification

```bash
ruff check .
ruff format --check .
mypy src tests
pytest tests/unit
# With live Postgres + Redis:
RUN_INTEGRATION_TESTS=1 pytest tests/integration -v
```
