# RepoLens

> **Open-source AI codebase intelligence engine** for AST-aware indexing, hybrid semantic + keyword retrieval, citation-backed RAG answers, dependency visualization, and incremental repository synchronization.

[![CI](https://github.com/Harisankar005/RepoLens/actions/workflows/ci.yml/badge.svg)](https://github.com/Harisankar005/RepoLens/actions/workflows/ci.yml)

**Current Status:** **Phase 2 — Repository Ingestion & AST Indexing Engine (Implemented & Verified)** (PostgreSQL schema + Alembic migrations, SSRF-hardened shallow Git cloner, Tree-sitter AST parser/chunker for Python/JS/TS/TSX/Go + deterministic text fallback, Redis Streams asynchronous worker, REST API, React repository dashboard, and reproducible benchmarks).

---

## Core Capabilities

- **Phase 1 — Foundation & Observability (Implemented):** FastAPI control plane with structured JSON logging, request correlation IDs, secret-safe `pydantic-settings`, fail-closed `/ready` probes (`pgvector` + `pg_trgm` + Redis), and accessible React + Tailwind UI.
- **Phase 2 — Repository Ingestion & AST Indexing (Implemented):**
  - Canonical HTTPS GitHub URL & Git ref validation with SSRF/DNS-rebinding guards (`network_guard.py`), isolated shallow clones (`--depth 1`, no hooks/submodules/LFS/redirects), and guaranteed workspace cleanup.
  - Multi-language **Tree-sitter** (`0.24.0`) AST parser & deterministic structural chunker supporting **Python**, **JavaScript**, **TypeScript**, **TSX**, and **Go**, plus deterministic line-bounded fallback chunking for textual/config files.
  - Separate **Redis Streams** asynchronous worker with PostgreSQL authoritative job state, atomic claiming (`FOR UPDATE SKIP LOCKED`), stale-job recovery, DB-to-Redis reconciliation, cooperative cancellation, and immutable snapshot publication.
  - React dashboard for submitting GitHub repositories, monitoring live indexing stages, inspecting language distribution, and exploring indexed files and AST symbols.
- **Phases 3–5 (Planned):** Gemini embeddings + RRF hybrid retrieval & citation-backed RAG (Phase 3), dependency graph extraction & visualization (Phase 4), and incremental commit-diff indexing + webhooks (Phase 5).

See [ROADMAP.md](./ROADMAP.md) for phase breakdown, [ARCHITECTURE.md](./ARCHITECTURE.md) for system design and ADRs, and [benchmarks/README.md](./benchmarks/README.md) for measured Phase 2 benchmark results.

---

## Repository Layout

```text
repolens/
├── backend/
│   ├── alembic/             # Alembic migration environment & 0001_phase2_indexing_schema.py
│   ├── src/repolens_api/
│   │   ├── api/             # FastAPI routes (/health, /ready, /api/v1/system, repositories, jobs)
│   │   ├── core/            # Pydantic Settings, structured JSON logging, domain exceptions
│   │   ├── db/              # SQLAlchemy 2.0 ORM models, session bridge, repository_store
│   │   ├── indexing/        # Language detection, Tree-sitter AST parser, deterministic chunker
│   │   ├── ingestion/       # GitHub URL/ref validator, SSRF guard, file filter, shallow cloner
│   │   ├── infrastructure/  # Postgres/pgvector and Redis readiness probes
│   │   └── worker/          # Redis Streams queue, 9-stage pipeline, resilient worker runner
│   └── tests/               # Unit tests and live PostgreSQL + Redis integration tests
├── frontend/                # React 19 + TypeScript + Tailwind CSS dashboard & Vitest tests
├── infrastructure/          # Docker Compose stacks (full w/ worker & infra-only) + Postgres init
├── tests/                   # Cross-stack Playwright E2E tests + controlled E2E worker
├── benchmarks/              # Reproducible Phase 2 benchmark runner and published JSON/CSV results
└── .github/workflows/ci.yml # CI pipeline (lint, typecheck, unit, integration, E2E, compose)
```

---

## Quick Start

### Prerequisites

- **Python** 3.12+ (recommended package manager: [`uv`](https://docs.astral.sh/uv/))
- **Node.js** 22+ and `npm`
- **Git** CLI installed on `PATH` (used by the indexing worker for isolated shallow clones)
- **Docker** and **Docker Compose** (for PostgreSQL 16 + `pgvector` and Redis 7)

### 1. Configure Environment

```bash
cp .env.example .env
```

Review `.env` and adjust credentials or indexing limits if needed. Never commit `.env` or API keys.

### 2. Start Infrastructure & Run Migrations

```bash
docker compose -f infrastructure/docker-compose.dev.yml up -d
cd backend
uv venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
uv pip install -e ".[dev]"
alembic upgrade head
```

Or bring up the entire containerized stack (`postgres`, `redis`, `backend` with auto-migration, `worker`, `frontend`):

```bash
docker compose -f infrastructure/docker-compose.yml up --build
```

### 3. Run the Backend API & Indexing Worker Locally

Terminal 1 (FastAPI control plane):

```bash
cd backend
uvicorn repolens_api.main:app --reload --host 0.0.0.0 --port 8000
```

Terminal 2 (Redis-backed indexing worker):

```bash
cd backend
python -m repolens_api.worker.main
# or via installed console script: repolens-worker
```

Key endpoints:
- `GET /health` & `GET /ready` — Liveness & dependency readiness probes (`200 OK` / `503 Service Unavailable`)
- `GET /api/v1/system/info` — Runtime metadata, schema revision, active worker count, and phase capabilities
- `POST /api/v1/repositories` — Submit a public HTTPS GitHub repository URL (`202 Accepted`)
- `GET /api/v1/repositories` — Paginated repository listing
- `GET /api/v1/repositories/{id}` — Repository metadata, latest snapshot summary, and language distribution
- `GET /api/v1/repositories/{id}/files` & `/symbols` — Paginated indexed files and AST symbols
- `POST /api/v1/repositories/{id}/reindex` — Trigger a fresh full indexing job
- `GET /api/v1/jobs/{id}` & `POST /api/v1/jobs/{id}/cancel` — Live job progress and cooperative cancellation

### 4. Run the Frontend Locally

```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173` to submit repositories, monitor live job progression, inspect language distributions, and browse files and AST-extracted symbols.

---

## Running Checks & Tests

### Backend

```bash
cd backend
ruff check .
ruff format --check .
mypy src tests
pytest tests/unit
```

To run live integration tests against PostgreSQL + Redis (includes Alembic upgrade, worker recovery, reconciliation, snapshot immutability, and local fixture indexing):

```bash
# Linux/macOS:
RUN_INTEGRATION_TESTS=1 pytest tests/integration -v
# Windows PowerShell:
$env:RUN_INTEGRATION_TESTS = "1"; .venv\Scripts\python.exe -m pytest tests/integration -v
```

### Frontend

```bash
cd frontend
npm run lint
npm run typecheck
npm test
npm run build
```

### Cross-Stack E2E (Playwright)

```bash
cd tests/e2e
npm install
npx playwright install chromium
npx playwright test
```

---

## Current Scope & Limitations (Phase 2)

- **Public GitHub HTTPS Only:** Only `https://github.com/<owner>/<repo>` URLs are accepted; private repositories, SSH/git/file protocols, and `http.followRedirects` are intentionally disabled for SSRF safety.
- **No Embeddings or RAG Queries Yet:** `code_chunks` includes an unfixed `vector` column (`embedding`) and `tsvector` column (`search_tsv`) prepared for Phase 3, but no embeddings are generated and no RAG/search endpoints exist yet.
- **Full Snapshot Reindexing:** Reindexing creates a new immutable snapshot; commit-diff incremental updates and webhooks are deferred to Phase 5.
- **Supported AST Languages:** Python, JavaScript, TypeScript, TSX, and Go use Tree-sitter AST adapters; other textual/config files use deterministic line-bounded fallback chunking.

---

## License

Open-source (MIT License planned prior to first public release).
