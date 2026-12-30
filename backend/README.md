# RepoLens Backend API & Indexing Worker

FastAPI control-plane service, PostgreSQL/Alembic persistence layer, secure Git ingestion service, Tree-sitter AST parser/chunker, and Redis Streams asynchronous indexing worker.

## Key Modules (`src/repolens_api/`)

- `core/` — Secret-safe `Settings` (`pydantic-settings`), structured JSON logging (`X-Request-ID`), and structured `RepoLensError` exception handlers.
- `db/` — SQLAlchemy 2.0 ORM models, Windows `ProactorEventLoop`-safe `Database.run_in_session`, and `repository_store.py` persistence operations.
- `ingestion/` — GitHub HTTPS URL & Git ref validation, DNS/NAT64 SSRF protection, safe file filtering, and isolated shallow `GitCloner`.
- `indexing/` — Language detection, Tree-sitter (`0.24.0`) AST adapters (Python, JavaScript, TypeScript, TSX, Go), and deterministic structural chunker with line-bounded fallback.
- `worker/` — `RedisJobQueue` (Redis Streams + consumer groups), 9-stage `IndexingPipeline`, and `IndexingWorkerRunner` with bounded concurrency, heartbeats, stale-job recovery, and DB reconciliation.
- `api/` — `/health`, `/ready`, `/api/v1/system/info`, `/api/v1/repositories/*`, and `/api/v1/jobs/*`.

## Database Migrations

```bash
cd backend
alembic upgrade head
```

## Running Locally

```bash
# Terminal 1: API
uvicorn repolens_api.main:app --reload --host 0.0.0.0 --port 8000

# Terminal 2: Worker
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
